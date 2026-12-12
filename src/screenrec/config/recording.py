from screenrec.localization import tr
import os

FORMATS = {"mp4": "MP4 (H.264)", "mkv": "MKV (H.264)", "webm": "WebM (VP9)"}
# Display labels live in the locales: settings.quality.<key>, settings.audio_mode.<key>.
QUALITIES = ("high", "balanced", "compact")
AUDIO_MODES = ("none", "microphone", "system", "both")
CRF = {"mp4": {"high": 18, "balanced": 23, "compact": 30},
       "mkv": {"high": 18, "balanced": 23, "compact": 30},
       "webm": {"high": 24, "balanced": 32, "compact": 40}}


def is_legacy():
    return os.environ.get("SCREENREC_QT") == "PySide2"


def video_options(file_format, quality, fps, backend=None, threads=None):
    """Output arguments for one recording chunk, from the encoder this chunk will use.

    `backend` is a codec name rather than a preference because it has to match what
    `screenrec.config.encoders` already proved: a name that cannot start on this
    machine belongs to the fallback path, not to a recording that dies at its first
    frame.  `threads` bounds the worker count of a CPU encode; hardware encoders
    ignore it because their work never reaches these processes.
    """
    from .encoders import HARDWARE_FORMATS, SOFTWARE, hardware_options
    if file_format not in FORMATS or quality not in QUALITIES:
        raise ValueError(tr("error.recording_options"))
    if backend and backend != SOFTWARE:
        if file_format not in HARDWARE_FORMATS:
            raise ValueError(tr("error.recording_options"))
        return hardware_options(backend, file_format, quality, fps)
    if file_format == "webm":
        # Measured at 1080p30: x264 -preset ultrafast runs about 17x realtime while
        # VP9 -deadline realtime manages under 4x and VP8 is slower still, so the
        # weak machine profile lowers bitrates instead of swapping codecs.
        # Row-multithreading is what makes the two threads usable: without it a
        # bounded thread count costs throughput instead of converting it into latency.
        codec = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "6", "-b:v", "0",
                 "-row-mt", "1", "-tile-columns", "1"]
    else:
        codec = ["-c:v", "libx264", "-preset", "ultrafast"]
    if threads:
        codec = codec + ["-threads", str(threads)]
    return codec + ["-crf", str(CRF[file_format][quality]), "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-pix_fmt", "yuv420p", "-g", str(fps * 2)] + container_options(file_format)


def tab_stream_copy(file_format, overlay_enabled):
    """True when a browser recording needs no re-encode to reach its container.

    The extension already produced VP8 or VP9 inside a WebM stream.  Matroska and
    WebM carry both codecs unchanged, so a chunk only has to be remuxed unless an
    overlay has to be burned in or the target is H.264 in MP4.  The legacy player
    cannot open VP8/VP9, so that profile always re-encodes.
    """
    if is_legacy() or overlay_enabled:
        return False
    return file_format in ("webm", "mkv")


def container_options(file_format):
    if file_format != "mp4":
        return []
    # Qt5/WMF on Windows 8.1 is unreliable with fragmented MP4.  Keep the
    # streaming-friendly container for Qt6, but write a regular MP4 for the
    # legacy player so it can open recordings through QMediaPlayer.
    if is_legacy():
        return []
    return ["-movflags", "+frag_keyframe+empty_moov+default_base_moof"]
import os
