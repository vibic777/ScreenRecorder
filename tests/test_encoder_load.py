"""Recording load: an encoder may be slow, but it may not become the user's problem.

A 1080p frame is 8 MB of BGRA and the encoder is asked for thirty of them a second.
Whether the machine keeps up or not, the capture thread has to keep running, every frame
that was accepted has to reach the file, and the ones that were not have to be counted
and said out loud.  These tests hold the encoder hostage to check exactly that, because
the failure they replace was a recording that froze and then died.
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from imageio_ffmpeg import count_frames_and_secs
from screenrec.qt.QtWidgets import QApplication
from screenrec.config.settings import Settings
from screenrec.recorder.encoder import Encoder
from screenrec.recorder.worker import RecordingWorker

FRAME = bytes([12, 50, 90, 255]) * 64 * 48
REAL_POPEN = subprocess.Popen   # the mock replaces the module attribute, this keeps the real one


class Sleeping:
    """A child that never reads its stdin: the shape of a machine with no cores left."""

    def __init__(self, *args, **kwargs):
        self.process = REAL_POPEN([sys.executable, "-c", "import time; time.sleep(60)"],
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.pid = self.process.pid

    def poll(self):
        return self.process.poll()

    def kill(self):
        self.process.kill()

    def wait(self, timeout=None):
        return self.process.wait(timeout)

    @property
    def stdin(self):
        return self.process.stdin


class EncoderQueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        # Patching `subprocess.Popen` replaces it for every module, and `get_ffmpeg_exe`
        # validates the binary with a subprocess the first time it is asked.  Warming that
        # cache here keeps the patched child from being handed to unrelated code.
        from imageio_ffmpeg import get_ffmpeg_exe
        get_ffmpeg_exe()

    def test_every_frame_the_encoder_took_reaches_the_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "video.mp4"
            encoder = Encoder(path, 64, 48, 15, "mp4", "compact", queue_frames=2)
            encoder.write(FRAME)
            accepted = refused = 0
            deadline = time.monotonic() + 15
            while accepted < 60 and time.monotonic() < deadline:
                # A queue that is merely busy empties as FFmpeg reads, so waiting is enough.
                if encoder.offer(FRAME):
                    accepted += 1
                else:
                    refused += 1
                    time.sleep(0.005)
            encoder.finish()
            self.assertEqual(accepted, 60, "a draining queue eventually takes every frame")
            self.assertEqual(accepted + 1, encoder.frames)
            self.assertEqual(encoder.frames, encoder.frames_written, "queued frames were lost")
            self.assertEqual(count_frames_and_secs(str(path))[0], encoder.frames_written)
            self.assertEqual(encoder.dropped, refused, "the counter holds the refusals and nothing else")

    def test_a_full_queue_drops_frames_instead_of_blocking_the_capture(self):
        with tempfile.TemporaryDirectory() as folder, patch("screenrec.recorder.encoder.subprocess.Popen",
                                                            side_effect=Sleeping):
            encoder = Encoder(Path(folder) / "video.mp4", 64, 48, 15, queue_frames=3)
            with patch.object(Encoder, "WRITE_TIMEOUT", 1.0):
                started = time.monotonic()
                taken = sum(1 for _ in range(40) if encoder.offer(FRAME))
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 1.0, "handing 40 frames to a stalled encoder blocked the caller")
                self.assertGreater(taken, 0, "an empty queue takes the frame")
                self.assertLess(taken, 40, "a full queue has to refuse rather than wait")
                self.assertEqual(encoder.dropped, 40 - taken, "a refused frame is a counted frame")
                # A caller that insists on the old guarantee is unbounded by the kill, not
                # by the wedged child: the watchdog has to end the wait.
                with self.assertRaises((OSError, RuntimeError, BrokenPipeError)):
                    encoder.write(FRAME)
                with self.assertRaises(RuntimeError):
                    encoder.finish()
                self.assertIsNotNone(encoder.process.poll(), "a wedged encoder must be killed")

    def test_write_waits_until_ffmpeg_has_the_frame(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "video.mp4"
            encoder = Encoder(path, 64, 48, 15, queue_frames=4)
            for _ in range(3):
                encoder.write(FRAME)
            self.assertEqual(encoder.frames_written, 3, "write() returned before FFmpeg had the bytes")
            encoder.finish()
            self.assertEqual(count_frames_and_secs(str(path))[0], 3)

    def test_the_chosen_card_encoder_records_a_real_file(self):
        from screenrec.config import encoders
        from imageio_ffmpeg import get_ffmpeg_exe
        encoders.reset()
        backend = encoders.detect()
        if not backend:
            self.skipTest("no hardware encoder on this machine to record with")
        # The card has a minimum frame size of its own — 145x64 measured on NVENC — which
        # is why `encoders.usable` keeps small captures away from it.  The probe uses this
        # same size, so a backend that got here has to encode at it.
        frame = bytes([12, 50, 90, 255]) * 320 * 240
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "card.mp4"
            encoder = Encoder(path, 320, 240, 15, "mp4", "balanced", backend=backend)
            for _ in range(15):
                encoder.write(frame)
            encoder.finish()
            self.assertEqual(count_frames_and_secs(str(path))[0], 15)
            self.assertEqual(encoder.dropped, 0)
            info = subprocess.run([get_ffmpeg_exe(), "-i", str(path)], capture_output=True,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertIn("Video: h264", info.stderr.decode(errors="replace"),
                          "the card was asked to encode and did not")


class SelectorTests(unittest.TestCase):
    def setUp(self):
        from screenrec.config import encoders
        self.encoders = encoders
        encoders.reset()

    def tearDown(self):
        self.encoders.reset()

    def test_the_probe_is_asked_once_and_remembered(self):
        with patch.object(self.encoders, "works", side_effect=lambda name, *rest: name == "h264_qsv"):
            self.assertEqual(self.encoders.detect(), "h264_qsv")
            with patch.object(self.encoders, "works", side_effect=AssertionError("probed twice")):
                self.assertEqual(self.encoders.detect(), "h264_qsv")
                self.assertEqual(self.encoders.select("mp4", "auto"), "h264_qsv")
                self.assertEqual(self.encoders.select("mkv", "auto"), "h264_qsv")

    def test_an_unfinished_probe_records_on_the_processor(self):
        # Nothing has been probed and nothing may be probed from here: a recording that
        # starts before the warm-up answers must not wait on a driver.
        with patch.object(self.encoders, "works", side_effect=AssertionError("probed on the capture path")):
            self.assertEqual(self.encoders.select("mp4", "auto"), self.encoders.SOFTWARE)
            self.assertFalse(self.encoders.ready())

    def test_a_card_that_cannot_encode_is_not_offered_again(self):
        with patch.object(self.encoders, "works", return_value=False):
            self.assertIsNone(self.encoders.detect())
            self.assertIsNone(self.encoders.detect())
            self.assertEqual(self.encoders.select("mp4", "gpu"), self.encoders.SOFTWARE)

    def test_webm_never_gets_a_hardware_encoder(self):
        with patch.object(self.encoders, "works", return_value=True):
            self.assertEqual(self.encoders.detect(), "h264_nvenc")
            self.assertEqual(self.encoders.select("webm", "auto"), self.encoders.SOFTWARE)
            self.assertEqual(self.encoders.select("webm", "gpu"), self.encoders.SOFTWARE)
        self.assertEqual(self.encoders.select("mp4", "cpu"), self.encoders.SOFTWARE)
        from screenrec.config.recording import video_options
        with self.assertRaises(ValueError):
            video_options("webm", "balanced", 30, backend="h264_nvenc")

    def test_a_frame_the_card_cannot_hold_stays_on_the_processor(self):
        # NVENC refuses frames under 145x64, and says so only after the process is running:
        # a card chosen for such a frame costs the file instead of the preference.
        self.assertFalse(self.encoders.usable("h264_nvenc", 65, 49))
        self.assertTrue(self.encoders.usable("h264_nvenc", 1920, 1080))
        self.assertTrue(self.encoders.usable(self.encoders.SOFTWARE, 8, 8))
        with patch.object(self.encoders, "works", return_value=True):
            self.assertEqual(self.encoders.detect(), "h264_nvenc")
            self.assertEqual(self.encoders.select("mp4", "gpu", size=(65, 49)), self.encoders.SOFTWARE)
            self.assertEqual(self.encoders.select("mp4", "gpu", size=(1920, 1080)), "h264_nvenc")

    def test_the_card_is_asked_for_the_thing_it_was_picked_for(self):
        from screenrec.config.recording import video_options
        for name in self.encoders.HARDWARE:
            options = video_options("mp4", "balanced", 30, backend=name)
            self.assertEqual(options[options.index("-c:v") + 1], name)
            self.assertNotIn("libx264", options)
            self.assertIn("-pix_fmt", options)
            self.assertNotIn("-crf", options, "hardware encoders take a quantiser, not CRF")

    def test_the_bundled_ffmpeg_is_asked_to_encode_three_real_frames(self):
        from screenrec.config.recording import video_options
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            target = Path(command[-1])
            target.write_bytes(b"0" * 4096)
            return type("Result", (), {"returncode": 0})()

        with patch.object(self.encoders.subprocess, "run", side_effect=fake_run):
            self.assertTrue(self.encoders.works("h264_nvenc", "mp4", "balanced", 30))
        command = calls[0]
        self.assertIn("lavfi", command)
        self.assertIn("-c:v", command)
        self.assertEqual(command[command.index("-c:v") + 1], "h264_nvenc")
        self.assertIn("-movflags", command, "the probe must use the container the recording uses")


class WorkerLoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def test_an_encoder_that_falls_behind_skips_frames_and_still_saves(self):
        class Source:
            def __init__(self, _): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def grab(self): return FRAME
            width, height = 64, 48

        class Behind:
            """A capture path whose encoder has no room left, frame after frame."""
            made = []

            def __init__(self, path, *args, **kwargs):
                self.path, self.frames, self.dropped = path, 0, 0
                Behind.made.append(self)

            def write(self, frame): self.frames += 1

            def offer(self, frame):
                self.dropped += 1
                return False

            def finish(self): self.path.write_bytes(b"video")

        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.recorder.worker.ScreenSource", Source), \
             patch("screenrec.recorder.worker.Encoder", Behind):
            worker = RecordingWorker({"width": 64, "height": 48}, folder, 15, settings=Settings())
            saved, errors, warnings = [], [], []
            worker.recording_started.connect(lambda _: threading.Timer(1.2, worker.stop).start())
            worker.recording_saved.connect(saved.append)
            worker.failed.connect(errors.append)
            worker.warning.connect(warnings.append)
            started = time.monotonic()
            worker.run()
            self.assertLess(time.monotonic() - started, 25, "a busy encoder held the recording open")
        self.assertEqual(errors, [])
        self.assertTrue(saved, "a recording that dropped frames still has to be saved")
        self.assertGreaterEqual(worker.dropped, worker.fps)
        self.assertTrue(warnings, "the user is told frames were skipped")
        self.assertEqual(Behind.made[0].frames, 1, "the first frame is still handed over the sure way")

    def test_a_card_that_cannot_start_costs_a_gpu_and_not_the_recording(self):
        class Source:
            def __init__(self, _): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def grab(self): return FRAME
            width, height = 64, 48

        attempts = []

        class Card:
            def __init__(self, path, *args, **kwargs):
                attempts.append(kwargs["backend"])
                if len(attempts) == 1:
                    path.write_bytes(b"")   # the child that failed left its file behind
                    raise RuntimeError("NVENC refused to start")
                self.path = path
                self.dropped = 0

            def write(self, frame): pass
            def offer(self, frame): return True
            def finish(self): self.path.write_bytes(b"video")

        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.recorder.worker.ScreenSource", Source), \
             patch("screenrec.recorder.worker.Encoder", Card), \
             patch("screenrec.recorder.worker.encoders.select", return_value="h264_nvenc"):
            worker = RecordingWorker({"width": 64, "height": 48}, folder, 15,
                                     settings=Settings(video_encoder="gpu", file_format="mp4"))
            saved, warnings = [], []
            worker.recording_started.connect(lambda _: worker.stop())
            worker.recording_saved.connect(saved.append)
            worker.warning.connect(warnings.append)
            worker.run()
        self.assertEqual(attempts, ["h264_nvenc", "libx264"], "the card is tried once, then the processor")
        self.assertEqual(worker.backend, "libx264")
        self.assertTrue(saved)
        self.assertTrue(any("NVENC" in text for text in warnings), warnings)

    def test_every_chunk_of_a_recording_keeps_the_same_encoder(self):
        class Source:
            def __init__(self, _): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def grab(self): return FRAME
            width, height = 64, 48

        backends = []

        class Real:
            def __init__(self, path, *args, **kwargs):
                backends.append(kwargs["backend"])
                self.path, self.frames, self.dropped = path, 0, 0

            def write(self, frame): self.frames += 1
            def offer(self, frame):
                self.frames += 1
                return True

            def finish(self): self.path.write_bytes(b"video")

        with tempfile.TemporaryDirectory() as folder, \
             patch("screenrec.recorder.worker.ScreenSource", Source), \
             patch("screenrec.recorder.worker.Encoder", Real), \
             patch("screenrec.recorder.worker.encoders.select", return_value="h264_nvenc"):
            worker = RecordingWorker({"width": 64, "height": 48}, folder, 15,
                                     settings=Settings(segment_minutes=0, segment_size=0, video_encoder="gpu"))
            worker.recording_started.connect(lambda _: worker.cut_chunk())
            worker.chunk_rotated.connect(lambda _: worker.stop())
            # The synthetic source never runs out of frames, so a regression that loses the
            # rotation has to end the session rather than hang the suite.
            safety = threading.Timer(20, worker.stop)
            safety.daemon = True
            safety.start()
            try:
                worker.run()
            finally:
                safety.cancel()
        self.assertEqual(backends, ["h264_nvenc", "h264_nvenc"],
                         "an encoder cannot change halfway through a recording")


class WeakProfileTests(unittest.TestCase):
    def test_a_weak_machine_bounds_the_cpu_encode(self):
        from screenrec.config import perf
        weak = {"low": True, "cores": 4, "memory_gb": 8, "source": "test", "profile": "auto"}
        strong = {"low": False, "cores": 32, "memory_gb": 64, "source": "test", "profile": "auto"}
        with patch.object(perf, "machine_profile", return_value=weak):
            self.assertEqual(perf.encode_threads(Settings()), 2)
            self.assertEqual(perf.encoder_queue_frames(Settings()), 3)
        with patch.object(perf, "machine_profile", return_value=strong):
            self.assertIsNone(perf.encode_threads(Settings()))
            self.assertEqual(perf.encoder_queue_frames(Settings()), 6)

    def test_the_bounds_reach_the_command_line(self):
        from screenrec.config.recording import video_options
        options = video_options("mp4", "balanced", 30, threads=2)
        self.assertEqual(options[options.index("-threads") + 1], "2")
        self.assertEqual(options[options.index("-c:v") + 1], "libx264")
        self.assertIn("-row-mt", video_options("webm", "balanced", 30))

    def test_the_preference_is_persisted_and_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            from screenrec.config.profiles import save_profile, load_profile
            save_profile(path, Settings(video_encoder="gpu"))
            self.assertEqual(load_profile(path, fallback=False).video_encoder, "gpu")
            path.write_text('{"video_encoder": "rtx"}', encoding="utf-8")
            self.assertEqual(Settings.from_data({"video_encoder": "rtx"}).video_encoder, "auto")


if __name__ == "__main__":
    unittest.main()
