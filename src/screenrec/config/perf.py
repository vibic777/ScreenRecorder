"""Machine profile detection: a weak PC has to finish recordings, not win quality contests.

The tab bridge and both capture paths ask this module how hard they may push the
processor, because a two-core laptop with 4 GB of RAM loses recordings in exactly
the places a workstation does not: the browser encoder falls behind, the loopback
upload times out, and a background conversion steals the core the capture needs.
"""
import ctypes
import os
from pathlib import Path

MACHINE_MODES = ("auto", "low", "full")
# A machine at or below either figure is treated as weak when the profile is "auto".
LOW_CORES = 4
LOW_MEMORY_GB = 8
MEGABYTE = 1024 * 1024

# MediaRecorder is the only encoder the tab path controls, and it runs inside the
# browser process: on a weak machine the tab itself competes with the capture, so
# the stream it produces has to be cheap to move, not cleverly encoded.
TAB_BITRATES = {"full": {"high": 20 * 1000 * 1000, "balanced": 12 * 1000 * 1000, "compact": 5 * 1000 * 1000},
                "low": {"high": 8 * 1000 * 1000, "balanced": 5 * 1000 * 1000, "compact": 2500 * 1000}}
# VP9 first.  Measured with libvpx in realtime rate-control mode at 1080p30, VP8 is
# not the cheaper codec (2.4-2.8x realtime against VP9's 3.6-3.7x), so the weak
# profile does not trade codecs; VP8 only matters where VP9 is unavailable.
TAB_CODECS = ("vp9", "vp8")
# An in-flight blob is held in the browser process between uploads. Smaller parts
# survive a slow disk, and a stalled upload loses less of the queue when retried.
UPLOAD_PART_BYTES = {"full": 8 * MEGABYTE, "low": 4 * MEGABYTE}
# Crossing the soft cap is worth telling the user about; the hard cap is where the
# queue would grow larger than the recordings folder is worth.  A weak machine is
# expected to run a deeper queue routinely, so it is warned later.
QUEUE_SOFT_BYTES = {"full": 32 * MEGABYTE, "low": 64 * MEGABYTE}
QUEUE_HARD_BYTES = {"full": 384 * MEGABYTE, "low": 256 * MEGABYTE}
# How long the extension may keep retrying a dead loopback request before it gives
# up. The application watchdog has to outlive it or the retry is pointless.
RETRY_WINDOW_SECONDS = 45
DISCONNECT_SECONDS = 120

_cache = {}


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _bits(value):
    count = 0
    while value:
        count += value & 1
        value >>= 1
    return count


def usable_cores():
    """Processors this process may actually run on.

    ``os.cpu_count()`` reports every core the silicon has, including cores disabled
    in firmware or hidden from the process, which overrates a weak machine exactly
    when it matters.
    """
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            process = ctypes.c_size_t(0)
            system = ctypes.c_size_t(0)
            if kernel32.GetProcessAffinityMask(kernel32.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(system)):
                count = _bits(process.value)
                if count:
                    return count
        except (AttributeError, OSError, ValueError):
            pass
    elif hasattr(os, "sched_getaffinity"):
        try:
            return len(os.sched_getaffinity(0))
        except OSError:
            pass
    return os.cpu_count() or 1


def installed_memory_gb():
    """Physical RAM in gigabytes, or 0.0 when it cannot be read."""
    try:
        if os.name == "nt":
            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.ullTotalPhys / MEGABYTE / 1024, 1)
        else:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / 1024 / 1024, 1)
    except (AttributeError, OSError, ValueError, IndexError):
        pass
    return 0.0


def available_memory_gb():
    """Free physical RAM; 0.0 when it cannot be read."""
    try:
        if os.name == "nt":
            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.ullAvailPhys / MEGABYTE / 1024, 1)
        else:
            values = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
                fields = line.split()
                if fields:
                    values[fields[0].rstrip(":")] = int(fields[1])
            free = values.get("MemAvailable") or values.get("MemFree", 0) + values.get("Cached", 0)
            return round(free / 1024 / 1024, 1)
    except (AttributeError, OSError, ValueError, IndexError):
        pass
    return 0.0


def probe():
    """(cores, installed GB) read once per process; both are fixed for its lifetime."""
    result = _cache.get("probe")
    if result is None:
        result = _cache["probe"] = (usable_cores(), installed_memory_gb())
    return result


def is_weak(cores, memory_gb):
    return cores <= LOW_CORES or 0 < memory_gb <= LOW_MEMORY_GB


def detect(profile="auto", cores=None, memory_gb=None):
    """Effective machine profile: ``low`` means trade quality for reliability."""
    read_cores, read_memory = probe()
    cores = read_cores if cores is None else cores
    memory_gb = read_memory if memory_gb is None else memory_gb
    if profile not in MACHINE_MODES:
        profile = "auto"
    if profile == "low":
        low, source = True, "setting"
    elif profile == "full":
        low, source = False, "setting"
    else:
        low, source = is_weak(cores, memory_gb), "auto"
    return {"cores": cores, "memory_gb": memory_gb, "low": low, "source": source, "profile": profile}


def machine_profile(settings):
    return detect(getattr(settings, "machine_profile", "auto"))


def is_low(settings):
    return machine_profile(settings)["low"]


def summary(settings):
    """Human-readable profile for the status line: cores and RAM with the verdict."""
    profile = machine_profile(settings)
    return f"{profile['cores']}\u00d7{int(profile['memory_gb']) or '?'}GB {profile['source']}"


def tab_policy(settings, quality=None):
    """What the browser encoder should do, so the policy lives in Python, not in JS."""
    profile = machine_profile(settings)
    low = "low" if profile["low"] else "full"
    quality = quality or getattr(settings, "quality", "balanced")
    return {"low": profile["low"],
            "codecs": list(TAB_CODECS),
            "bitrate": TAB_BITRATES[low].get(quality, TAB_BITRATES[low]["balanced"]),
            "part": UPLOAD_PART_BYTES[low],
            "queue": QUEUE_SOFT_BYTES[low],
            "hardQueue": QUEUE_HARD_BYTES[low],
            "retry": RETRY_WINDOW_SECONDS,
            "threads": convert_threads(profile["cores"])}


def convert_threads(cores):
    """FFmpeg workers for background chunk conversion, leaving the capture its core."""
    if cores <= 2:
        return 1
    return max(1, cores // 2)


# A BGRA frame waiting for the encoder is real memory: 8 MB at 1080p, 33 MB at 4K.
# The queue only has to absorb jitter, so it is bounded in bytes as well as in frames
# and a weak machine never parks a tenth of its RAM in it.
ENCODER_QUEUE_BYTES = {"full": 48 * MEGABYTE, "low": 24 * MEGABYTE}
ENCODER_QUEUE_FRAMES = {"full": 6, "low": 3}
ENCODER_QUEUE_LIMIT = 8


def encoder_queue_frames(settings=None, frame_bytes=0):
    """Frames the capture may hand ahead of the encoder before it starts dropping."""
    low = is_low(settings)
    budget = ENCODER_QUEUE_BYTES["low" if low else "full"]
    frames = max(2, min(ENCODER_QUEUE_LIMIT, int(budget // max(1, int(frame_bytes or 1)))))
    return min(frames, ENCODER_QUEUE_FRAMES["low" if low else "full"])


def encode_threads(settings=None):
    """Threads a CPU encode may hold, or None to let the codec decide.

    Measured at 1080p30 with x264 at its cheapest preset: every thread available holds
    about six cores at its peak, two threads hold about three for the same file.  Peak
    cores are what a user feels as "the recorder is eating my PC", so on a machine that
    is already short of them the encode is bounded and the frames it cannot take are
    dropped by the queue instead.  A machine with cores to spare is left alone.
    """
    profile = machine_profile(settings)
    if not profile["low"]:
        return None
    return convert_threads(profile["cores"])
