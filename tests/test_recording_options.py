import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from imageio_ffmpeg import get_ffmpeg_exe
from PySide6.QtWidgets import QApplication
from screenrec.config.settings import Settings
from screenrec.config.recording import CRF, video_options
from screenrec.recorder.encoder import Encoder
from screenrec.recorder.muxer import mux_audio
from screenrec.ui.settings_dialog import SettingsDialog
from screenrec.recorder.worker import RecordingWorker


class RecordingOptionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_formats_audio_mix_and_silence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rate = 48000
            samples = (np.sin(2 * np.pi * 440 * np.arange(rate) / rate) * 8000).astype("<i2")
            wav = root / "tone.wav"
            with wave.open(str(wav), "wb") as stream:
                stream.setnchannels(1)
                stream.setsampwidth(2)
                stream.setframerate(rate)
                stream.writeframes(samples.tobytes())
            for fmt in ("mp4", "mkv", "webm"):
                for quality in CRF[fmt]:
                    with self.subTest(format=fmt, quality=quality):
                        video = root / f"{quality}.{fmt}"
                        encoder = Encoder(video, 65, 49, 15, fmt, quality)
                        for _ in range(15):
                            encoder.write(bytes([10, 60, 100, 255]) * 65 * 49)
                        encoder.finish()
                        info = subprocess.run([get_ffmpeg_exe(), "-i", str(video)], capture_output=True).stderr
                        self.assertNotIn(b"Audio:", info)
                        output = root / f"{quality}-audio.{fmt}"
                        mux_audio(video, [(wav, 0), (wav, 0.05)], output,
                                  Settings(file_format=fmt, quality=quality, audio_mode="both"), 1)
                        pcm = subprocess.run([get_ffmpeg_exe(), "-v", "error", "-i", str(output),
                                              "-map", "0:a:0", "-f", "s16le", "-ac", "1", "-ar", "48000", "-"],
                                             capture_output=True, timeout=10)
                        self.assertEqual(pcm.returncode, 0, pcm.stderr)
                        values = np.frombuffer(pcm.stdout, dtype="<i2")
                        self.assertGreater(np.abs(values.astype(float)).mean(), 100)
                        self.assertAlmostEqual(len(values) / rate, 1, delta=0.08)

    def test_dialog_explicit_no_audio_and_cancel(self):
        settings = Settings()
        dialog = SettingsDialog(settings)
        self.assertEqual(dialog.audio_mode.currentData(), "none")
        self.assertFalse(dialog.microphone.isEnabled())
        self.assertFalse(dialog.system_device.isEnabled())
        dialog.audio_mode.setCurrentIndex(dialog.audio_mode.findData("both"))
        self.assertTrue(dialog.microphone.isEnabled())
        self.assertTrue(dialog.system_device.isEnabled())
        dialog.reject()
        self.assertEqual(settings.audio_mode, "none")
        self.assertEqual(dialog.result_settings().audio_mode, "both")

    def test_single_instance_setting_is_in_configurator(self):
        settings = Settings()
        dialog = SettingsDialog(settings)
        self.assertFalse(settings.allow_multiple_instances)
        self.assertFalse(dialog.allow_multiple_instances.isChecked())
        dialog.allow_multiple_instances.setChecked(True)
        self.assertTrue(dialog.result_settings().allow_multiple_instances)
        dialog.deleteLater()

    def test_the_hardware_profile_is_selectable_in_the_configurator(self):
        dialog = SettingsDialog(Settings())
        self.assertEqual(dialog.machine.currentData(), "auto")
        dialog.machine.setCurrentIndex(dialog.machine.findData("low"))
        self.assertEqual(dialog.result_settings().machine_profile, "low")
        self.assertRegex(dialog.machine_note.text(), r"\d+\u00d7", "the dialog says what the probe found")
        dialog.deleteLater()

    def test_a_browser_stream_needs_no_reencode_for_matroska_targets(self):
        from screenrec.config.recording import tab_stream_copy
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(tab_stream_copy("webm", False))
            self.assertTrue(tab_stream_copy("mkv", False))
            self.assertFalse(tab_stream_copy("mp4", False), "H.264 has to be encoded from VP8/VP9")
            self.assertFalse(tab_stream_copy("webm", True), "a burned-in overlay is a filter, not a copy")
        with patch.dict(os.environ, {"SCREENREC_QT": "PySide2"}):
            self.assertFalse(tab_stream_copy("webm", False),
                           "the legacy player cannot open VP8/VP9, so it always re-encodes")

    def test_the_realtime_webm_encoder_is_not_asked_to_be_clever(self):
        options = video_options("webm", "balanced", 30)
        self.assertIn("libvpx-vp9", options)
        self.assertIn("realtime", options)
        self.assertIn("6", options)
        self.assertEqual(options[options.index("-g") + 1], "60")

    def test_mux_filter_chain_is_supported_by_legacy_ffmpeg(self):
        from screenrec.recorder import muxer
        calls = []
        finished = type("Result", (), {"returncode": 0, "stderr": b""})()
        with patch.object(muxer.subprocess, "run", side_effect=lambda *args, **kwargs: calls.append(args) or finished):
            mux_audio(Path("video.mp4"), [(Path("mic.wav"), 0), (Path("system.wav"), 0.4)], Path("out.mp4"), Settings(), 5)
        command = calls[0][0]
        chain = command[command.index("-filter_complex") + 1]
        self.assertNotIn("all=1", chain)
        self.assertNotIn("normalize", chain)
        self.assertIn("adelay=0|0", chain)
        self.assertIn("adelay=400|400", chain)

    def test_container_options_work_in_modern_and_legacy_profiles(self):
        from screenrec.config.recording import container_options
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(container_options("mp4"))
        with patch.dict(os.environ, {"SCREENREC_QT": "PySide2"}):
            self.assertEqual(container_options("mp4"), [])
    def test_invalid_persisted_options_fall_back(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Settings, "path", return_value=Path(directory) / "settings.json"):
            Settings.path().write_text('{"file_format":"exe","quality":"invalid","audio_mode":"bad","audio_bitrate":-1}')
            self.assertEqual(Settings.load(), Settings())
        with self.assertRaises(ValueError):
            video_options("invalid", "balanced", 30)

    def test_audio_failure_does_not_silently_save_video(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch("screenrec.recorder.worker.AudioSession") as session, \
             patch("screenrec.recorder.worker.Encoder") as encoder:
            session.return_value.prepare.side_effect = RuntimeError("Device unavailable")
            session.return_value.origin = None
            worker = RecordingWorker({"width": 64, "height": 48}, directory, 15,
                                      settings=Settings(audio_mode="microphone"))
            errors, saved = [], []
            worker.failed.connect(errors.append)
            worker.recording_saved.connect(saved.append)
            worker.run()
            self.assertIn("Device unavailable", errors[0])
            self.assertEqual(saved, [])
            encoder.assert_not_called()
            session.return_value.finish.assert_called_once()

    def test_audio_finish_failure_keeps_finalized_video(self):
        class Source:
            def __init__(self, _): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def grab(self): return bytes([20, 80, 140, 255]) * 64 * 48

        class Audio:
            origin = None
            def __init__(self, settings, directory): self.directory = directory
            def prepare(self): pass
            def start(self, origin): self.origin = origin
            def finish(self, check=True): raise RuntimeError("Audio device stopped")

        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.recorder.worker.ScreenSource", Source), \
             patch("screenrec.recorder.worker.AudioSession", Audio), \
             patch("screenrec.recorder.worker.mux_audio"):
            worker = RecordingWorker({"width": 64, "height": 48}, folder, 15,
                                     settings=Settings(audio_mode="microphone"))
            saved, warnings, errors = [], [], []
            worker.recording_started.connect(lambda _: worker.stop())
            worker.recording_saved.connect(saved.append)
            worker.warning.connect(warnings.append)
            worker.failed.connect(errors.append)
            worker.run()
            self.assertEqual(len(saved), 1)
            self.assertTrue(Path(saved[0]).is_file())
            self.assertIn("Audio device stopped", warnings[0])
            self.assertTrue(list(Path(folder).glob(".*.parts")))
            self.assertEqual(errors, [])
