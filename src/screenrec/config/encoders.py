"""Encoder selection: the machine should be recording, not encoding.

A recording feels heavy when the encoder holds cores the screen capture and the user's
own program still need.  Measured at 1080p30 on this machine, x264 even at its cheapest
preset peaks at six cores while the GPU encoder of the same frame holds about one —
mostly the pixel copy — and costs a quarter of the CPU seconds.  The same numbers are
why the choice has to be proven rather than trusted: an encoder that merely appears in
`ffmpeg -encoders` still fails at start on an old driver, and a failure discovered at
the first recorded frame would lose the recording instead of the preference.
"""
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from screenrec.logger.logger import get_logger

log = get_logger(__name__)

# Proven order, cheap first: a card that can do H.264 in hardware beats any preset.
HARDWARE = ("h264_nvenc", "h264_qsv", "h264_amf")
SOFTWARE = "libx264"
# WebM's container spec accepts VP8/VP9/AV1 only, so a hardware H.264 encoder cannot
# be offered there; matroska and mp4 both carry it unchanged.
HARDWARE_FORMATS = ("mp4", "mkv")
PREFS = ("auto", "cpu", "gpu")
NAMES = {"h264_nvenc": "encoder.nvidia", "h264_qsv": "encoder.intel", "h264_amf": "encoder.amd",
         SOFTWARE: "encoder.cpu"}

_probe = {"done": False, "backend": None, "failed": set()}
_gate = threading.Lock()

# Measured with the bundled FFmpeg on this card: NVENC refuses to start below 145x64 and
# reports "Frame Dimension less than the minimum supported value" — after the process was
# already launched, so a recording would end with an empty file instead of a fallback.
# Quick Sync and AMF floors are similar but unproven here.  A frame that small is worth no
# GPU argument at all, so the hardware path starts with a margin over the figure measured.
MINIMUM_FRAME = (192, 192)


def usable(backend, width, height):
    """Whether this encoder can be trusted with a frame of that size."""
    return backend == SOFTWARE or (width >= MINIMUM_FRAME[0] and height >= MINIMUM_FRAME[1])


def quality_map(name):
    """The encoder's own quality dial, matched to the three levels the configurator offers.

    CRF is x264/libvpx vocabulary; hardware encoders expose a quantiser of similar
    reach but not the same scale, and the compact level is where they diverge most.
    """
    if name.endswith("_nvenc"):
        return {"high": 20, "balanced": 24, "compact": 30}
    if name == "h264_qsv":
        return {"high": 19, "balanced": 23, "compact": 28}
    if name == "h264_amf":
        return {"high": 20, "balanced": 24, "compact": 29}
    return {"high": 18, "balanced": 23, "compact": 30}


def ffmpeg_version():
    """(major, minor) of the FFmpeg this application ships with, read once.

    Option names move between releases and the encoder refuses a name it does not
    know at start, so the arguments have to be written for the binary in hand rather
    than for whichever release the code was written against.
    """
    if "version" in _probe:
        return _probe["version"]
    version = (0, 0)
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
        text = subprocess.run([get_ffmpeg_exe(), "-hide_banner", "-version"], capture_output=True, timeout=25,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        match = re.search(rb"version\s+n?(\d+)\.(\d+)", text)
        if match:
            version = (int(match.group(1)), int(match.group(2)))
    except (OSError, subprocess.SubprocessError, ValueError):
        log.debug("Could not read the bundled FFmpeg version", exc_info=True)
    log.info("Encoder probe uses FFmpeg %s", ".".join(str(part) for part in version))
    _probe["version"] = version
    return version


def hardware_options(name, file_format, quality, fps):
    """Output arguments for a GPU encoder, mirroring the software path's framing.

    Rate control is constant-quality with the bitrate ceiling removed: hardware
    encoders inflate a file badly when asked to hit a target bitrate on screen
    content, and the quantiser alone keeps both the size and the CPU predictable.
    """
    from .recording import container_options
    scale = quality_map(name)
    level = scale.get(quality, scale["balanced"])
    if name.endswith("_nvenc"):
        # FFmpeg 4.4 renamed the NVENC presets from speed words to p1..p7, and a binary
        # that has never heard of `p1` fails the whole encoder over it.
        preset = "p1" if ffmpeg_version() >= (4, 4) else "fast"
        codec = ["-c:v", name, "-preset", preset, "-rc", "vbr", "-cq", str(level), "-b:v", "0", "-bf", "0"]
    elif name == "h264_qsv":
        codec = ["-c:v", name, "-global_quality", str(level), "-look_ahead", "0"]
    else:
        codec = ["-c:v", name, "-quality", "speed", "-rc", "cqp", "-qp_i", str(level), "-qp_p", str(level)]
    return codec + ["-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p", "-g", str(fps * 2)] \
        + container_options(file_format)


def works(name, file_format, quality, fps):
    """Ask the encoder to actually encode three frames with the real arguments.

    A candidate that cannot start, or that writes a file the muxer never finished,
    is worse than useless: it fails on the user's first recording rather than here.
    """
    from .recording import video_options
    from imageio_ffmpeg import get_ffmpeg_exe
    options = video_options(file_format, quality, fps, backend=name)
    try:
        with tempfile.TemporaryDirectory(prefix="screenrec-encoder-") as directory:
            target = Path(directory) / ("probe." + file_format)
            result = subprocess.run(
                [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "lavfi", "-i", "color=c=black:size=320x240:rate=" + str(fps), "-frames:v", "3"]
                + options + [str(target)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return result.returncode == 0 and target.exists() and target.stat().st_size > 512
    except (OSError, subprocess.SubprocessError, ValueError):
        log.debug("Encoder probe failed for %s", name, exc_info=True)
        return False


def detect(file_format="mp4", quality="balanced", fps=30):
    """First GPU encoder that really encodes, or None; the question is asked once.

    A probe already running on the warm-up thread is not waited for here: the answer
    is only ever wanted before a recording starts, and a start must not pause on it.
    """
    if _probe["done"]:
        return _probe["backend"]
    if not _gate.acquire(blocking=False):
        return _probe["backend"]
    try:
        # Read the bundled FFmpeg version here rather than when the arguments are built:
        # the probe is the one place that is allowed to run a subprocess for it, and a
        # recording must not discover the number while its own pipe is open.
        ffmpeg_version()
        for name in HARDWARE:
            if name in _probe["failed"]:
                continue
            if works(name, file_format, quality, fps):
                log.info("Hardware encoder available: %s", name)
                _probe["backend"] = name
                break
            log.info("Hardware encoder unusable: %s", name)
            _probe["failed"].add(name)
        _probe["done"] = True
        return _probe["backend"]
    finally:
        _gate.release()


def warm(file_format="mp4", quality="balanced", fps=30):
    """Run the probe off the GUI thread so no recording start waits for a driver."""
    return detect(file_format, quality, fps)


def ready():
    return _probe["done"]


def select(file_format, preference="auto", available=None, size=None):
    """Which encoder this recording should use, without ever blocking to find out.

    An unfinished probe answers "processor": a recording that starts immediately must
    not wait on a driver, and switching encoders mid-file is not possible anyway.  A
    `size` too small for the card answers the same way, because the frame it cannot
    hold is a frame the processor encodes for nothing.
    """
    if preference not in PREFS or preference == "cpu" or file_format not in HARDWARE_FORMATS:
        return SOFTWARE
    if available is None:
        available = _probe["backend"] if (_probe["done"] or preference == "gpu") else None
        if preference == "gpu" and not _probe["done"]:
            available = detect(file_format, "balanced", 30)
    if available is None:
        if preference == "auto":
            log.info("Encoder probe still running; recording on the processor this time")
        return SOFTWARE
    if size and not usable(available, *size):
        log.info("Frame %sx%s is below the hardware encoder floor; recording on the processor", size[0], size[1])
        return SOFTWARE
    return available


def describe(backend):
    """What to call the encoder for the user: the card, not the FFmpeg codec name."""
    from screenrec.localization import tr
    return tr(NAMES.get(backend, NAMES[SOFTWARE]))


def reset():
    """Forget the probe result — used by the tests and after a settings change."""
    _probe.update({"done": False, "backend": None})
    _probe["failed"].clear()
