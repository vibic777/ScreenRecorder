"""Authenticated, loopback-only bridge for the bundled tabCapture extension."""
from screenrec.localization import tr
import hmac
import json
import os
import queue
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from screenrec.config.filenames import reserve
from urllib.parse import urlsplit, parse_qs

from screenrec.qt.QtCore import QThread, Signal
from imageio_ffmpeg import get_ffmpeg_exe
from screenrec.config.perf import DISCONNECT_SECONDS, tab_policy
from screenrec.config import encoders
from screenrec.config.recording import tab_stream_copy, video_options
from screenrec.config.segments import free_chunk_number, limits
from .audio import AudioSession
from .muxer import mux_audio
from screenrec.logger.logger import get_logger
log = get_logger(__name__)

# What this application understands, announced in /config so a newer extension paired
# with an older program never calls a route that does not exist.  The extension
# answers with its own list in /begin.
SPLIT_CAP = "split"
RESUME_CAP = "resume"
APP_CAPS = (SPLIT_CAP, RESUME_CAP)
# A loopback request that has not arrived for this long is worth a line in the log,
# and the application has to wait longer than the extension's own retry window or its
# patience is pointless.
WARN_CONTACT_GAP = 15
# Stopping means draining an upload queue that may hold several seconds of video.
STOP_GRACE = 60
# One shared deadline for every background chunk conversion still running at the end,
# extended by the length of the footage that has to be encoded.  Measured on 30 s of
# 1080p30 VP9 -> H.264: 6.4 s on one thread, 1.9 s on all of them, 0.1 s as a stream
# copy; 2x realtime is the slowest rate a weak machine reaches, so that is the factor.
CONVERT_TIMEOUT = 180
CONVERT_REALTIME = 2.0
CONVERT_WAIT_CAP = 900


@dataclass
class TabChunk:
    """One browser chunk: the received stream, its encoded form and where it lands."""
    index: int
    raw: Path
    origin: float
    video: Path = None
    output: Path = None
    seconds: float = 0.0
    size: int = 0
    complete: bool = False
    encoded: bool = False


class TabSession:
    """The HTTP end of one tab recording.

    Each chunk is a separate raw WebM file.  The extension stops and restarts only its
    MediaRecorder, never the media stream, the port or the pairing token, so a chunk
    boundary cannot interrupt the connection: that is the whole reason a tab recording
    survives past its first thirty minutes.
    """

    def __init__(self, path, settings, base=None, parts=None, splitting=False):
        self.path = Path(path)
        self.settings = settings
        self.base = Path(base) if base is not None else self.path
        self.parts = Path(parts) if parts is not None else self.path.parent
        self.splitting = bool(splitting)
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.started = threading.Event()
        self.ended = threading.Event()
        self.stop_requested = False
        self.ready = False
        self.error = None
        self.title = ""
        self.origin = None
        self.last_contact = time.monotonic()
        self.sequence = 0
        self.partial_sequence = None
        self.partial_offset = 0
        self.partial_total = None
        self.chunk_start = 0
        self.written = 0
        self.queued = 0
        self.index = 1
        self.rotations = 0
        self.split_requested = False
        self.pending_rotations = []
        self.caps = set()
        self.extension_version = ""
        self.sealed = False
        self.current = TabChunk(1, self.path, time.monotonic())
        self.chunks = [self.current]
        self.rotated = queue.Queue()
        self.stream = self.path.open("wb")
        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
            self.server.daemon_threads = True
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()
        except BaseException:
            if hasattr(self, "server"):
                self.server.server_close()
            self.stream.close()
            raise

    @property
    def pairing_code(self):
        return f"{self.server.server_port}:{self.token}"

    @property
    def can_split(self):
        return SPLIT_CAP in self.caps

    def control(self):
        """The reply to /config, including everything the extension may change about itself."""
        return {"ready": self.ready, "stop": self.stop_requested, "split": self.split_requested,
                "fps": self.settings.fps, "quality": self.settings.quality, "caps": list(APP_CAPS),
                "tab": tab_policy(self.settings), "chunk": self.index}

    def request_split(self):
        """Ask the extension to finish the chunk in progress on its next request."""
        with self.lock:
            if self.can_split and not self.sealed and not self.split_requested:
                self.split_requested = True
                return True
        return False

    def take_rotations(self):
        """Chunk numbers that began since the last look, for the tray label."""
        with self.lock:
            started, self.pending_rotations = self.pending_rotations, []
        return started

    def _close_stream(self):
        if self.stream is not None:
            try:
                self.stream.close()
            except OSError:
                log.exception("Could not close a finished tab chunk: %s", self.path)
            self.stream = None

    def _seal(self):
        """Store the chunk in progress and tell the converter nothing more is coming.

        The caller holds the lock, because /end and /abort answer from inside it and
        the lock is not reentrant.
        """
        if self.sealed:
            return
        self.sealed = True
        self._close_stream()
        finished = self.current
        finished.seconds = time.monotonic() - finished.origin
        finished.size = self.written
        finished.complete = True
        log.debug("Tab recording transfer sealed: %s bytes in chunk %s", finished.size, finished.index)
        self.rotated.put(finished)
        self.rotated.put(None)

    def seal(self):
        with self.lock:
            self._seal()

    def rotate(self):
        """Close the finished chunk and open the next one on the live stream.

        Called once the extension has stored the whole previous chunk, so the new file
        begins at the first byte that arrives after it.
        """
        with self.lock:
            if self.ended.is_set() or self.sealed:
                raise ValueError("Not recording")
            if self.partial_sequence is not None:
                raise ValueError("Incomplete chunk")
            if self.path.stat().st_size == 0:
                # A repeated request after a lost response, or a split too early to
                # hold anything: acknowledge it without opening an empty file.  The
                # request is cleared anyway or the extension would keep asking.
                self.split_requested = False
                return None
            now = time.monotonic()
            finished = self.current
            self._close_stream()
            self.splitting = True
            first = self.parts / "tab-001.webm"
            if finished.raw != first:
                # Numbering starts with the first split so the file that carries the
                # plain reserved name is never reused by a second chunk.
                os.replace(finished.raw, first)
                finished.raw = first
            finished.seconds = now - finished.origin
            finished.size = self.written
            finished.complete = True
            self.index = finished.index + 1
            self.current = TabChunk(self.index, self.parts / f"tab-{self.index:03d}.webm", now)
            self.chunks.append(self.current)
            self.path = self.current.raw
            self.stream = self.path.open("wb")
            self.sequence = 0
            self.written = 0
            self.chunk_start = 0
            self.partial_sequence = None
            self.partial_offset = 0
            self.partial_total = None
            self.split_requested = False
            self.rotations += 1
            self.pending_rotations.append(self.index)
            self.last_contact = now
            self.rotated.put(finished)
            log.info("Tab chunk %s closed: %s bytes in %.1f s; next chunk %s",
                     finished.index, finished.size, finished.seconds, self.index)
            return finished

    def handler(self):
        session = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                # The timeout applies per socket read, so a large part written slowly
                # to a scanned disk survives while a dead connection still drops.
                self.connection.settimeout(30)

            def log_message(self, *_):
                pass

            def reply(self, code, value):
                data = json.dumps(value).encode()
                self.send_response(code)
                origin = self.headers.get("Origin", "")
                if origin.startswith("chrome-extension://"):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Content-Type,X-ScreenRec-Token,X-Chunk-Size,X-Queued")
                self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def allowed(self):
                origin = self.headers.get("Origin", "")
                # Bytes keep compare_digest from raising on a non-ASCII token header.
                token = self.headers.get("X-ScreenRec-Token", "").encode("utf-8", "replace")
                return (self.headers.get("Host") == f"127.0.0.1:{session.server.server_port}"
                        and (not origin or origin.startswith("chrome-extension://"))
                        and hmac.compare_digest(token, session.token.encode()))

            def do_OPTIONS(self):
                if self.headers.get("Origin", "").startswith("chrome-extension://"):
                    self.reply(200, {})
                else:
                    self.reply(403, {"error": "Extension origin required"})

            def do_GET(self):
                if not self.allowed():
                    self.reply(403, {"error": "Invalid session"})
                    return
                if self.path != "/config":
                    self.reply(404, {})
                    return
                with session.lock:
                    session.last_contact = time.monotonic()
                    value = session.control()
                self.reply(200, value)

            def do_POST(self):
                if not self.allowed():
                    self.reply(403, {"error": "Invalid session"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                    parsed = urlsplit(self.path)
                    max_length = tab_policy(session.settings)["part"] if parsed.path == "/chunk" else 32 * 1024 * 1024
                    if not 0 <= length <= max_length:
                        self.reply(413, {"error": "Chunk too large"})
                        return
                    if parsed.path == "/chunk":
                        with session.write_lock:
                            body = self.rfile.read(length)
                            if len(body) != length:
                                raise ValueError("Incomplete upload")
                            try:
                                session.accept_chunk(parsed, body, self.headers)
                            except (ValueError, OSError) as exc:
                                self.reply(409, {"error": str(exc)})
                                return
                            # Commands ride along on the data path: a throttled timer
                            # must not be the only way the extension learns to stop.
                            with session.lock:
                                control = {"ok": True, "stop": session.stop_requested, "split": session.split_requested}
                        self.reply(200, control)
                        return
                    with session.write_lock:
                        body = self.rfile.read(length)
                        if len(body) != length:
                            raise ValueError("Incomplete upload")
                    with session.lock:
                        if parsed.path == "/begin":
                            if not session.ready or session.started.is_set() or session.stop_requested or session.ended.is_set():
                                self.reply(409, {"error": "Session not ready or already recording"})
                                return
                            value = json.loads(body)
                            if not isinstance(value, dict):
                                raise ValueError("Expected a JSON object")
                            session.title = str(value.get("title", tr("error.tab_default_title")))[:250]
                            session.caps = {item for item in value.get("caps", []) if isinstance(item, str)}
                            session.extension_version = str(value.get("version", ""))[:16]
                            session.origin = time.monotonic()
                            session.current.origin = session.origin
                            session.started.set()
                        elif parsed.path == "/split":
                            if not session.started.is_set() or session.ended.is_set():
                                self.reply(409, {"error": "Not recording"})
                                return
                            if not session.can_split:
                                self.reply(409, {"error": "The extension does not support chunk splits"})
                                return
                        elif parsed.path == "/end":
                            if not session.started.is_set():
                                self.reply(409, {"error": "Not recording"})
                                return
                            if session.partial_sequence is not None:
                                self.reply(409, {"error": "Incomplete chunk"})
                                return
                            session._seal()
                            session.ended.set()
                        elif parsed.path == "/abort":
                            value = json.loads(body)
                            if not isinstance(value, dict):
                                raise ValueError("Expected a JSON object")
                            session.error = str(value.get("error", tr("error.tab_capture_stopped")))[:1000]
                            session._seal()
                            session.ended.set()
                        else:
                            self.reply(404, {})
                            return
                        session.last_contact = time.monotonic()
                    if parsed.path == "/split":
                        # Rotation waits for the write lock so it cannot re-open a file
                        # while another part of the finished chunk is still stored.
                        with session.write_lock:
                            try:
                                finished = session.rotate()
                            except (ValueError, OSError) as exc:
                                self.reply(409, {"error": str(exc)})
                                return
                        self.reply(200, {"ok": True, "chunk": session.index, "split": bool(finished)})
                        return
                    self.reply(200, {"ok": True})
                except (ValueError, OSError, TypeError) as exc:
                    try:
                        self.reply(400, {"error": str(exc)})
                    except OSError:
                        # An upload the browser gave up on has nowhere to report to.
                        log.debug("Bridge request failed on a closed connection: %s", exc)
        return Handler

    def accept_chunk(self, parsed, body, headers):
        with self.lock:
            if not self.started.is_set() or self.ended.is_set():
                raise ValueError("Not recording")
            query = parse_qs(parsed.query)
            sequence = int(query.get("seq", ["-1"])[0])
            if sequence < 0:
                raise ValueError("Invalid sequence")
            offset = int(query.get("part", ["0"])[0])
            if offset < 0:
                raise ValueError("Invalid chunk offset")
            total = int(headers.get("X-Chunk-Size", "-1"))
            if total <= 0 or not body or offset + len(body) > total:
                raise ValueError("Invalid chunk size")
            try:
                self.queued = max(0, int(headers.get("X-Queued", self.queued)))
            except ValueError:
                pass
            if sequence == self.sequence:
                if self.partial_sequence is None:
                    if offset:
                        raise ValueError("Out-of-order chunk part")
                    self.partial_offset = 0
                elif offset > self.partial_offset:
                    raise ValueError("Out-of-order chunk part")
                if self.partial_sequence is not None and total != self.partial_total:
                    raise ValueError("Chunk size changed during upload")
                # A retried part rewrites the bytes already stored instead of being
                # refused: the response of a stored upload gets lost on a busy link,
                # and dropping the retry is what used to end a healthy recording.
                self.stream.seek(self.chunk_start + offset)
                self.stream.write(body)
                self.partial_sequence = sequence
                self.partial_total = total
                self.partial_offset = max(self.partial_offset, offset + len(body))
                if self.partial_offset >= total:
                    self.written = self.chunk_start = self.partial_offset
                    self.stream.seek(self.written)
                    self.stream.flush()
                    self.sequence += 1
                    self.partial_sequence = None
                    self.partial_offset = 0
                    self.partial_total = None
            elif sequence != self.sequence - 1:
                raise ValueError("Out-of-order chunk")
            self.last_contact = time.monotonic()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        with self.lock:
            self.ended.set()
            self._seal()
            self._close_stream()


class BrowserWorker(QThread):
    recording_started = Signal(str)
    recording_saved = Signal(str)
    segment_saved = Signal(str)
    failed = Signal(str)
    warning = Signal(str)
    finalizing = Signal()
    chunk_rotated = Signal(int)
    pairing_ready = Signal(str)
    tab_selected = Signal(str)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.stop_event = threading.Event()
        self.cut_event = threading.Event()
        self.encoder = None
        self.session = None
        self.convert_thread = None
        self.overlay_path = None
        self.chunk_lock = threading.Lock()
        self.chunk_errors = []

    def stop(self):
        self.stop_event.set()
        if self.session:
            self.session.stop_requested = True

    def cut_chunk(self):
        """Finish the tab chunk in progress now and continue into the next file."""
        self.cut_event.set()

    @property
    def supports_cut(self):
        """Cutting needs an extension that can rotate its encoder, so it is unknown
        until /begin reports its capabilities."""
        session = self.session
        return bool(session and session.can_split and not session.sealed)

    def _watch_limits(self, session, seconds, byte_limit):
        """Ask for the next chunk when the one in progress reached a ceiling."""
        if self.cut_event.is_set():
            self.cut_event.clear()
            session.request_split()
            return
        if session.split_requested or session.sealed:
            return
        elapsed = time.monotonic() - session.current.origin
        if (seconds and elapsed >= seconds) or (byte_limit and session.written >= byte_limit):
            session.request_split()

    def _convert_loop(self, session):
        """Encode every finished chunk while the recording continues.

        Spreading the only expensive step of the tab path over the recording keeps a
        long session usable and stops the wait after Stop from growing with its length.
        """
        while True:
            try:
                chunk = session.rotated.get(timeout=1)
            except queue.Empty:
                continue
            if chunk is None:
                return
            try:
                self._encode_chunk(session, chunk)
            except Exception as exc:
                log.exception("Tab chunk conversion failed: %s", chunk.raw)
                with self.chunk_lock:
                    self.chunk_errors.append(f"{chunk.raw.name}: {exc}")
            else:
                chunk.encoded = True
                log.info("Tab chunk %s encoded: %s", chunk.index, chunk.video)

    def _encode_chunk(self, session, chunk):
        """Turn one received WebM chunk into the requested format."""
        from .overlay import enabled, ffmpeg_options, load_image, prepare
        from screenrec.config.templates import validate
        suffix = f".{self.settings.file_format}"
        # Mid-recording the conversion has to leave the capture its core; by the time the
        # last chunk is sealed the capture is over, so the whole machine is free again.
        threads = "0" if self.stop_event.is_set() else str(tab_policy(self.settings)["threads"])
        chunk.video = session.parts / (f"video-{chunk.index:03d}{suffix}" if session.splitting else f"video{suffix}")
        if chunk.size <= 0 or not chunk.raw.exists() or chunk.raw.stat().st_size == 0:
            raise RuntimeError(tr("error.tab_no_video"))
        template = validate(self.settings.overlay) if self.settings.overlay_enabled else {}
        overlay_on = enabled(template) if template else False
        if tab_stream_copy(self.settings.file_format, overlay_on):
            # The browser already produced VP9 (or VP8) inside a WebM stream, and
            # Matroska and WebM carry it unchanged: no re-encode, no lost quality,
            # and a chunk that took seconds to convert now takes a fraction.
            command = [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-n", "-i", str(chunk.raw),
                       "-an", "-c", "copy", str(chunk.video)]
        else:
            overlay_path = None
            if overlay_on and self.overlay_path is None:
                image = load_image(template["image"]["path"]) if template["image"]["enabled"] else None
                from imageio_ffmpeg import read_frames
                reader = read_frames(str(chunk.raw))
                try:
                    size = next(reader)["size"]
                finally:
                    reader.close()
                self.overlay_path = prepare(template, *size, session.parts / "overlay.png", image)
            self._encode_with_overlay(session, chunk, overlay_on, threads)
            return
        log.debug("Converting tab chunk %s: copy=True", chunk.index)
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                timeout=max(120, chunk.seconds * 10), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace") or tr("error.mux_failed"))

    def _encode_with_overlay(self, session, chunk, overlay_on, threads):
        """Re-encode one tab chunk, on the card when there is one that can take it.

        Chunks are converted one at a time, so this opens at most a single encoder
        session and never competes with itself.  A card that fails mid-recording --
        driver limit, a resolution it will not touch -- costs a log line, because the
        software path is tried again with the same chunk.
        """
        from .overlay import ffmpeg_options
        order = [encoders.select(self.settings.file_format, self.settings.video_encoder), encoders.SOFTWARE]
        error = None
        for backend in dict.fromkeys(order):
            inputs, options = ffmpeg_options(
                video_options(self.settings.file_format, self.settings.quality, self.settings.fps, backend=backend),
                self.overlay_path if overlay_on else None)
            command = [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(chunk.raw)] + inputs
            command += ["-an", "-r", str(self.settings.fps)]
            if backend == encoders.SOFTWARE:
                command += ["-threads", threads]
            command += options + [str(chunk.video)]
            log.debug("Converting tab chunk %s: backend=%s threads=%s", chunk.index, backend, threads)
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, timeout=max(120, chunk.seconds * 10),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if not result.returncode:
                return
            error = result.stderr.decode(errors="replace").strip()
            log.warning("Tab chunk %s could not be encoded with %s: %s", chunk.index, backend, error[:200])
            # The failed attempt may have left a torn file where the next one is written.
            chunk.video.unlink(missing_ok=True)
        raise RuntimeError(error or tr("error.mux_failed"))
    def _names(self, chunks, output):
        """Number files only when the recording really produced several chunks."""
        if len(chunks) == 1:
            chunks[0].output = output
            return
        index = 1
        for chunk in chunks:
            index, chunk.output = free_chunk_number(output, index)
            index += 1

    def _publish(self, chunks, output, tracks, audio_origin, started):
        """Hand every finished chunk to the recordings folder; returns (saved, error)."""
        saved, error = [], None
        self._names(chunks, output)
        for chunk in chunks:
            try:
                if tracks:
                    # The audio runs continuously, so each chunk takes its own slice
                    # of it from the moment the chunk began.
                    mux_audio(chunk.video, tracks, chunk.output, self.settings, chunk.seconds,
                              max(0.0, chunk.origin - audio_origin) if started else 0.0)
                    chunk.video.unlink()
                else:
                    os.replace(chunk.video, chunk.output)
            except Exception as exc:
                log.exception("Tab chunk could not be published: %s", chunk.raw)
                error = str(exc) if not error else f"{error}\n{exc}"
                break
            saved.append(chunk.output)
        return saved, error

    def _clean(self, parts, chunks, tracks, keep):
        """Remove the temporary folder unless something has to stay for recovery."""
        if keep or not parts or not parts.exists():
            return False
        try:
            for chunk in chunks:
                for path in (chunk.raw, chunk.video):
                    if path and path.exists():
                        path.unlink()
            for path, _offset in tracks:
                if Path(path).exists():
                    Path(path).unlink()
            if self.overlay_path and self.overlay_path.exists():
                self.overlay_path.unlink()
            parts.rmdir()
        except OSError:
            log.exception("Browser recording saved, but temporary parts could not be removed: %s", parts)
            return True
        return False

    def run(self):
        seconds, byte_limit = limits(self.settings)
        splitting = bool(seconds or byte_limit)
        log.info("Browser capture session starting: format=%s fps=%s audio=%s chunk_seconds=%s chunk_bytes=%s",
                 self.settings.file_format, self.settings.fps, self.settings.audio_mode, seconds, byte_limit)
        session = audio = parts = raw = output = reservation = None
        parts_created = False
        error = audio_error = None
        tracks, saved, chunks = [], [], []
        audio_origin = started = None
        try:
            directory = Path(self.settings.output_dir)
            directory.mkdir(parents=True, exist_ok=True)
            output, reservation = reserve(directory, self.settings)
            parts = directory / f".{output.stem}.parts"
            parts.mkdir()
            parts_created = True
            raw = parts / ("tab-001.webm" if splitting else "tab.webm")
            if self.settings.audio_mode != "none":
                audio = AudioSession(self.settings, parts)
                audio.prepare()
            session = self.session = TabSession(raw, self.settings, base=output, parts=parts, splitting=splitting)
            session.ready = True
            log.debug("Loopback bridge ready; awaiting browser")
            self.pairing_ready.emit(session.pairing_code)
            deadline = time.monotonic() + 300
            while not session.started.wait(0.05):
                if self.stop_event.is_set():
                    return
                if session.error:
                    raise RuntimeError(session.error)
                if time.monotonic() > deadline:
                    raise RuntimeError(tr("error.tab_connect_timeout"))
            if audio:
                audio.start(session.origin)
                audio_origin, started = audio.origin, True
            log.info("Browser connected; tab capture active")
            if splitting and not session.can_split:
                log.warning("The connected extension cannot split chunks; the tab recording stays one file")
            self.tab_selected.emit(session.title)
            self.recording_started.emit(str(output))
            self.convert_thread = threading.Thread(target=self._convert_loop, args=(session,), daemon=True)
            self.convert_thread.start()
            stop_deadline = None
            warned = False
            # The extension reports how much it still holds; a queue over the soft cap
            # means the disk or the processor cannot keep up with the chosen quality.
            soft_queue = tab_policy(self.settings)["queue"]
            behind = False
            while not session.ended.wait(0.05):
                if audio:
                    audio.check()
                if session.queued > soft_queue and not behind:
                    behind = True
                    log.warning("Tab upload queue behind: %s bytes waiting", session.queued)
                    self.warning.emit(tr("error.tab_behind"))
                elif session.queued * 2 < soft_queue:
                    behind = False
                for index in session.take_rotations():
                    self.chunk_rotated.emit(index)
                if self.stop_event.is_set():
                    session.stop_requested = True
                    stop_deadline = stop_deadline or time.monotonic() + STOP_GRACE
                    if time.monotonic() > stop_deadline:
                        raise RuntimeError(tr("error.tab_incomplete"))
                else:
                    self._watch_limits(session, seconds, byte_limit)
                gap = time.monotonic() - session.last_contact
                if gap > DISCONNECT_SECONDS:
                    raise RuntimeError(tr("error.tab_disconnected"))
                if gap > WARN_CONTACT_GAP and not warned:
                    warned = True
                    log.warning("The extension has not contacted the bridge for %s s", int(gap))
            duration = time.monotonic() - session.origin
            chunks = list(session.chunks)
            if session.error:
                # The extension gave up, but everything it delivered is real footage:
                # report the failure and still hand over the chunks that finished.
                error = session.error
            self.stop_event.set()
            self.finalizing.emit()
            for index in session.take_rotations():
                self.chunk_rotated.emit(index)
            if audio:
                try:
                    tracks = audio.finish()
                except Exception as exc:
                    audio_error = str(exc)
                    log.exception("Browser tab audio finalization failed")
                audio = None
            log.debug("Browser transfer complete in %.1f s; publishing chunks", duration)
            session.seal()
            session.close()
            session = self.session = None
        except Exception as exc:
            log.exception("Browser capture failed")
            error = f"{error}\n{exc}" if error else str(exc)
        finally:
            self.stop_event.set()
            if session:
                chunks = chunks or list(session.chunks)
                try:
                    session.seal()
                    session.close()
                except Exception as exc:
                    log.exception("Could not close browser capture session")
                    error = f"{error}\n{exc}" if error else str(exc)
                self.session = None
            if audio and not tracks and not audio_error:
                try:
                    tracks = audio.finish(check=False)
                except Exception:
                    log.exception("Could not finish the audio tracks of a failed tab recording")
            thread, self.convert_thread = self.convert_thread, None
            if thread:
                # Only the chunk recorded after the last rotation is still unconverted, and
                # it has no runway left: the wait has to cover its real length instead of a
                # fixed guess, or the tail of a long session is reported as lost footage.
                pending = sum(chunk.seconds for chunk in chunks if chunk.complete and not chunk.encoded)
                budget = min(CONVERT_WAIT_CAP, CONVERT_TIMEOUT + int(pending / CONVERT_REALTIME))
                thread.join(budget)
                if thread.is_alive():
                    log.error("Tab chunk conversion did not finish within %s s", budget)
                    with self.chunk_lock:
                        self.chunk_errors.append(tr("error.encoder_timeout"))
            with self.chunk_lock:
                failures, self.chunk_errors = self.chunk_errors, []
            for message in failures:
                error = f"{error}\n{message}" if error else message
            # A session that never received a frame has nothing to recover, so it must
            # not leave an empty hidden folder behind.  Runs here as well because a
            # cancelled pairing returns before any of the publication code.
            if parts_created and parts and parts.exists() and not any(
                    chunk.raw.exists() and chunk.raw.stat().st_size for chunk in chunks):
                try:
                    for item in parts.iterdir():
                        if item.is_file():
                            item.unlink()
                    parts.rmdir()
                except OSError:
                    log.exception("Could not clean cancelled browser session: %s", parts)
            if reservation:
                try:
                    reservation.rmdir()
                except OSError:
                    pass
        done = [chunk for chunk in chunks if chunk.encoded and chunk.video and chunk.video.exists()]
        if not done and error is None:
            error = tr("error.tab_no_video")
        if done:
            try:
                saved, publish_error = self._publish(done, output, tracks, audio_origin or 0.0, started)
            except Exception as exc:
                log.exception("Tab publication failed")
                publish_error = str(exc)
            if publish_error:
                error = f"{error}\n{publish_error}" if error else publish_error
        # Temporary files only matter when footage could not be published: a session
        # that failed after every chunk reached the folder leaves no hidden folder.
        stranded = [chunk for chunk in chunks if chunk.size and not chunk.encoded]
        if parts_created and self._clean(parts, chunks, tracks, keep=not saved or bool(stranded) or len(saved) < len(done)):
            log.info("Temporary tab parts kept for recovery: %s", parts)
        for path in saved:
            self.segment_saved.emit(str(path))
        if saved:
            log.info("Tab recording saved: %s chunks=%s", saved[0], len(saved))
            self.recording_saved.emit(str(saved[0]))
        if error:
            suffix = ""
            if saved:
                suffix += "\n" + tr("error.chunks_kept", count=len(saved), directory=str(saved[0].parent))
            if parts and parts.exists():
                suffix += "\n" + tr("error.parts_saved", path=parts)
            elif output and output.exists():
                suffix += "\n" + tr("error.file_incomplete", path=output)
            self.failed.emit(error + suffix)
        elif audio_error:
            # A failed microphone must not discard the tab video that arrived.
            self.warning.emit(f"{audio_error}\n{tr('error.audio_video_saved', path=saved[0])}")
