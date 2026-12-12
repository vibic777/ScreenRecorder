from screenrec.localization import tr
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from imageio_ffmpeg import get_ffmpeg_exe
from screenrec.config.recording import video_options
from screenrec.logger.logger import get_logger
log = get_logger(__name__)


class Encoder:
    """Write BGRA frames from its own thread, finalize on EOF, keep diagnostics out of pipes.

    Capture and encoding are separate jobs: a frame handed to `offer` is copied into a
    bounded queue and the capture thread continues immediately, so a slow encoder costs
    a dropped frame instead of a frozen screen.  That is what OBS does and it is why a
    recording never stops because the machine had something else to do.
    """
    # A single pipe write stuck this long means FFmpeg is wedged, not merely slow.
    WRITE_TIMEOUT = 15
    # Frames waiting for the encoder. Six 1080p BGRA frames are about 50 MB, which is
    # a fifth of a second of recording: enough to absorb a disk hiccup, short enough
    # that falling behind is reported rather than hidden in a buffer.
    QUEUE_FRAMES = 6

    def __init__(self, path: Path, width: int, height: int, fps: int, file_format="mp4", quality="balanced",
                 overlay=None, overlay_path=None, backend=None, threads=None, queue_frames=None):
        if width <= 0 or height <= 0 or fps <= 0:
            raise ValueError("Frame dimensions and FPS must be positive")
        self.frame_bytes = width * height * 4
        self.backend = backend
        if path.exists():
            raise FileExistsError(tr("error.file_exists", path=path))
        self.overlay_directory = None
        from .overlay import enabled, prepare, ffmpeg_options
        if overlay_path is None and enabled(overlay):
            self.overlay_directory = tempfile.TemporaryDirectory(prefix="screenrec-overlay-")
            try:
                overlay_path = prepare(overlay, width, height, Path(self.overlay_directory.name) / "overlay.png")
            except BaseException:
                self.overlay_directory.cleanup()
                raise
        log.debug("Encoder setup: width=%s height=%s fps=%s format=%s backend=%s threads=%s overlays=%s",
                  width, height, fps, file_format, backend, threads, overlay_path is not None)
        self.errors = None
        self.process = None
        self.timed_out = False
        try:
            inputs, options = ffmpeg_options(
                video_options(file_format, quality, fps, backend=backend, threads=threads), overlay_path)
            self.errors = tempfile.TemporaryFile()
            log.debug("Starting FFmpeg: input=%sx%s overlay=%s output=%s", width, height, overlay_path is not None, path)
            self.process = subprocess.Popen(
                [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-n",
                 "-f", "rawvideo", "-pixel_format", "bgra", "-video_size", f"{width}x{height}",
                 "-framerate", str(fps), "-i", "pipe:0"]
                + inputs + ["-an"] + options + [str(path)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.errors,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            log.debug("FFmpeg process started: pid=%s", self.process.pid)
        except BaseException:
            if self.errors is not None:
                self.errors.close()
            if self.overlay_directory:
                self.overlay_directory.cleanup()
            raise

        self.frames = 0
        self.dropped = 0
        self.frames_written = 0
        self._handed = 0
        self._queue = queue.Queue(maxsize=max(1, queue_frames or self.QUEUE_FRAMES))
        self._writer_error = None
        self._write_deadline = None
        self._watchdog_stop = threading.Event()
        self._watchdog = threading.Thread(target=self._watch_writes, daemon=True)
        self._watchdog.start()
        self._writer = threading.Thread(target=self._pump, daemon=True, name="encoder-pump")
        self._writer.start()

    def _watch_writes(self):
        while not self._watchdog_stop.wait(0.5):
            deadline = self._write_deadline
            if deadline is not None and time.monotonic() >= deadline:
                self.abort()
                return

    def _pump(self):
        """Drain the queue into FFmpeg, on this thread and no one else's."""
        while True:
            try:
                frame = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if frame is None:
                return
            self._write_deadline = time.monotonic() + self.WRITE_TIMEOUT
            try:
                self._write_all(frame)
            except BaseException as exc:
                # The child is gone or the pipe is closed: report it where it can be
                # seen and let queued frames go rather than waiting for a dead encoder.
                self._fail(exc)
                return
            finally:
                self._write_deadline = None
            self.frames_written += 1

    def _write_all(self, frame):
        while frame:
            written = self.process.stdin.write(frame)
            if not written:
                raise BrokenPipeError(tr("error.encoder_exited"))
            frame = frame[written:]

    def _fail(self, exc):
        if self._writer_error is None:
            self._writer_error = exc if isinstance(exc, BaseException) else RuntimeError(str(exc))
            log.error("Encoder writer failed: %s", self._writer_error)
        self._drain()

    def _drain(self):
        """Discard what the capture queued but a dead encoder will never take."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return
            self.dropped += 1

    def _check(self, frame):
        frame = memoryview(frame).cast("B")
        if frame.nbytes != self.frame_bytes:
            raise ValueError("Unexpected BGRA frame size")
        if self._writer_error is not None:
            raise self._writer_error
        if self.process.poll() is not None:
            raise RuntimeError(tr("error.encoder_exited"))
        return frame

    def offer(self, frame):
        """Queue a frame if the encoder can still take it; False means it is behind.

        Dropping the frame is the whole point: the capture thread keeps up with the
        screen and the recording survives, rather than a blocked pipe stalling the
        display and then aborting the file.
        """
        frame = self._check(frame)
        try:
            self._queue.put_nowait(frame)
        except queue.Full:
            self.dropped += 1
            return False
        self._handed += 1
        self.frames += 1
        return True

    def write(self, frame):
        """Queue a frame and wait until FFmpeg has it, for callers that need that guarantee."""
        frame = self._check(frame)
        index = self._handed
        deadline = time.monotonic() + self.WRITE_TIMEOUT
        while True:
            try:
                self._queue.put(frame, timeout=0.2)
                break
            except queue.Full:
                if self._writer_error is not None:
                    raise self._writer_error
                if time.monotonic() >= deadline:
                    self._give_up()
        self._handed += 1
        self.frames += 1
        while self.frames_written <= index:
            if self._writer_error is not None:
                raise self._writer_error
            if time.monotonic() >= deadline:
                self._give_up()
            time.sleep(0.005)

    def _give_up(self):
        """Kill the wedged child and report why the frame never reached it."""
        self.abort()
        # The writer only notices a dead child when its blocked write returns, which is
        # what the kill above causes: waiting briefly gives the caller the real error
        # instead of a timeout that hides it.
        for _ in range(20):
            if self._writer_error is not None:
                raise self._writer_error
            time.sleep(0.05)
        raise RuntimeError(tr("error.encoder_timeout"))

    def pending(self):
        return max(0, self._handed - self.frames_written)

    def abort(self):
        if self.process.poll() is None:
            log.critical("Encoder timeout: terminating process")
            self.timed_out = True
            try:
                self.process.kill()
            except ProcessLookupError:
                pass

    def finish(self):
        watchdog = threading.Timer(self.WRITE_TIMEOUT, self.abort)
        watchdog.daemon = True
        watchdog.start()
        try:
            # The writer thread has the frames the capture already handed over; the
            # pipe may only be closed once they are in FFmpeg or the recording loses
            # its last seconds.  A dead writer cannot be waited for.
            queued = self.pending()
            try:
                self._queue.put(None, timeout=self._drain_wait())
            except queue.Full:
                # A wedged encoder must not turn a stop into a hang: dropping the
                # tail here is what lets the watchdog kill FFmpeg and finish anyway.
                log.warning("Encoder is %s frames behind at the end of the recording", queued)
            self._writer.join(max(1.0, self._drain_wait()))

            if self._writer.is_alive():
                self.abort()
                self._writer.join(2)
            # Closing a large buffered pipe may itself block while FFmpeg
            # drains input. Do it outside this thread so the watchdog can
            # still kill FFmpeg and unblock the writer on Windows.
            def close_stdin():
                try:
                    self.process.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
            closer = threading.Thread(target=close_stdin, daemon=True)
            closer.start()
            closer.join(self.WRITE_TIMEOUT + 1)
            if closer.is_alive():
                self.abort()
                closer.join(2)
                raise RuntimeError(tr("error.encoder_timeout"))
            try:
                code = self.process.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                self.abort()
                raise RuntimeError(tr("error.encoder_timeout"))
            self.errors.seek(0)
            diagnostic = self.errors.read().decode("utf-8", errors="replace").strip()
            log.debug("Encoder exit: code=%s timed_out=%s frames=%s dropped=%s",
                      code, self.timed_out, self.frames_written, self.dropped)
            if code or self.timed_out:
                log.error("Encoder finalization failed")
                raise RuntimeError(diagnostic or tr("error.encoder_timeout"))
            if self._writer_error is not None:
                log.error("Encoder lost frames before the recording ended")
                raise RuntimeError(str(self._writer_error))
        finally:
            watchdog.cancel()
            self._watchdog_stop.set()
            self._watchdog.join(2)
            # A child that outlives the bounded graceful wait must never turn
            # cleanup into an unbounded GUI shutdown. Escalate once and bound
            # reaping as well; close the pipe and diagnostics on every path.
            try:
                if self.process.poll() is None:
                    try:
                        self.process.kill()
                    except ProcessLookupError:
                        pass
                    except OSError:
                        log.exception("Could not terminate encoder process")
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        log.critical("Encoder process did not exit after kill")
                    except OSError:
                        log.exception("Could not reap encoder process")
                    except Exception:
                        log.exception("Unexpected error while reaping encoder process")
            finally:
                try:
                    if self.process.stdin and not self.process.stdin.closed:
                        self.process.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
                self.errors.close()
                if self.overlay_directory:
                    self.overlay_directory.cleanup()

    def _drain_wait(self):
        """How long the queued frames may take to reach FFmpeg, bounded either way.

        Half a second per queued frame is generous for an encoder that is merely busy
        and short enough that a wedged one is killed instead of delaying the stop.
        """
        if self._writer_error is not None:
            return 0.0
        return min(self.WRITE_TIMEOUT, max(1.0, 0.5 * self.pending()))
