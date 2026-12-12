# ScreenRec
[English](README.md) · [Русский](README.ru.md)

**GitHub About / English:** A practical screen recorder that has already proved useful. A light OBS for home: still being refined, and it already works well.
**Описание GitHub / Русский:** Прикладная запись экрана, которая уже пригодилась. Лёгкий OBS для дома: ещё дорабатывается, но уже работает неплохо.

**Лицензия:** [PolyForm Noncommercial 1.0.0](LICENSE). Некоммерческое использование разрешено. Коммерческое использование — только по отдельному соглашению с vibic777.
**License:** [PolyForm Noncommercial 1.0.0](LICENSE). Noncommercial use is allowed. Commercial use requires a separate agreement with vibic777.

ScreenRec is a Windows desktop screen recorder built with Python, Qt and FFmpeg. It ships as two builds: Modern (Python 3.13, PySide6/Qt 6) for Windows 10/11 x64 and Legacy (Python 3.8, PySide2/Qt 5) for Windows 8/8.1 x64.

## Features

- Monitor, region, window and browser-tab capture.
- Modern uses Windows Graphics Capture for monitor/region sources; it keeps MSS as a fallback. Legacy keeps the Windows 8/8.1 compatible capture path.
- MP4, MKV and WebM with configurable FPS, quality and audio.
- Microphone, system audio, both, or silent recording.
- Chunked recording: split long recordings by duration, by file size, or by whichever limit is reached first. Defaults are 30 minutes and 600 MB; 0 and 0 keeps the whole recording in one file. Monitor, region, window and browser-tab sources all split.
- Manual cut during a recording: finish the chunk in progress and start a new file right away, from the tray menu or the main window.
- System tray workflow and built-in recordings catalogue/player.
- Image and text overlays with reusable templates.
- Seven themes (green, blue, orange, pink, purple, gray, black; gray by default), configurable filenames and runtime logging.
- Single-instance protection enabled by default. Enable Allow multiple instances to run more than one copy.
- Local Chrome/Edge tab capture through a manually installed Manifest V3 extension over loopback.
- Hardware profile for weak PCs (4–8 GB RAM, 2–4 cores): automatic detection or a manual choice, from the Settings menu or the configurator.
- Video encoding on the graphics card (NVENC, Quick Sync, AMF) where it is proven to work, with automatic fallback to x264 — and an encoder that falls behind costs it a dropped frame, never the recording.

## Windows support

The Modern build targets 64-bit Windows 10 1809 or newer and Windows 11 (Python 3.13/PySide6). The separate Legacy build targets Windows 8/8.1 x64 (Python 3.8/PySide2). Build them with `scripts/build_modern.bat` and `scripts/build_legacy.bat`; outputs are `dist/modern/ScreenRec.exe` and `dist/legacy/ScreenRec.exe`. Linux support is deferred until a separate compatibility check.

## Development

Each build has its own virtual environment. Modern: Python 3.13 x64 in `.venv` (`scripts/setup_venv_windows.bat`, then `scripts/run_windows.bat`). Legacy: Python 3.8 x64 in `.venv-legacy` (`scripts/setup_venv_legacy.bat`). Both setup scripts locate the interpreter through the `py` launcher (`py -3.13`, `py -3.8`). Install test dependencies with `.venv\Scripts\python.exe -m pip install -r requirements-dev.txt` and run `.venv\Scripts\python.exe -m pytest -q`. The pytest suite runs on Modern only; for Legacy, run an import smoke test with `SCREENREC_QT=PySide2` and test the built EXE on Windows 8/8.1.

## Privacy

ScreenRec records locally and does not upload recordings, logs, tab contents, overlay text, or diagnostics. Logging respects saved enable/level/path settings; a fresh profile enables all levels and writes `screenrec.log` beside the executable (or source package). Do not commit credentials, private keys, local configuration, virtual environments, build artifacts, or test recordings.

## Release status

Version 0.12.0 provides separate Modern (Windows 10 1809+/11) and Legacy (Windows 8/8.1) executables. Verify downloaded release assets against the attached SHA-256 checksums.

User-verified: Modern on Windows 10/11; Legacy on Windows 8.1.

## Builds, profiles and cleanup

The Modern track uses Python 3.13 x64 and PySide6/Qt 6 for Windows 10/11. The Legacy track uses Python 3.8 x64 and PySide2/Qt 5 for Windows 8/8.1.

Prepare the environment with:

    scripts\setup_venv_windows.bat

Build the modern EXE with:

    scripts\build_modern.bat

The output is dist\modern\ScreenRec.exe. The generic profile dispatcher is:

    scripts\build_profile.bat modern

Build the Legacy EXE with `scripts\build_legacy.bat` (or `scripts\build_profile.bat legacy`). The output is dist\legacy\ScreenRec.exe.

The two builds differ in these ways:

| | Modern | Legacy |
|---|---|---|
| Windows | 10 1809+ / 11 x64 | 8 / 8.1 x64 |
| Environment | `.venv`, Python 3.13, PySide6, PyInstaller 6 | `.venv-legacy`, Python 3.8, PySide2 5.15, PyInstaller 5.13 |
| Window capture | Windows Graphics Capture by HWND, PrintWindow fallback | PrintWindow by HWND |
| MP4 | Fragmented MP4 | Regular MP4 (Qt 5/WMF player compatibility) |
| Entry point | scripts\launcher.py | scripts\launcher_legacy.py (sets `SCREENREC_QT=PySide2`) |

The Qt binding is selected by the `screenrec.qt` shim; application code imports Qt only through it. `scripts\build_windows.bat` is the older single-profile command that builds the Modern profile into dist\ScreenRec.exe. `scripts\release_windows.bat` builds and self-tests both profiles from one clean commit, then writes review packages, manifest and SHA-256 sums to `releases/<version>`.

Builds must run inside the profile's virtual environment. scripts\build.py keeps output inside the project, uses --onefile --windowed --noupx, bundles application resources, FFmpeg and the Windows audio/capture modules, and writes the PyInstaller work files under build.

Clean only generated artifacts with:

    powershell -ExecutionPolicy Bypass -File .\scripts\clean_artifacts.ps1 -WhatIf
    powershell -ExecutionPolicy Bypass -File .\scripts\clean_artifacts.ps1

The cleanup scripts remove only the PyInstaller work files under build/ScreenRec, the generated build/ScreenRec.spec and build/screenrec.ico, dist-build, pytest/Python caches and egg-info. They preserve build/release-* directories, all of dist and releases, .test-output recordings and reports, virtual environments, logs and user settings.

## Qt DLL diagnostics

If the EXE reports that Qt or PySide6 cannot load, first run the source version inside .venv:

    .\.venv\Scripts\python.exe -c "from PySide6.QtWidgets import QApplication; print('Qt OK')"

For Legacy, run the same check in `.venv-legacy`: `.\.venv-legacy\Scripts\python.exe -c "from PySide2.QtWidgets import QApplication; print('Qt OK')"`.

Then rebuild with scripts\build_modern.bat (or scripts\build_legacy.bat) and inspect build\ScreenRec\warn-ScreenRec.txt. The build script places the Qt-shipped Microsoft runtime DLLs in the one-file bundle and restricts the build PATH to the Windows system directories and the active venv, preventing incompatible Qt/ICU DLLs from another installation from being selected.

On a clean Windows machine, install the Microsoft Visual C++ x64 runtime if the bundled Qt process still cannot start. Run the EXE from a writable folder and check Windows Event Viewer only after confirming that the file is not blocked by antivirus. Do not copy random DLLs beside the EXE and do not install Python or a separate FFmpeg just to run the packaged application.

## Recording chunks (0.10.0)

The configurator has two independent chunk limits: minutes and file size with a B/KB/MB/GB selector. A new file starts as soon as either limit is reached, so the pair works as a maximum recording length and a maximum file size at the same time. Defaults are 30 minutes and 600 MB; setting both fields to 0 disables splitting and keeps one file.

Chunks are named `ScreenRec_…_001.mp4`, `…_002.mp4` and so on. A recording that never reaches a limit keeps the plain configured name. Capture continues while the finished chunk is closed in the background, so rotation does not drop frames. Audio stays one continuous recording and is cut per chunk, which keeps every piece in sync with its own video.

Limits are ceilings, not exact targets: the cut happens at the next frame boundary and the container flushes whole fragments, so a chunk can be somewhat larger than the size limit. A browser tab splits too — see the tab section below — but only with an extension that agreed to rotate its encoder; an older extension keeps the tab in one file and the log says so.

## Manual chunk cut (0.10.2)

While recording, "Cut chunk now" — in the tray menu and as the button next to Stop — finishes the chunk in progress and starts a new file right away, without waiting for the time or size limit. Recording runs until the moment of the press.

Both controls stay disabled until the worker confirms the rotation, so a double press cannot leave a chunk of a couple of frames, and the tray names the new chunk because recording usually runs with the window hidden. Manual cuts share one numbering with the automatic limits; when both limits are 0, the manual cut is what starts the numbering. It works for monitor, region and window recordings, and for a browser tab once the connected extension supports encoder rotation — with an older extension the control stays disabled there. With audio enabled the chunk reaches the recordings folder when the recording stops, like every other chunk.

Measured cost: one encoder open (~7 ms) on the capture thread, so the frame interval across a cut is ~39 ms against a 33 ms budget at 30 fps — inside the jitter the loop already shows without a cut (up to ~48 ms). Closing the finished chunk (~23 ms) runs in a background thread. The per-frame check for a pending cut costs 71 ns. The one real latency win in this release is elsewhere: `imageio_ffmpeg` validates the bundled binary with `ffmpeg -version` on first use (82 ms), which used to be paid by the first frame of a recording; the application now warms that path at startup.

## Tab recording without disconnects and the hardware profile (0.11.0)

A tab recording used to die at every chunk boundary: the loopback bridge treated one failed request as a dead session, and the app-side "connection to the extension was lost" watchdog fired before the extension could retry. Tab recording now runs until you stop it, in chunks of the configured length, with the same numbering as a desktop recording.

What makes the boundary harmless is that only the browser encoder turns over. The media stream, the port and the session token never change; the extension stops `MediaRecorder`, drains its upload queue, asks the app to split, resets the chunk sequence and opens a new encoder. The app closes the raw chunk, names it `tab-001.webm` on the first cut, opens `tab-002.webm` and replies with the new chunk number. Commands reach the extension both through the polling reply and through every upload response, because a background MV3 timer is throttled and cannot be the only channel. If the browser retires the tab track mid-recording, the extension asks for a fresh capture and continues in the next chunk instead of ending the session.

Resilience rules behind that: transient failures retry with exponential backoff inside a 45-second window (refusals are not retried), timeouts are separated by request type — 8 s for a poll, 20 s for a control call, 90 s for an upload — the disconnect watchdog waits 120 s so it always outlives the retry window, and a replayed part lands at the same file offset instead of corrupting the tail. A deep upload queue is reported as a warning; only a queue large enough to matter to the browser's memory stops the recording. A tab that ends with a tail it could not deliver still publishes the chunks that arrived whole.

Splitting a tab needs an extension that agrees to it: ScreenRec advertises the `split` and `resume` capabilities, the extension answers with its own list in the handshake, and an older extension simply keeps the tab in one file with the cut control disabled. The bundled extension is version 0.4.0 — re-export it from the configurator, or load the extension folder from the release archive, and reload it in `chrome://extensions` to get tab chunking.

For weak machines, `config/perf.py` picks a profile from the hardware: 4 usable cores or fewer, or 8 GB of memory or less, means the weak profile, which lowers the tab bitrate (12 → 5 Mbit/s at balanced quality), halves the upload part size, warns later about a deep queue, and reserves a core for the capture while converting in the background. The choice lives in **Settings → Machine profile** — detect automatically, weak PC, full power — as well as in the recording configurator, which shows what was detected, and in the status line of the main window.

MediaRecorder already emits VP8/VP9, so a WebM or MKV recording without an overlay is closed with a stream copy instead of a re-encode; MP4 and any overlay still convert, and the Legacy build always re-encodes. Measured on 30 s of 1080p30 VP9: stream copy 0.10 s, `libx264 -preset ultrafast` 2.06 s on all threads, 3.11 s on two, 6.18 s on one; at 720p the same copy takes 0.05 s. Switching codecs is not the lever — realtime libvpx measured VP8 at 2.4–2.8× and VP9 at 3.6–3.7×, so VP9 stays first on a weak machine too. The last chunk converts with every thread because by then the capture is over, and the final wait scales with the footage still to encode instead of a fixed deadline.

`--self-test --tab-bridge` drives the whole protocol against the real bridge — handshake, two chunks, a split, another chunk, the end — and checks the numbered output files, that each chunk decodes, and that the copy path was used. The release script runs it for both profiles.

## Recording that barely loads the machine (0.12.0)

OBS stays light for two reasons that have nothing to do with codecs: a separate thread feeds the encoder, and when that encoder is late the frame is dropped instead of the screen being blocked. ScreenRec now works the same way. Previously the capture thread wrote frames straight into FFmpeg and waited up to 15 s for the pipe; when the machine was busy, that wait ended the recording. Now `offer()` puts the frame into a short queue and returns immediately, a writer thread drains it into FFmpeg, and a frame that cannot be queued is counted as dropped. The screen keeps moving, the file stays open, and one warning tells you how many frames were skipped. The queue is bounded in bytes as well as frames — six 1080p frames are about 50 MB, three on the weak profile, two at 4K — so a lagging encoder cannot quietly reserve a tenth of your RAM. The synchronous `write()` path is still there for callers that need the guarantee, including the first frame of every recording.

The other half is where the work happens. Measured on 20 s of 1080p30, holding the metric "cores held" (CPU-seconds per second of encoded video), `libx264 -preset ultrafast` uses 0.33 cores on average but peaks at 6.2, while `h264_nvenc -preset p1 -rc vbr -cq 24` uses 0.07 and peaks near 1.2 — a quarter of the CPU time for the same recording. So ScreenRec probes for a hardware H.264 encoder (NVENC, Quick Sync, AMF, in that order) by asking it to encode three real frames with the exact arguments a recording uses, and records on whatever card answers; the probe runs on a background thread at startup, so no recording start ever waits for a driver. WebM is the honest exception: the container accepts only VP8/VP9/AV1, so WebM always encodes on the CPU — with VP9 tuned for realtime work (`-deadline realtime -cpu-used 6 -row-mt 1 -tile-columns 1`), which measured 0.69 cores and a lower peak than the untuned path.

Choose **Settings → Video encoding** — automatic (card if it works), processor, or graphics card — the same control is in the recording configurator, which says what is actually being used, and the main window status line names the encoder too. A card that fails at the first frame costs the card, not the recording: the chunk file is reopened on x264 and the warning says so. If the encoder cannot keep up even so, frames are skipped, the recording continues, and the loss is reported once.

The self-test now carries the proof: its JSON report names the encoder that ran and counts the frames the queue dropped, and it checks that the produced stream matches what the container promises — H.264 for MP4 and MKV, VP9 for WebM. Those checks are the only place the hardware path is verified inside a packaged EXE.

## Reliability review 0.9.12

If an audio device fails while a recording is being finalized, the completed video is saved without audio and the intermediate folder containing recoverable audio is retained. Modern uses MSS directly for selected regions; whole-monitor capture retains Windows Graphics Capture with MSS fallback. Local builds are for user verification; Windows 8/8.1 and Linux still need target-OS testing.

## Chunked recording review 0.10.0

The release self-test now includes a `--chunks` pass that records synthetic noise until the size limit is exceeded and checks that every published chunk decodes and keeps its own audio. Running that pass against the Legacy profile exposed two FFmpeg 4.2 incompatibilities in the audio muxer (`adelay` option `all` and `amix` option `normalize`); the muxer now delays every channel explicitly and relies on the default normalized mix, so microphone and system audio mix correctly in both builds.

## Stability and performance review 0.10.1

Browser tab recording could not start at all in 0.9.12 and 0.10.0: the application connects a `warning` signal that the tab worker never declared, so wiring it up raised `AttributeError` before the worker started. Both workers now expose the same signals, and a test checks that contract. A failed audio source no longer discards a finished tab recording either — the video is saved without audio and the warning names the saved file and the intermediate folder. An explicitly requested `--profile` that cannot be loaded stops startup with an error instead of silently running with defaults and overwriting `settings.json`; a corrupt `default.json` next to the EXE is ignored rather than substituted. Chunk finalization now waits under a single deadline for the whole batch, and chunks that are already finished are published even when a later one fails. Measurements confirmed that the prepared overlay (6 ms per chunk versus ~50 ms to re-render it), the per-frame size check (~7 µs) and rotation itself need no further optimization.
