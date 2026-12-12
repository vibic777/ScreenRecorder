import contextlib
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from screenrec.qt.QtWidgets import QApplication
from screenrec.config.segments import (MAX_MINUTES, UNIT_BYTES, boundary, chunk_path,
                                       free_chunk_path, limits, normalize)
from screenrec.config.settings import Settings
from screenrec.recorder.worker import RecordingWorker


def chunked(**kwargs):
    """Settings that split for the test duration instead of the shipped defaults."""
    return Settings(filename_prefix="Cut", filename_date=False, filename_time=False,
                    filename_uuid=False, segment_size=0, segment_minutes=1, **kwargs)


def unchunked(**kwargs):
    """Settings with both ceilings off; only a manual cut can split the recording."""
    return Settings(filename_prefix="Cut", filename_date=False, filename_time=False,
                    filename_uuid=False, segment_size=0, segment_minutes=0, **kwargs)


class SegmentLimitTests(unittest.TestCase):
    def test_default_policy_splits_at_thirty_minutes_and_six_hundred_megabytes(self):
        settings = Settings()
        self.assertEqual((settings.segment_minutes, settings.segment_size, settings.segment_unit), (30, 600, "mb"))
        self.assertEqual(limits(settings), (30 * 60, 600 * UNIT_BYTES["mb"]))

    def test_size_unit_selects_the_byte_ceiling(self):
        for unit in ("b", "kb", "mb", "gb"):
            self.assertEqual(limits(Settings(segment_minutes=0, segment_size=2, segment_unit=unit)),
                             (0, 2 * UNIT_BYTES[unit]))

    def test_zero_limits_keep_the_whole_recording_in_one_file(self):
        self.assertEqual(limits(Settings(segment_minutes=0, segment_size=0, segment_unit="gb")), (0, 0))

    def test_normalize_clamps_limits_and_rejects_unknown_units(self):
        settings = Settings(segment_minutes=MAX_MINUTES + 500, segment_size=-7, segment_unit="tb")
        normalize(settings)
        self.assertEqual((settings.segment_minutes, settings.segment_size, settings.segment_unit), (MAX_MINUTES, 0, "mb"))

    def test_loaded_settings_are_normalized(self):
        settings = Settings.from_data({"segment_minutes": 10 ** 6, "segment_size": 3, "segment_unit": "petabytes"})
        self.assertEqual(settings.segment_minutes, MAX_MINUTES)
        self.assertEqual((settings.segment_size, settings.segment_unit), (3, "mb"))

    def test_loaded_defaults_and_wrong_types_fall_back(self):
        self.assertEqual((Settings.from_data({}).segment_minutes, Settings.from_data({}).segment_size), (30, 600))
        self.assertEqual(Settings.from_data({"segment_size": "large"}).segment_size, 600)


class BoundaryTests(unittest.TestCase):
    def test_duration_limit_cuts_on_the_frame_count(self):
        self.assertFalse(boundary(899, 0, 30, 0, 30))
        self.assertTrue(boundary(900, 0, 30, 0, 30))

    def test_size_limit_cuts_on_written_bytes(self):
        self.assertFalse(boundary(1, 1023, 0, 1024, 30))
        self.assertTrue(boundary(1, 1024, 0, 1024, 30))

    def test_whichever_limit_comes_first_starts_the_next_file(self):
        self.assertTrue(boundary(60, 10, 1, 10 ** 9, 30))
        self.assertTrue(boundary(10 ** 6, 10 ** 9, 3600, 1000, 30))
        self.assertFalse(boundary(10, 10, 0, 0, 30))


class ChunkNamingTests(unittest.TestCase):
    def test_unchunked_recording_keeps_the_reserved_name(self):
        self.assertEqual(chunk_path(Path("out/ScreenRec.mp4"), 4, False), Path("out/ScreenRec.mp4"))

    def test_chunks_are_numbered(self):
        self.assertEqual(chunk_path(Path("out/ScreenRec.mp4"), 12, True).name, "ScreenRec_012.mp4")

    def test_free_chunk_path_skips_names_taken_by_earlier_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / "ScreenRec.mp4"
            (Path(folder) / "ScreenRec_001.mp4").touch()
            (Path(folder) / "ScreenRec_002.mp4").touch()
            self.assertEqual(free_chunk_path(base, 1, True).name, "ScreenRec_003.mp4")
            self.assertEqual(free_chunk_path(base, 1, False), base)


class RotationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    class Source:
        width, height = 64, 48
        frames = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def grab(self):
            if self.cut_at and self.frames + 1 == self.cut_at:
                # A press from another thread lands on the boundary between two frames.
                self.worker.cut_chunk()
            self.frames += 1
            self.clock.now += 1 / 30
            if self.frames >= self.stop_at:
                self.worker.stop()
            return bytes([9, 60, 120, 255]) * 64 * 48

    class Clock:
        def __init__(self):
            self.now = 1000.0

        def monotonic(self):
            return self.now

    class Audio:
        def __init__(self, settings, directory):
            self.path = directory / "microphone.wav"
            self.origin = None

        def prepare(self):
            self.path.write_bytes(b"chunked audio")

        def start(self, origin):
            self.origin = origin

        def check(self):
            pass

        def finish(self, check=True):
            return [(self.path, 0)]

    def record(self, settings, grabs, frames_per_chunk, mux_fails_at=0, open_fails_at=0, cut_at=0):
        clock = self.Clock()
        source = self.Source()
        source.clock = clock
        source.stop_at = grabs
        source.cut_at = cut_at
        worker = RecordingWorker({"width": 64, "height": 48}, str(self.folder), 30, settings=settings)
        source.worker = worker
        started, saved, finished, errors, muxed, rotated = [], [], [], [], [], []
        worker.recording_started.connect(started.append)
        worker.segment_saved.connect(saved.append)
        worker.recording_saved.connect(finished.append)
        worker.failed.connect(errors.append)
        worker.chunk_rotated.connect(rotated.append)

        def cut(frames, written, seconds, size, fps):
            return frames >= frames_per_chunk

        def mux(*args):
            if mux_fails_at and len(muxed) + 1 == mux_fails_at:
                raise RuntimeError("mux failed")
            muxed.append(args)

        patches = [patch("screenrec.recorder.worker.ScreenSource", lambda monitor: source),
                   patch("screenrec.recorder.worker.boundary", cut),
                   patch("screenrec.recorder.worker.time", clock),
                   patch("screenrec.recorder.worker.mux_audio", side_effect=mux),
                   patch("screenrec.recorder.worker.AudioSession", self.Audio)]
        if open_fails_at:
            patches.append(patch("screenrec.recorder.worker.Encoder", self.flaky_encoder(open_fails_at)))
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            worker.run()
        return saved, muxed, finished, errors, worker, rotated

    def flaky_encoder(self, fail_on):
        """Encoder that refuses to open the chunk number given by fail_on."""
        from screenrec.recorder.encoder import Encoder
        opens = []

        class Flaky(Encoder):
            def __init__(self, *args, **kwargs):
                opens.append(len(opens) + 1)
                if len(opens) == fail_on:
                    raise RuntimeError("cannot open chunk")
                super().__init__(*args, **kwargs)

        return Flaky

    def test_each_chunk_is_published_as_a_numbered_file(self):
        saved, _, finished, errors, _, _ = self.record(chunked(audio_mode="none"), grabs=6, frames_per_chunk=2)
        self.assertEqual(errors, [])
        self.assertEqual([Path(path).name for path in saved], ["Cut_001.mp4", "Cut_002.mp4", "Cut_003.mp4"])
        self.assertTrue(all(Path(path).is_file() and Path(path).stat().st_size for path in saved))
        self.assertEqual(finished, [saved[0]])

    def test_recording_without_audio_needs_no_temporary_parts(self):
        self.record(chunked(audio_mode="none"), grabs=6, frames_per_chunk=2)
        self.assertFalse(list(self.folder.glob(".*.parts")))
        self.assertFalse(list(self.folder.glob("*.recording")))

    def test_recording_that_never_reaches_a_boundary_keeps_the_plain_name(self):
        saved, _, _, errors, _, _ = self.record(chunked(audio_mode="none"), grabs=2, frames_per_chunk=99)
        self.assertEqual(errors, [])
        self.assertEqual([Path(path).name for path in saved], ["Cut.mp4"])

    def test_audio_is_sliced_from_each_chunk_origin(self):
        saved, muxed, finished, errors, _, _ = self.record(chunked(audio_mode="microphone"), grabs=6, frames_per_chunk=2)
        self.assertEqual(errors, [])
        self.assertEqual([Path(path).name for path in saved], ["Cut_001.mp4", "Cut_002.mp4", "Cut_003.mp4"])
        self.assertEqual(len(muxed), 3)
        self.assertEqual([call[2] for call in muxed], [Path(path) for path in saved])
        self.assertEqual([call[4] for call in muxed], [2 / 30, 2 / 30, 1 / 30])
        starts = [call[5] for call in muxed]
        for actual, expected in zip(starts, [0.0, 2 / 30, 4 / 30]):
            self.assertAlmostEqual(actual, expected, places=6)
        self.assertEqual(finished, [saved[0]])
        self.assertFalse((self.folder / ".Cut.parts").exists())

    def test_a_failed_chunk_keeps_the_chunks_that_are_already_done(self):
        saved, muxed, finished, errors, _, _ = self.record(chunked(audio_mode="microphone"), grabs=6,
                                                       frames_per_chunk=2, mux_fails_at=2)
        self.assertEqual(len(errors), 1)
        self.assertIn("mux failed", errors[0])
        self.assertIn("1 finished chunks were kept", errors[0])
        # The first chunk reached its output file before the second one failed.
        self.assertEqual([Path(call[2]).name for call in muxed], ["Cut_001.mp4"])
        self.assertEqual(saved, [])
        self.assertEqual(finished, [])
        # The unfinished chunks and the audio are kept for recovery.
        self.assertTrue((self.folder / ".Cut.parts").exists())
        self.assertEqual(len(list((self.folder / ".Cut.parts").glob("video-*.mp4"))), 2)

    def test_a_chunk_that_cannot_open_keeps_the_previous_chunk(self):
        saved, _, finished, errors, _, _ = self.record(chunked(audio_mode="none"), grabs=6,
                                                    frames_per_chunk=2, open_fails_at=2)
        self.assertEqual(len(errors), 1)
        self.assertIn("cannot open chunk", errors[0])
        self.assertIn("1 finished chunks were kept", errors[0])
        self.assertEqual(finished, [])
        self.assertEqual(saved, [])
        self.assertEqual([path.name for path in self.folder.glob("*.mp4")], ["Cut.mp4"])

    def test_a_manual_cut_numbers_the_files_when_both_limits_are_off(self):
        saved, _, finished, errors, _, rotated = self.record(unchunked(audio_mode="none"), grabs=6,
                                                            frames_per_chunk=99, cut_at=3)
        self.assertEqual(errors, [])
        self.assertEqual([Path(path).name for path in saved], ["Cut_001.mp4", "Cut_002.mp4"])
        self.assertEqual(rotated, [2])
        self.assertEqual(finished, [saved[0]])
        self.assertTrue(all(Path(path).is_file() and Path(path).stat().st_size for path in saved))

    def test_a_manual_cut_slices_audio_from_the_moment_of_the_cut(self):
        saved, muxed, _, errors, _, _ = self.record(unchunked(audio_mode="microphone"), grabs=6,
                                                   frames_per_chunk=99, cut_at=3)
        self.assertEqual(errors, [])
        self.assertEqual([Path(path).name for path in saved], ["Cut_001.mp4", "Cut_002.mp4"])
        self.assertEqual([call[4] for call in muxed], [2 / 30, 3 / 30])
        for actual, expected in zip([call[5] for call in muxed], [0.0, 2 / 30]):
            self.assertAlmostEqual(actual, expected, places=6)

    def test_a_manual_cut_and_a_ceiling_share_the_same_numbering(self):
        saved, _, _, errors, _, rotated = self.record(chunked(audio_mode="none"), grabs=6,
                                                     frames_per_chunk=3, cut_at=2)
        self.assertEqual(errors, [])
        self.assertEqual([Path(path).name for path in saved], ["Cut_001.mp4", "Cut_002.mp4", "Cut_003.mp4"])
        self.assertEqual(rotated, [2, 3])

    def test_a_manual_cut_skips_numbers_taken_by_an_earlier_session(self):
        (self.folder / "Cut_001.mp4").write_bytes(b"taken")
        saved, _, _, errors, _, _ = self.record(unchunked(audio_mode="none"), grabs=6,
                                               frames_per_chunk=99, cut_at=3)
        self.assertEqual(errors, [])
        self.assertEqual([Path(path).name for path in saved], ["Cut_002.mp4", "Cut_003.mp4"])
        self.assertEqual((self.folder / "Cut_001.mp4").read_bytes(), b"taken")


class ChunkFinalizationTests(unittest.TestCase):
    """The GUI waits for chunk finalization, so that wait itself must stay bounded."""

    def hang(self, worker, count):
        threads = []
        for _ in range(count):
            thread = threading.Thread(target=lambda: threading.Event().wait(30), daemon=True)
            with worker.chunk_lock:
                worker.chunk_threads.append(thread)
            thread.start()
            threads.append(thread)
        return threads

    def test_one_hung_encoder_does_not_multiply_the_wait(self):
        worker = RecordingWorker({"width": 64, "height": 48}, "unused", 30)
        worker.FINALIZE_TIMEOUT = 0.2
        threads = self.hang(worker, 6)
        start = time.perf_counter()
        errors = worker._wait_for_chunks()
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(errors), 6)
        self.assertTrue(all(thread.is_alive() for thread in threads))

    def test_a_failure_reported_after_the_deadline_is_still_returned(self):
        worker = RecordingWorker({"width": 64, "height": 48}, "unused", 30)

        def late():
            time.sleep(0.05)
            with worker.chunk_lock:
                worker.chunk_errors.append("late failure")

        thread = threading.Thread(target=late, daemon=True)
        with worker.chunk_lock:
            worker.chunk_threads.append(thread)
        thread.start()
        self.assertEqual(worker._wait_for_chunks(), ["late failure"])


class SettingsDialogChunkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def dialog(self, settings):
        from screenrec.ui.settings_dialog import SettingsDialog
        dialog = SettingsDialog(settings)
        self.addCleanup(dialog.close)
        return dialog

    def test_widgets_start_from_the_saved_limits(self):
        dialog = self.dialog(Settings(segment_minutes=45, segment_size=2, segment_unit="gb"))
        self.assertEqual(dialog.chunk_minutes.value(), 45)
        self.assertEqual((dialog.chunk_size.value(), dialog.chunk_unit.currentData()), (2, "gb"))

    def test_result_settings_round_trip(self):
        settings = Settings(segment_minutes=5, segment_size=700, segment_unit="kb")
        self.assertEqual(self.dialog(settings).result_settings(), settings)

    def test_zero_limits_are_labelled_off(self):
        dialog = self.dialog(Settings(segment_minutes=0, segment_size=0))
        self.assertEqual(dialog.chunk_minutes.text(), "Off")
        self.assertEqual(dialog.chunk_summary.text(),
                         "No splitting — the whole recording stays in one file.")

    def test_summary_names_both_limits(self):
        dialog = self.dialog(Settings(segment_minutes=30, segment_size=600, segment_unit="mb"))
        self.assertIn("every 30 min", dialog.chunk_summary.text())
        self.assertIn("every 600 MB", dialog.chunk_summary.text())

    def test_summary_follows_edits(self):
        dialog = self.dialog(Settings(segment_minutes=30, segment_size=600, segment_unit="mb"))
        dialog.chunk_size.setValue(0)
        dialog.update_chunks()
        self.assertNotIn("600", dialog.chunk_summary.text())
        dialog.chunk_size.setValue(4)
        dialog.chunk_unit.setCurrentIndex(dialog.chunk_unit.findData("gb"))
        dialog.update_chunks()
        self.assertIn("every 4 GB", dialog.chunk_summary.text())


if __name__ == "__main__":
    unittest.main()
