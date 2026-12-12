"""Explicit standalone-build diagnostic; never runs on normal launch."""
import argparse
import json
import os
import subprocess
import time
import traceback
from pathlib import Path
from unittest.mock import patch


class TestSource:
    # Changing pixels keep the encoder producing real data, so a size limit can be reached.
    noise = False
    def __init__(self, monitor):
        self.frame = bytes([40, 100, 180, 255]) * monitor["width"] * monitor["height"]
    def __enter__(self):
        return self
    def grab(self):
        if self.noise:
            return os.urandom(len(self.frame))
        return self.frame
    def __exit__(self, *_):
        pass


def tab_bridge(app, directory, settings, report, file_format):
    """Drive the loopback tab bridge with no browser attached to it.

    Tab capture is the one feature a broken packaged build cannot be checked for from
    the application side, so the bridge, the chunk rotation, the per-chunk conversion
    and the numbered publication are all exercised against real WebM bytes here.
    """
    import urllib.request
    from imageio_ffmpeg import count_frames_and_secs, get_ffmpeg_exe
    from .recorder.browser_tab import BrowserWorker
    from .recorder.encoder import Encoder

    def request(session, route, body=None, total=None):
        headers = {"X-ScreenRec-Token": session.token, "Origin": "chrome-extension://selftest"}
        if route.startswith("/chunk"):
            part = int(route.split("part=")[-1]) if "part=" in route else 0
            headers["X-Chunk-Size"] = str(total if total is not None else part + len(body or b""))
        call = urllib.request.Request(f"http://127.0.0.1:{session.server.server_port}{route}", data=body,
                                      headers=headers)
        return urllib.request.urlopen(call, timeout=10).read()

    clip = directory / "tab-source.webm"
    encoder = Encoder(clip, 160, 120, 15, "webm", "balanced")
    for _ in range(45):
        encoder.write(bytes([20, 80, 140, 255]) * 160 * 120)
    encoder.finish()
    payload = clip.read_bytes()
    results = []
    # A copy of the browser stream and a re-encode with an overlay are two different
    # code paths, and a weak machine takes the second one far more often.
    for target, overlay in [(file_format, settings.overlay_enabled), ("webm", False)]:
        folder = directory / (f"tab-{target}" + ("" if overlay else "-copy"))
        folder.mkdir(parents=True, exist_ok=True)
        settings.file_format = target
        settings.overlay_enabled = overlay
        settings.filename_prefix = "TabTest"
        settings.output_dir = str(folder)
        settings.segment_minutes = 30
        settings.segment_size = 0
        worker = BrowserWorker(settings)
        errors, parts, rotated = [], [], []
        worker.failed.connect(errors.append)
        worker.segment_saved.connect(parts.append)
        worker.chunk_rotated.connect(rotated.append)
        worker.start()
        try:
            deadline = time.monotonic() + 60
            while worker.session is None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            if worker.session is None:
                raise RuntimeError("The loopback bridge never opened")
            session = worker.session
            request(session, "/begin", json.dumps({"title": "Self-test tab", "caps": ["split", "resume"],
                                                  "version": "selftest"}).encode())
            if not worker.supports_cut:
                raise RuntimeError("The bridge did not accept the chunk protocol")
            request(session, "/chunk?seq=0", payload)
            request(session, "/chunk?seq=1", payload)
            if not json.loads(request(session, "/split", b"{}"))["split"]:
                raise RuntimeError("The bridge refused to rotate the chunk")
            deadline = time.monotonic() + 10
            while not rotated and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            if rotated != [2]:
                raise RuntimeError(f"The rotation signal never arrived: {rotated}")
            request(session, "/chunk?seq=0", payload)
            request(session, "/end", b"{}")
            while worker.isRunning() and time.monotonic() < deadline + 30:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            if errors:
                raise RuntimeError("\n".join(errors))
            names = [Path(path).name for path in parts]
            if names != [f"TabTest_001.{target}", f"TabTest_002.{target}"]:
                raise RuntimeError(f"Unexpected tab files: {names}")
            if list(folder.glob(".*.parts")):
                raise RuntimeError("The tab bridge left a temporary parts folder")
            for path in parts:
                if count_frames_and_secs(path)[0] < 1:
                    raise RuntimeError(f"Tab chunk without frames: {path}")
            probe = subprocess.run([get_ffmpeg_exe(), "-i", parts[0]], capture_output=True, timeout=30,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            info = probe.stderr.decode(errors="replace")
            if target == "webm" and not overlay and "libvpx" not in info:
                raise RuntimeError("The copy path did not keep the browser stream: " + info)
            results.append({"file": parts[0], "format": target, "overlay": overlay, "chunks": len(parts)})
        finally:
            worker.stop()
            worker.wait(10000)
    written = json.dumps({"ok": True, "tab": True, "file": results[0]["file"], "frames": 1,
                          "seconds": count_frames_and_secs(results[0]["file"])[1],
                          "chunks": results[0]["chunks"], "audio": "none",
                          "overlays": results[0]["overlay"], "logging": False, "player": False,
                          "ffmpeg": get_ffmpeg_exe(), "runs": results}, ensure_ascii=False, indent=2)
    report.write_text(written, encoding="utf-8")
    return 0


def run(arguments):
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--audio", choices=["none", "microphone", "system", "both"], default="none")
    parser.add_argument("--format", choices=["mp4", "mkv", "webm"], default="mp4")
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--window-fixture", action="store_true")
    parser.add_argument("--region-fixture", action="store_true")
    parser.add_argument("--chunks", action="store_true")
    parser.add_argument("--cut", action="store_true")
    parser.add_argument("--tab-bridge", action="store_true")
    args = parser.parse_args(arguments)
    directory = Path(args.output).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    report = directory / f"selftest-{args.format}-{args.audio}.json"
    os.environ["QT_QPA_PLATFORM"] = "windows" if args.window_fixture else "offscreen"
    worker = None
    try:
        from screenrec.qt.QtWidgets import QApplication, QWidget
        from imageio_ffmpeg import get_ffmpeg_exe, count_frames_and_secs
        from .app import ScreenRecApp
        from .config.settings import Settings
        from .recorder.worker import RecordingWorker
        from .recorder.screen import monitors, ScreenSource
        app = QApplication([])
        extension = Path(__file__).parent / "browser_extension"
        for name in ("manifest.json", "background.js", "offscreen.js", "popup.html"):
            assert (extension / name).is_file(), f"Missing extension resource: {name}"
        settings = Settings(output_dir=str(directory), fps=15, file_format=args.format,
                            audio_mode=args.audio, notifications=False)
        from screenrec.qt.QtGui import QImage, QColor
        from .config.templates import default_template
        logo = QImage(40,30,QImage.Format.Format_ARGB32)
        logo.fill(QColor("red"))
        logo_path = directory / "overlay-logo.png"
        assert logo.save(str(logo_path))
        settings.overlay = default_template()
        settings.overlay["image"].update(enabled=True,path=str(logo_path),x=.25,y=.25,w=.5,h=.5)
        settings.overlay["text"].update(enabled=True,text="ScreenRec overlay",size=.06)
        settings.overlay_enabled = True
        settings.filename_prefix = "Custom"
        settings.filename_date = False
        settings.filename_time = False
        settings.filename_uuid = False
        if args.tab_bridge:
            return tab_bridge(app, directory, settings, report, args.format)
        if args.chunks:
            settings.segment_minutes = 0
            settings.segment_size = 1
            settings.segment_unit = "mb"
            TestSource.noise = True
        if args.cut:
            # Both ceilings off: only the manual cut can start the numbering.
            settings.segment_minutes = 0
            settings.segment_size = 0
        monitor = {"left": 0, "top": 0, "width": 320, "height": 180} if args.synthetic else monitors()[0]
        if args.region_fixture:
            width, height = min(320, monitor["width"]), min(180, monitor["height"])
            monitor = {"kind": "region",
                       "left": monitor["left"] + (monitor["width"] - width) // 2,
                       "top": monitor["top"] + (monitor["height"] - height) // 2,
                       "width": width, "height": height}
            settings.source_mode = "region"
            settings.region = dict(monitor)
        if args.window_fixture:
            fixture = QWidget()
            fixture.setWindowTitle("ScreenRec native capture diagnostic")
            fixture.setStyleSheet("background: #20b060")
            fixture.resize(480, 320)
            fixture.show()
            app.processEvents()
            monitor = {"kind": "window", "hwnd": int(fixture.winId()), "pid": os.getpid(),
                       "title": fixture.windowTitle(), "left": 0, "top": 0, "width": 480, "height": 320}
        with patch("screenrec.app.Settings.load", return_value=settings), patch("screenrec.app.monitors", return_value=[monitor]):
            controller = ScreenRecApp(app)
            assert not controller.icon.isNull(), "Missing application icon"
            from .ui.themes.theme_manager import THEMES
            from screenrec.qt.QtGui import QIcon
            for name, theme in THEMES.items():
                with patch.object(Settings, "path", return_value=directory / "theme-settings.json"):
                    controller.theme_actions[name].trigger()
                assert json.loads((directory / "theme-settings.json").read_text(encoding="utf-8"))["theme"] == name
                assert controller.theme_actions[name].isChecked()
                assert controller.window.windowIcon().pixmap(32, 32).toImage() == QIcon(str(theme["window_icon_path"])).pixmap(32, 32).toImage()
                assert controller.tray.icon().pixmap(32, 32).toImage() == QIcon(str(theme["tray_icon_path"])).pixmap(32, 32).toImage()
                assert app.styleSheet() == theme["qss_path"].read_text(encoding="utf-8")
                controller.window.resize(820, 660)
                controller.window.grab().save(str(directory / f"theme-{name}.png"))
            controller.set_theme("blue", save=False)
            from .ui.overlay_editor import OverlayEditor
            editor = OverlayEditor(settings,controller.window)
            editor.grab().save(str(directory / "overlay-editor.png"))
            editor.deleteLater()
            from .ui.filename_dialog import FilenameDialog
            naming = FilenameDialog(settings,controller.window)
            assert naming.preview.text() == "Custom." + args.format
            naming.grab().save(str(directory / "filename-editor.png"))
            naming.deleteLater()
            from .ui.settings_dialog import SettingsDialog
            dialog = SettingsDialog(settings, controller.window)
            assert dialog.result_settings() == settings
            dialog.deleteLater()
            from .ui.logging_dialog import LoggingDialog
            logging_dialog = LoggingDialog(settings,controller.window)
            assert logging_dialog.enabled.isChecked()
            logging_dialog.grab().save(str(directory / "logging-editor.png"))
            logging_dialog.deleteLater()
            controller.timer.stop()
            controller.cleanup()
        from .logger.logger import configure as configure_log, get_logger, get_default_log_path, LEVELS
        import sys
        if getattr(sys,"frozen",False):
            assert get_default_log_path().parent == Path(sys.executable).resolve().parent
        log_path = directory / "diagnostic.log"
        actual, warning = configure_log(True,str(log_path),list(LEVELS))
        assert actual == log_path and warning is None
        diagnostic_log = get_logger("selftest")
        for name,number in LEVELS.items():
            diagnostic_log.logger.log(number,"SELFTEST_LEVEL_%s",name)
        errors, saved, started = [], [], []
        parts = []
        worker = RecordingWorker(monitor, directory, 15, settings=settings)
        worker.failed.connect(errors.append)
        worker.recording_saved.connect(saved.append)
        worker.segment_saved.connect(parts.append)
        worker.recording_started.connect(lambda _: started.append(time.monotonic()))
        # FFmpeg flushes a fragmented MP4 one GOP at a time, so a size limit
        # needs a few seconds of real data before the first cut appears.
        record_seconds = 8 if args.chunks else (3 if args.cut else 2)
        pressed = False
        with patch("screenrec.recorder.worker.ScreenSource", TestSource if args.synthetic else ScreenSource):
            worker.start()
            deadline = time.monotonic() + 60
            while worker.isRunning() and time.monotonic() < deadline:
                app.processEvents()
                if started:
                    elapsed = time.monotonic() - started[0]
                    if args.cut and not pressed and elapsed >= 1:
                        pressed = True
                        worker.cut_chunk()
                    if elapsed >= record_seconds:
                        worker.stop()
                time.sleep(0.01)
            if worker.isRunning():
                raise RuntimeError("Self-test timed out")
            app.processEvents()
        if args.cut:
            assert pressed, "The manual cut never reached the worker"
        if errors:
            raise RuntimeError("\n".join(errors))
        if not saved:
            raise RuntimeError("No recording returned")
        video = saved[0]
        if args.chunks or args.cut:
            assert len(parts) >= 2, f"{'Size limit' if args.chunks else 'Manual cut'} produced {len(parts)} file(s)"
            assert saved == [parts[0]], (saved, parts)
            assert [Path(path).name for path in parts] == [f"Custom_{index:03d}.{args.format}"
                                                           for index in range(1, len(parts) + 1)], parts
            for path in parts:
                assert count_frames_and_secs(path)[0] >= 1, path
            if args.chunks:
                for path in parts[:-1]:
                    size = Path(path).stat().st_size
                    assert 1024 * 1024 <= size < 8 * 1024 * 1024, f"Chunk size far from the limit: {path} {size}"
            assert not list(directory.glob(".*.parts")), "Chunked recording left a temporary parts folder"
            if args.audio != "none":
                for path in parts:
                    probe = subprocess.run([get_ffmpeg_exe(), "-i", path], capture_output=True, timeout=30,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    assert "Audio:" in probe.stderr.decode(errors="replace"), f"Chunk without audio: {path}"
        assert Path(video).stem == "Custom" or Path(video).stem.startswith("Custom_"), video
        count, duration = count_frames_and_secs(video)
        from imageio_ffmpeg import read_frames
        import numpy as np
        reader=read_frames(video,pix_fmt="rgb24")
        try:
            metadata=next(reader)
            w,h=metadata["size"]
            pixel=np.frombuffer(next(reader),np.uint8).reshape(h,w,3)[h//2,w//2]
            assert int(pixel[0])>220 and int(pixel[1])<35, f"Overlay absent: {pixel}"
        finally:
            reader.close()
        decoded = subprocess.run([get_ffmpeg_exe(), "-v", "error", "-i", video, "-f", "null", "-"],
                                 capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert decoded.returncode == 0, decoded.stderr.decode(errors="replace")
        probe = subprocess.run([get_ffmpeg_exe(), "-i", video], capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        info = probe.stderr.decode(errors="replace")
        assert ("Audio:" in info) == (args.audio != "none"), info
        # A chosen card has to produce the same kind of stream x264 does, and the log has
        # to show that the encoder the application picked is the one that actually ran:
        # in a packaged build this is the only place the hardware path is proven.
        from .config import encoders
        backend = worker.backend or encoders.select(settings.file_format, settings.video_encoder)
        # WebM is the container that will not hold the card's H.264, so the name in the
        # log and the stream in the file are only the same thing for the other formats.
        encoder = "libvpx-vp9" if settings.file_format == "webm" else backend
        codec = "vp9" if settings.file_format == "webm" else "h264"
        assert codec in info.lower(), f"Encoded with {encoder}, but the stream is not {codec}: {info}"
        assert worker.dropped < max(1, count), f"The encoder lost {worker.dropped} of {count} frames"
        from .ui.recordings_view import RecordingsView
        from screenrec.qt import BACKEND
        from screenrec.qt.QtMultimedia import QMediaPlayer
        viewer = RecordingsView(directory)
        try:
            viewer.resize(1000,650)
            viewer.show()
            viewer.refresh(select=video)
            deadline = time.monotonic()+15
            while viewer.player.duration() <= 0 and time.monotonic()<deadline:
                app.processEvents()
                time.sleep(.01)
            assert viewer.player.error() == QMediaPlayer.Error.NoError
            assert viewer.player.duration() > 0
            if BACKEND == "PySide6":
                deadline = time.monotonic()+15
                while viewer.frame_image is None and time.monotonic()<deadline:
                    app.processEvents()
                    time.sleep(.01)
                assert viewer.frame_image is not None, viewer.player.errorString()
                viewer.frame_image.save(str(directory / "player-frame.png"))
            viewer.grab().save(str(directory / "player.png"))
            viewer.set_muted(True)
            viewer.toggle_play()
            deadline = time.monotonic()+5
            while viewer.player.position()<200 and time.monotonic()<deadline:
                app.processEvents()
                time.sleep(.01)
            assert viewer.player.position() >= 200
            viewer.toggle_play()
            viewer.player.setPosition(500)
            viewer.toggle_fullscreen()
            app.processEvents()
            viewer.leave_fullscreen()
            viewer.stop_playback()
            assert viewer.player.position() == 0
        finally:
            viewer.shutdown()
            viewer.close()
            app.processEvents()
        configure_log(False)
        log_text = log_path.read_text(encoding="utf-8")
        for name in LEVELS:
            assert "SELFTEST_LEVEL_" + name in log_text
        assert "Encoder setup" in log_text and "Capture worker starting" in log_text
        # The chosen encoder is what the packaged build is being asked to prove: a card
        # that was selected has to appear in the log of the process that recorded.
        assert f"backend={backend}" in log_text, f"The log never shows the chosen encoder: {backend}"
        assert "Recording chunk 1 started with" in log_text, "The chunk log lost the encoder name"
        before = log_path.read_bytes()
        diagnostic_log.fatal_error("DISABLED_SENTINEL")
        assert log_path.read_bytes() == before
        report.write_text(json.dumps({"ok": True, "file": video, "frames": count, "seconds": duration,
                                     "chunks": len(parts),
                                     "encoder": encoder, "dropped": worker.dropped,
                                     "audio": args.audio, "overlays": True, "logging": True, "player": True, "ffmpeg": get_ffmpeg_exe(), "streams": info}, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    except Exception:
        report.write_text(json.dumps({"ok": False, "error": traceback.format_exc()}, ensure_ascii=False, indent=2), encoding="utf-8")
        return 1
    finally:
        from .logger.logger import shutdown as shutdown_log
        shutdown_log()
        if worker and worker.isRunning():
            worker.stop()
            encoder = worker.encoder
            if encoder:
                encoder.abort()
            worker.wait()
