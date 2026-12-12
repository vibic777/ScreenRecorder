from screenrec.localization import tr
import threading
import time
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from screenrec.config.filenames import reserve
from screenrec.config.segments import boundary, free_chunk_number, free_chunk_path, limits

from screenrec.qt.QtCore import QThread, Signal

from .encoder import Encoder
from .screen import ScreenSource
from .audio import AudioSession
from .muxer import mux_audio
from screenrec.config.settings import Settings
from screenrec.config import encoders, perf
from screenrec.logger.logger import get_logger
log = get_logger(__name__)


@dataclass
class Chunk:
    """One output file of a recording and the frames written into it."""
    video: Path
    output: Path
    origin: float
    frames: int = 0
    complete: bool = False
    dropped: int = 0


class RecordingWorker(QThread):
    recording_started = Signal(str)
    recording_saved = Signal(str)
    segment_saved = Signal(str)
    failed = Signal(str)
    warning = Signal(str)
    finalizing = Signal()
    chunk_rotated = Signal(int)

    FINALIZE_TIMEOUT = 90

    def __init__(self, monitor, directory, fps, parent=None, settings=None, overlay_path=None):
        super().__init__(parent)
        self.monitor = monitor
        self.directory = Path(directory)
        self.fps = fps
        self.stop_event = threading.Event()
        self.cut_event = threading.Event()
        self.encoder = None
        self.settings = settings or Settings(fps=fps)
        self.overlay_path = overlay_path
        self.chunk_lock = threading.Lock()
        self.chunk_threads = []
        self.chunk_errors = []
        # Decided once per recording: an encoder cannot change halfway through a file,
        # so the first chunk's answer is what every later chunk keeps.
        self.backend = None
        self.dropped = 0
        self.drops_reported = False

    def stop(self):
        self.stop_event.set()

    def cut_chunk(self):
        """Finish the chunk in progress now and continue recording into a new file."""
        self.cut_event.set()

    def _open_chunk(self, base, parts, index, splitting, origin, width, height):
        """Start the next encoder; without audio it writes straight into the chunk file."""
        output = free_chunk_path(base, index, splitting)
        stem = "video" if not splitting else f"video-{index:03d}"
        video = output if parts is None else parts / f"{stem}{base.suffix}"
        backend = self.backend or encoders.select(self.settings.file_format, self.settings.video_encoder,
                                                  size=(width, height))
        try:
            encoder = self._encoder(video, backend, width, height)
        except Exception as exc:
            if backend == encoders.SOFTWARE:
                raise
            # A card that failed the probe it was chosen by costs a GPU here, never a
            # recording: the same chunk opens again on the processor.  A partial file
            # from the attempt is removed first because FFmpeg refuses to overwrite.
            log.warning("Hardware encoder %s could not start: %s", backend, exc)
            if video.exists():
                video.unlink()
            encoder = self._encoder(video, encoders.SOFTWARE, width, height)
            self.warning.emit(tr("error.encoder_downgrade", name=encoders.describe(backend)))
            backend = encoders.SOFTWARE
        self.backend = backend
        self.encoder = encoder
        log.info("Recording chunk %s started with %s", index, encoders.describe(backend))
        return Chunk(video, output, origin)

    def _encoder(self, video, backend, width, height):
        return Encoder(video, width, height, self.fps, self.settings.file_format, self.settings.quality,
                       overlay=self.settings.overlay if self.settings.overlay_enabled else None,
                       overlay_path=self.overlay_path, backend=backend,
                       threads=perf.encode_threads(self.settings),
                       queue_frames=perf.encoder_queue_frames(self.settings, width * height * 4))

    def _close_chunk(self, chunk):
        """Close a finished chunk away from the capture thread so recording never pauses."""
        encoder, self.encoder = self.encoder, None
        if encoder is not None:
            chunk.dropped = encoder.dropped
        thread = threading.Thread(target=self._finalize_chunk, args=(chunk, encoder), daemon=True)
        with self.chunk_lock:
            self.chunk_threads.append(thread)
        thread.start()

    def _report_drops(self):
        """Tell the user once that frames were lost; a silent skip looks like a frozen picture."""
        if self.drops_reported or self.dropped < self.fps:
            return
        self.drops_reported = True
        log.warning("Encoder is behind the capture: %s frames dropped so far", self.dropped)
        self.warning.emit(tr("error.frame_drops", count=self.dropped))

    def _rotate(self, chunk, base, parts, index, splitting, width, height):
        """Hand the finished chunk to a finalizer and open the next one right away."""
        self._close_chunk(chunk)
        new = self._open_chunk(base, parts, index, splitting, time.monotonic(), width, height)
        log.info("Next recording chunk started: %s", new.video)
        self.chunk_rotated.emit(index)
        return new

    def _finalize_chunk(self, chunk, encoder):
        try:
            encoder.finish()
        except Exception as exc:
            log.exception("Chunk finalization failed: %s", chunk.video)
            with self.chunk_lock:
                self.chunk_errors.append(str(exc))
        else:
            chunk.complete = True
            log.info("Recording chunk finished: path=%s frames=%s dropped=%s",
                     chunk.video, chunk.frames, chunk.dropped)

    def _wait_for_chunks(self):
        """Every chunk file must be complete before its audio slice is muxed."""
        with self.chunk_lock:
            threads, errors = self.chunk_threads, self.chunk_errors
            self.chunk_threads, self.chunk_errors = [], []
        # One deadline for the whole batch: a single hung encoder must not turn
        # finalization into minutes per chunk while the GUI waits.
        deadline = time.monotonic() + self.FINALIZE_TIMEOUT
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                log.error("Chunk finalization timed out")
                errors.append(tr("error.encoder_timeout"))
        with self.chunk_lock:
            # A thread that outlived the deadline can still report its failure.
            errors.extend(self.chunk_errors)
        return errors

    def _written(self, path, size_limit):
        """Bytes FFmpeg has flushed so far; the file appears only after the first packets."""
        if not size_limit:
            return 0
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def run(self):
        seconds, byte_limit = limits(self.settings)
        splitting = bool(seconds or byte_limit)
        log.info("Capture worker starting: source=%s format=%s fps=%s audio=%s chunk_seconds=%s chunk_bytes=%s",
                 self.monitor.get("kind","monitor"),self.settings.file_format,self.fps,self.settings.audio_mode,seconds,byte_limit)
        path = None
        reservation = None
        error = None
        audio_error = None
        warning = None
        frames = 0
        audio = None
        parts = None
        parts_created = False
        tracks = []
        chunks = []
        saved = []
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path, reservation = reserve(self.directory, self.settings)
            if self.settings.audio_mode != "none":
                parts = self.directory / f".{path.stem}.parts"
                parts.mkdir()
                parts_created = True
                audio = AudioSession(self.settings, parts)
                audio.prepare()
            if self.monitor.get('kind') == 'window':
                from .window import source as window_source
                capture_source = window_source(self.monitor)
            else:
                capture_source = ScreenSource(self.monitor)
            log.debug("Capture worker: entering screen source")
            with capture_source as source:
                log.debug("Capture worker: source entered size=%sx%s", getattr(source, "width", None), getattr(source, "height", None))
                frame = source.grab()
                log.debug("First source frame received: type=%s bytes=%s", type(frame).__name__, getattr(frame, "nbytes", len(frame) if frame is not None else 0))
                width = getattr(source, "width", self.monitor["width"])
                height = getattr(source, "height", self.monitor["height"])
                start = time.monotonic()
                index = 1
                chunk = self._open_chunk(path, parts, index, splitting, start, width, height)
                chunks.append(chunk)
                if audio:
                    audio.start(start)
                self.encoder.write(frame)
                chunk.frames = frames = 1
                self.recording_started.emit(str(path))
                while not self.stop_event.is_set():
                    if audio:
                        audio.check()
                    if self.stop_event.wait(max(0, start + frames / self.fps - time.monotonic())):
                        break
                    frame = source.grab()
                    # Duplicate the last captured frame when capture is late, preserving duration.
                    target = max(frames + 1, int((time.monotonic() - start) * self.fps) + 1)
                    # Cap catch-up work to one second. A long capture stall
                    # should not produce an unbounded burst or delay stop.
                    target = min(target, frames + self.fps)
                    while frames < target and not self.stop_event.is_set():
                        # The cut is consumed here, next to the write it triggers,
                        # so a stop racing with it cannot leave an empty chunk.
                        if self.cut_event.is_set():
                            self.cut_event.clear()
                            if not splitting:
                                # Both ceilings are off, so the manual cut is what starts the numbering.
                                splitting = True
                                index, chunk.output = free_chunk_number(path, index)
                            index += 1
                            chunk = self._rotate(chunk, path, parts, index, True, width, height)
                            chunks.append(chunk)
                        elif boundary(chunk.frames, self._written(chunk.video, byte_limit), seconds, byte_limit, self.fps):
                            index += 1
                            chunk = self._rotate(chunk, path, parts, index, splitting, width, height)
                            chunks.append(chunk)
                        if not self.encoder.offer(frame):
                            # The encoder is behind, so this frame and the catch-up
                            # owed with it are written off rather than queued: keeping
                            # the duration by duplicating frames is what made a loaded
                            # PC stall, and a recording that skips is still a recording.
                            self.dropped += target - frames
                            frames = target
                            self._report_drops()
                            break
                        frames += 1
                        chunk.frames += 1
                        if frames % (self.fps * 5) == 0:
                            log.trace("Capture progress: frames=%s", frames)
        except Exception as exc:
            log.exception("Capture worker failed")
            error = str(exc)
        finally:
            self.stop_event.set()
            if self.dropped:
                log.warning("Recording lost %s frames to a busy encoder of %s written", self.dropped, frames)
            self.finalizing.emit()
            if audio:
                try:
                    tracks = audio.finish(check=audio.origin is not None)
                except Exception as exc:
                    audio_error = str(exc)
            if self.encoder:
                self._close_chunk(chunks[-1])
            chunk_errors = self._wait_for_chunks()
        if chunk_errors:
            error = "\n".join([item for item in [error, *chunk_errors] if item])
        done = [chunk for chunk in chunks if chunk.complete and chunk.video.exists()]
        if len(done) == 1:
            # A recording that never reached a boundary keeps the plain reserved name.
            done[0].output = path
        if audio_error and not done:
            error = f"{error}\n{audio_error}" if error else audio_error
        if audio and audio_error and done:
            # Audio is optional to recoverability: publish the finalized video
            # and leave the WAV/parts folder available for manual recovery.
            try:
                for chunk in done:
                    shutil.move(str(chunk.video), str(chunk.output))
            except OSError as exc:
                error = f"{audio_error}\n{exc}"
            else:
                saved = [chunk.output for chunk in done]
                warning = (f"{audio_error}\n{tr('error.audio_video_saved', path=saved[0])}"
                           f"\n{tr('error.parts_saved', path=parts)}")
        elif audio and done:
            # Completed chunks are published even when a later one failed, so a
            # broken chunk cannot discard minutes of usable recording.
            for chunk in done:
                try:
                    mux_audio(chunk.video, tracks, chunk.output, self.settings, chunk.frames / self.fps,
                              max(0.0, chunk.origin - audio.origin))
                except Exception as exc:
                    error = str(exc) if not error else f"{error}\n{exc}"
                    break
                saved.append(chunk.output)
                try:
                    chunk.video.unlink()
                except OSError:
                    log.exception("Chunk saved, but its temporary video could not be removed: %s", chunk.video)
            if not audio_error and len(saved) == len(done):
                try:
                    for file in [track[0] for track in tracks]:
                        file.unlink()
                    parts.rmdir()
                except OSError:
                    log.exception("Recording saved, but temporary parts could not be removed: %s", parts)
        elif not audio and done:
            for chunk in done:
                try:
                    os.replace(chunk.video, chunk.output)
                except OSError as exc:
                    error = str(exc) if not error else f"{error}\n{exc}"
                    break
                saved.append(chunk.output)
        # A failed start (for example, a window closed while audio was being
        # prepared) must not strand empty WAV files and a hidden parts folder.
        if error and not frames and parts_created and parts.exists():
            try:
                for item in parts.iterdir():
                    if item.is_file():
                        item.unlink()
                parts.rmdir()
                log.debug("Incomplete temporary recording parts removed")
            except OSError:
                log.exception("Could not remove incomplete temporary parts: %s", parts)
        log.debug("Capture worker finished: frames=%s chunks=%s failed=%s",frames,len(done),bool(error))
        if self.overlay_path:
            try:
                os.unlink(self.overlay_path)
                log.debug("Prepared overlay removed: %s", self.overlay_path)
            except OSError:
                log.exception("Failed to remove prepared overlay: %s", self.overlay_path)
        if reservation:
            try:
                reservation.rmdir()
            except OSError:
                pass
        if error:
            suffix = "\n" + tr("error.file_incomplete", path=path) if path and path.exists() else ""
            if saved:
                suffix += "\n" + tr("error.chunks_kept", count=len(saved), directory=str(saved[0].parent))
            if parts and parts.exists():
                suffix += "\n" + tr("error.parts_saved", path=parts)
            self.failed.emit(error + suffix)
            return
        for output in saved:
            self.segment_saved.emit(str(output))
        if saved:
            log.info("Recording saved: %s chunks=%s", saved[0], len(saved))
            self.recording_saved.emit(str(saved[0]))
        if warning:
            self.warning.emit(warning)
