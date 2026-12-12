from screenrec.localization import tr
import subprocess
from imageio_ffmpeg import get_ffmpeg_exe
from screenrec.config.recording import container_options
from screenrec.logger.logger import get_logger
log = get_logger(__name__)


def mux_audio(video, tracks, output, settings, duration, audio_start=0.0):
    """Copy encoded video; align, mix and encode only audio, preserving video duration.

    ``audio_start`` is how far into the continuously recorded tracks the chunk
    begins, so every chunk of a split recording gets its own slice.
    """
    log.debug("Muxing audio: tracks=%s duration=%.3f audio_start=%.3f",len(tracks),duration,audio_start)
    command = [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-n", "-i", str(video)]
    filters = []
    for index, (path, offset) in enumerate(tracks, 1):
        skip = max(0.0, audio_start - offset)
        delay = round((offset + skip - audio_start) * 1000)
        command += (["-ss", f"{skip:.6f}"] if skip else []) + ["-i", str(path)]
        # FFmpeg 4.2 bundled in the Legacy profile knows neither adelay's "all"
        # nor amix's "normalize", so every channel is delayed explicitly and the
        # default normalized mix is relied upon.
        filters.append(f"[{index}:a]adelay={delay}|{delay},apad[a{index}]")
    inputs = "".join(f"[a{i}]" for i in range(1, len(tracks) + 1))
    filters.append(f"{inputs}amix=inputs={len(tracks)}[audio]")
    codec = "libopus" if settings.file_format == "webm" else "aac"
    command += ["-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[audio]",
                "-c:v", "copy", "-c:a", codec, "-b:a", f"{settings.audio_bitrate}k",
                "-t", f"{duration:.6f}"] + container_options(settings.file_format) + [str(output)]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, timeout=max(120, duration),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace") or tr("error.mux_failed"))
