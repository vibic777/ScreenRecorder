"""Chunked recording: a new file starts when the duration or the size ceiling is reached."""
from pathlib import Path

SIZE_UNITS = ("b", "kb", "mb", "gb")
UNIT_BYTES = {"b": 1, "kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3}
DEFAULT_UNIT = "mb"
MAX_MINUTES = 24 * 60
MAX_SIZE = 100000


def normalize(settings):
    """Clamp chunk limits coming from a settings file, profile or dialog."""
    settings.segment_minutes = min(max(0, int(settings.segment_minutes)), MAX_MINUTES)
    settings.segment_size = min(max(0, int(settings.segment_size)), MAX_SIZE)
    if settings.segment_unit not in SIZE_UNITS:
        settings.segment_unit = DEFAULT_UNIT


def limits(settings):
    """Chunk ceilings as (seconds, bytes); zero turns a ceiling off."""
    size = max(0, settings.segment_size) * UNIT_BYTES.get(settings.segment_unit, UNIT_BYTES[DEFAULT_UNIT])
    return max(0, settings.segment_minutes) * 60, size


def boundary(frames, written, seconds, size, fps):
    """True when the chunk reached either ceiling, whichever happens first."""
    return bool((seconds and frames >= seconds * fps) or (size and written >= size))


def chunk_path(base, index, splitting):
    """File name of a chunk; an unchunked recording keeps the reserved name."""
    base = Path(base)
    return base if not splitting else base.with_name(f"{base.stem}_{index:03d}{base.suffix}")


def free_chunk_number(base, index):
    """First numbered chunk name at or after ``index`` that nothing else has taken."""
    while chunk_path(base, index, True).exists():
        index += 1
    return index, chunk_path(base, index, True)


def free_chunk_path(base, index, splitting):
    """Next chunk name that no other recording or crashed session has taken."""
    return free_chunk_number(base, index)[1] if splitting else chunk_path(base, index, splitting)
