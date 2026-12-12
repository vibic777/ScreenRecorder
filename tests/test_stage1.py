import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from imageio_ffmpeg import count_frames_and_secs, get_ffmpeg_exe
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QLockFile

from screenrec.app import ScreenRecApp
from screenrec.config.settings import Settings
from screenrec.recorder.encoder import Encoder
from screenrec.recorder.worker import RecordingWorker


MONITOR = {"left": 0, "top": 0, "width": 65, "height": 49}


class SyntheticSource:
    def __init__(self, monitor):
        self.frame = bytes([32, 96, 160, 255]) * monitor["width"] * monitor["height"]

    def __enter__(self):
        return self

    def grab(self):
        return self.frame

    def __exit__(self, *_):
        pass


class StageOneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def pump_until(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.qt.processEvents()
            time.sleep(0.01)
        self.qt.processEvents()
        self.assertTrue(predicate(), "Timed out waiting for recording lifecycle")

    def wait_recording(self, controller, delay):
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            self.qt.processEvents()
            time.sleep(0.01)

    def press_cut(self, controller):
        controller.cut_action.trigger()
        self.assertFalse(controller.cut_action.isEnabled())
        self.pump_until(lambda: controller.cut_action.isEnabled())

    def assert_video(self, path):
        count, seconds = count_frames_and_secs(str(path))
        self.assertGreater(count, 0)
        self.assertGreater(seconds, 0)
        result = subprocess.run([get_ffmpeg_exe(), "-v", "error", "-i", str(path),
                                 "-f", "null", "-"], capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stderr, b"")

    def test_encoder_odd_dimensions_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "video.mp4"
            encoder = Encoder(path, 65, 49, 15)
            for _ in range(15):
                encoder.write(bytes([10, 50, 90, 255]) * 65 * 49)
            encoder.finish()
            self.assert_video(path)
            original = path.read_bytes()
            with self.assertRaises(FileExistsError):
                Encoder(path, 65, 49, 15)
            self.assertEqual(original, path.read_bytes())

    def test_worker_capture_error_releases_encoder(self):
        class FailingSource(SyntheticSource):
            calls = 0

            def grab(self):
                self.calls += 1
                if self.calls > 1:
                    raise RuntimeError("Monitor disconnected")
                return super().grab()

        with tempfile.TemporaryDirectory() as folder, patch("screenrec.recorder.worker.ScreenSource", FailingSource):
            worker = RecordingWorker(MONITOR, folder, 15)
            errors = []
            worker.failed.connect(errors.append)
            worker.start()
            self.pump_until(lambda: not worker.isRunning())
            self.assertIn("Monitor disconnected", errors[0])
            self.assertIsNone(worker.encoder)
            self.assert_video(next(Path(folder).glob("*.mp4")))

    def test_failed_window_start_cleans_audio_parts(self):
        class FailedAudio:
            def __init__(self, *_):
                pass
            def prepare(self):
                pass
            def finish(self, check=True):
                return []

        class FailedWindow:
            def __enter__(self):
                raise RuntimeError("Window closed")
            def __exit__(self, *_):
                pass

        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.recorder.worker.AudioSession", FailedAudio), \
             patch("screenrec.recorder.window.source", return_value=FailedWindow()):
            settings = Settings(audio_mode="microphone")
            worker = RecordingWorker({"kind":"window", "width":64, "height":48}, folder, 15, settings=settings)
            errors=[]
            worker.failed.connect(errors.append)
            worker.run()
            self.assertIn("Window closed", errors[0])
            self.assertEqual(list(Path(folder).glob(".*.parts")), [])

    def test_a_broken_explicit_profile_is_reported_instead_of_replaced(self):
        with tempfile.TemporaryDirectory() as folder:
            broken = Path(folder) / "broken.json"
            broken.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                ScreenRecApp(self.qt, profile_path=broken)

    def test_tray_stop_restart_and_exit(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.app.Settings.load", return_value=Settings(output_dir=folder, notifications=False, close_to_tray=True)), \
             patch("screenrec.app.monitors", return_value=[MONITOR]), \
             patch("screenrec.recorder.worker.ScreenSource", SyntheticSource), \
             patch("screenrec.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=True):
            controller = ScreenRecApp(self.qt)
            try:
                controller.window.show()
                controller.start_action.trigger()
                self.pump_until(lambda: controller.started_at is not None)
                controller.window.close()
                self.assertFalse(controller.window.isVisible())
                self.assertTrue(controller.worker.isRunning())
                controller.show_action.trigger()
                self.assertTrue(controller.window.isVisible())
                controller.stop_action.trigger()
                self.pump_until(lambda: controller.worker is None)
                self.assertTrue(controller.start_action.isEnabled())
                controller.start_action.trigger()
                self.pump_until(lambda: controller.started_at is not None)
                with patch("screenrec.app.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
                    controller.request_exit()
                self.assertFalse(controller.exiting)
                self.assertTrue(controller.worker.isRunning())
                with patch("screenrec.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
                    controller.request_exit()
                self.pump_until(lambda: controller.worker is None)
                self.assertTrue(controller.exiting)
                videos = list(Path(folder).glob("*.mp4"))
                self.assertEqual(len(videos), 2)
                for video in videos:
                    self.assert_video(video)
            finally:
                controller.cleanup()
                controller.timer.stop()
                controller.window.hide()
                controller.window.deleteLater()
                controller.deleteLater()
                self.qt.processEvents()

    def test_a_manual_cut_splits_the_recording(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.app.Settings.load", return_value=Settings(
                 output_dir=folder, fps=15, notifications=False, filename_prefix="Cut",
                 filename_date=False, filename_time=False, filename_uuid=False)), \
             patch("screenrec.app.monitors", return_value=[MONITOR]), \
             patch("screenrec.recorder.worker.ScreenSource", SyntheticSource), \
             patch("screenrec.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=True):
            controller = ScreenRecApp(self.qt)
            try:
                self.assertFalse(controller.cut_action.isEnabled())
                self.assertIn(controller.cut_action, controller.tray_menu.actions())
                controller.start_action.trigger()
                self.pump_until(lambda: controller.started_at is not None)
                self.assertTrue(controller.cut_action.isEnabled())
                self.assertTrue(controller.window.cut.isEnabled())
                self.wait_recording(controller, 0.3)
                self.press_cut(controller)
                controller.window.cut.click()
                self.assertFalse(controller.window.cut.isEnabled())
                self.pump_until(lambda: controller.window.cut.isEnabled())
                self.wait_recording(controller, 0.2)
                controller.stop_action.trigger()
                self.pump_until(lambda: controller.worker is None)
                names = sorted(path.name for path in Path(folder).glob("*.mp4"))
                self.assertEqual(names, ["Cut_001.mp4", "Cut_002.mp4", "Cut_003.mp4"])
                for name in names:
                    self.assert_video(Path(folder) / name)
            finally:
                controller.cleanup()
                controller.timer.stop()
                controller.window.hide()
                controller.window.deleteLater()
                controller.deleteLater()
                self.qt.processEvents()

    def test_the_tab_cut_action_waits_for_the_extension_to_support_splits(self):
        from screenrec.recorder.browser_tab import BrowserWorker, TabSession
        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=False), \
             patch("screenrec.app.Settings.load", return_value=Settings()):
            controller = ScreenRecApp(self.qt)
            worker = BrowserWorker(Settings())
            try:
                controller.worker = worker
                controller.set_busy(True)
                self.assertFalse(controller.cut_action.isEnabled())
                self.assertFalse(controller.window.cut.isEnabled())
                session = TabSession(Path(folder)/"tab-001.webm", Settings(), splitting=True)
                try:
                    # /begin has not happened yet: the capability, and with it the button,
                    # arrives when the connected extension says it can rotate its encoder.
                    controller.refresh_cut_control()
                    self.assertFalse(controller.cut_action.isEnabled())
                    session.caps = {"split"}
                    worker.session = session
                    controller.refresh_cut_control()
                    self.assertTrue(controller.cut_action.isEnabled())
                    self.assertTrue(controller.window.cut.isEnabled())
                    session.sealed = True
                    controller.refresh_cut_control()
                    self.assertFalse(controller.cut_action.isEnabled())
                    worker.session = None
                finally:
                    session.close()
                controller.set_busy(False)
                self.assertFalse(controller.cut_action.isEnabled())
            finally:
                worker.stop()
                controller.worker = None
                controller.set_busy(False)
                controller.cleanup()
                controller.timer.stop()
                controller.window.deleteLater()
                controller.deleteLater()
                self.qt.processEvents()

    def test_exit_paths_dispatch_application_exit(self):
        with patch("screenrec.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=False), patch("screenrec.app.Settings.load", return_value=Settings()):
            controller = ScreenRecApp(self.qt)
            try:
                with patch.object(controller.application, "exit") as exit_mock:
                    controller.close_window()
                    exit_mock.assert_called_once_with(0)
                    controller.exiting = False
                    exit_mock.reset_mock()
                    controller.exit_action.trigger()
                    exit_mock.assert_called_once_with(0)
            finally:
                controller.cleanup()
                controller.timer.stop()
                controller.window.deleteLater()
                controller.deleteLater()
                self.qt.processEvents()

    def test_missing_tray_exits_instead_of_hiding(self):
        with patch("screenrec.app.monitors", return_value=[MONITOR]), \
             patch("screenrec.app.Settings.load", return_value=Settings()), \
             patch("screenrec.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            controller = ScreenRecApp(self.qt)
            controller.close_window()
            self.assertTrue(controller.exiting)
            controller.cleanup()
            controller.timer.stop()
            controller.window.deleteLater()
            controller.deleteLater()
            self.qt.processEvents()

    def test_single_instance_lock_allows_only_one_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "instance.lock")
            first = QLockFile(path)
            second = QLockFile(path)
            self.assertTrue(first.tryLock(100))
            try:
                self.assertFalse(second.tryLock(100))
            finally:
                first.unlock()
                second.unlock()

    def test_the_settings_menu_offers_the_weak_hardware_choice(self):
        import json
        from screenrec.config.perf import MACHINE_MODES, machine_profile
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(Settings, "path", return_value=Path(folder)/"settings.json"), \
             patch("screenrec.app.Settings.load", return_value=Settings(output_dir=folder)), \
             patch("screenrec.app.monitors", return_value=[MONITOR]), \
             patch("screenrec.app.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            controller = ScreenRecApp(self.qt)
            try:
                self.assertEqual([action.data() for action in controller.machine_group.actions()], list(MACHINE_MODES))
                self.assertTrue(controller.machine_actions["auto"].isChecked())
                controller.machine_actions["low"].trigger()
                self.assertEqual(controller.settings.machine_profile, "low")
                self.assertFalse(controller.machine_actions["auto"].isChecked(), "the choices are exclusive")
                self.assertTrue(controller.machine_actions["low"].isChecked())
                self.assertEqual(json.loads(Settings.path().read_text(encoding="utf-8"))["machine_profile"], "low")
                profile = machine_profile(controller.settings)
                specs = f"{profile['cores']}\u00d7{int(profile['memory_gb']) or '?'}GB"
                self.assertIn(controller.translator.tr("summary.machine.low", specs=specs),
                              controller.window.recording_summary.text())
                controller.machine_actions["full"].trigger()
                self.assertEqual(controller.settings.machine_profile, "full")
            finally:
                controller.cleanup()
                controller.timer.stop()
                controller.window.deleteLater()
                controller.deleteLater()
                self.qt.processEvents()

    def test_settings_roundtrip_and_malformed_file(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(Settings, "path", return_value=Path(folder) / "settings.json"):
            settings = Settings(output_dir=folder, fps=60, close_to_tray=False)
            settings.save()
            self.assertEqual(Settings.load(), settings)
            Settings.path().write_text("[]", encoding="utf-8")
            self.assertEqual(Settings.load(), Settings())


if __name__ == "__main__":
    unittest.main()
