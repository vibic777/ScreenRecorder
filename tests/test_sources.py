import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import json
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication
from screenrec.config.settings import Settings
from screenrec.config.perf import convert_threads, machine_profile
from screenrec.recorder.browser_tab import TabChunk, TabSession, BrowserWorker
from screenrec.recorder.encoder import Encoder
from screenrec.ui.region_selector import physical_region


class SourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def wait_session(self, worker, deadline):
        while worker.session is None and time.monotonic() < deadline:
            self.qt.processEvents()
            time.sleep(.02)
        self.assertIsNotNone(worker.session)
        return worker.session

    def clip(self, directory, name="input.webm", frames=15):
        """A real WebM the extension could have produced, plus the size to claim in the header."""
        input_file = Path(directory)/name
        encoder = Encoder(input_file, 64, 48, 15, "webm", "balanced")
        for _ in range(frames):
            encoder.write(bytes([20, 80, 140, 255])*64*48)
        encoder.finish()
        return input_file

    def test_region_dpi_negative_monitor_and_clamp(self):
        monitor = {"left":-1920, "top":-200, "width":1920, "height":1080}
        region = physical_region(QRect(100,50,400,300), 1280,720,monitor)
        self.assertEqual(region, {"kind":"region","left":-1770,"top":-125,"width":600,"height":450})
        self.assertRaises(ValueError, physical_region, QRect(0,0,1,1), 1920,1080,monitor)
        region = physical_region(QRect(1200,600,500,500),1280,720,monitor)
        self.assertEqual(region["width"],120)
        self.assertEqual(region["height"],180)

    def request(self, session, route, body=None, token=None, origin="chrome-extension://test", total=None,
                extra=None):
        headers={"X-ScreenRec-Token":session.token if token is None else token,"Origin":origin}
        if route.startswith("/chunk"):
            part = int(route.split("part=")[-1]) if "part=" in route else 0
            headers["X-Chunk-Size"] = str(total if total is not None else part + len(body or b""))
        headers.update(extra or {})
        request = urllib.request.Request(f"http://127.0.0.1:{session.server.server_port}"+route, data=body,
             headers=headers)
        return urllib.request.urlopen(request,timeout=3).read()

    def begin(self, session, caps=("split",), title="Pinned tab"):
        """Announce the extension the way 0.4.0 does: its capabilities and its version."""
        return json.loads(self.request(session, "/begin", json.dumps({"title": title, "caps": list(caps),
                                                                      "version": "0.4.0"}).encode()))

    def test_bridge_auth_order_retry_and_end(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory)/"video.webm", Settings())
            try:
                session.ready=True
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.request(session,"/config",token="wrong")
                self.assertEqual(error.exception.code,403)
                with self.assertRaises(urllib.error.HTTPError):
                    self.request(session,"/config",origin="https://example.com")
                self.request(session,"/begin",b'{"title":"Test"}')
                self.request(session,"/chunk?seq=0&part=0",b"head",total=6)
                with self.assertRaises(urllib.error.HTTPError):
                    self.request(session,"/chunk?seq=0&part=0",b"head")
                with self.assertRaises(urllib.error.HTTPError):
                    self.request(session,"/chunk?seq=2&part=0",b"invalid")
                self.request(session,"/chunk?seq=0&part=4",b"er",total=6)
                self.request(session,"/chunk?seq=1&part=0",b"tail")
                self.request(session,"/end",b"{}")
                self.assertTrue(session.ended.is_set())
                self.assertEqual(session.sequence,2)
            finally:
                session.close()
            self.assertEqual((Path(directory)/"video.webm").read_bytes(),b"headertail")

    def test_bridge_orders_chunks_before_end(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory)/"ordered.webm", Settings())
            try:
                session.ready = True
                self.request(session,"/begin",b'{"title":"Test"}')
                first = urllib.request.Request(
                    f"http://127.0.0.1:{session.server.server_port}/chunk?seq=0&part=0",
                    data=b"first", headers={"X-ScreenRec-Token":session.token,
                    "Origin":"chrome-extension://test", "X-Chunk-Size":"9"})
                self.assertLess(urllib.request.urlopen(first,timeout=3).status,300)
                self.request(session,"/chunk?seq=0&part=5",b"last",total=9)
                self.request(session,"/end",b"{}")
                self.assertEqual(session.sequence,1)
            finally:
                session.close()
            self.assertEqual((Path(directory)/"ordered.webm").read_bytes(),b"firstlast")

    def test_browser_worker_complete_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            input_file = Path(directory)/"input.webm"
            encoder = Encoder(input_file,64,48,15,"webm","balanced")
            for _ in range(15):
                encoder.write(bytes([20,80,140,255])*64*48)
            encoder.finish()
            from PySide6.QtGui import QImage, QColor
            from screenrec.config.templates import default_template
            logo = QImage(32,24,QImage.Format.Format_ARGB32)
            logo.fill(QColor("red"))
            logo_path = Path(directory)/"logo.png"
            logo.save(str(logo_path))
            overlay = default_template()
            overlay["image"].update(enabled=True,path=str(logo_path),x=.25,y=.25,w=.5,h=.5)
            worker = BrowserWorker(Settings(output_dir=directory, audio_mode="none",overlay_enabled=True,overlay=overlay,filename_prefix="TabTest",filename_date=False,filename_time=False,filename_uuid=False))
            errors,saved = [],[]
            worker.failed.connect(errors.append)
            worker.recording_saved.connect(saved.append)
            worker.start()
            deadline=time.monotonic()+15
            try:
                while worker.session is None and time.monotonic()<deadline:
                    self.qt.processEvents()
                    time.sleep(.02)
                self.assertIsNotNone(worker.session)
                session=worker.session
                self.request(session,"/begin",b'{"title":"Pinned tab"}')
                self.request(session,"/chunk?seq=0",input_file.read_bytes())
                self.request(session,"/end",b"{}")
                while worker.isRunning() and time.monotonic()<deadline:
                    self.qt.processEvents()
                    time.sleep(.02)
                self.qt.processEvents()
                self.assertFalse(worker.isRunning())
                self.assertEqual(errors,[])
                self.assertEqual(len(saved),1)
                self.assertEqual(Path(saved[0]).name,"TabTest.mp4")
                self.assertGreater(Path(saved[0]).stat().st_size,100)
                from imageio_ffmpeg import read_frames
                import numpy as np
                reader=read_frames(saved[0],pix_fmt="rgb24")
                try:
                    next(reader)
                    pixel=np.frombuffer(next(reader),np.uint8).reshape(48,64,3)[24,32]
                    self.assertGreater(int(pixel[0]),220)
                    self.assertLess(int(pixel[1]),30)
                finally:
                    reader.close()
                self.assertFalse(list(Path(directory).glob(".*.parts")))
            finally:
                worker.stop()
                worker.wait()

    def test_cancel_tab_before_connection_does_not_record(self):
        with tempfile.TemporaryDirectory() as directory, patch("screenrec.recorder.browser_tab.AudioSession") as audio:
            worker=BrowserWorker(Settings(output_dir=directory))
            saved=[]
            worker.recording_saved.connect(saved.append)
            worker.start()
            time.sleep(.1)
            worker.stop()
            self.assertTrue(worker.wait(5000))
            self.qt.processEvents()
            self.assertEqual(saved,[])
            self.assertEqual(list(Path(directory).glob(".*.parts")), [])
            audio.assert_not_called()

    def test_both_workers_expose_every_signal_the_application_connects(self):
        from screenrec.recorder.worker import RecordingWorker
        desktop = RecordingWorker({"width": 64, "height": 48}, "unused", 30)
        tab = BrowserWorker(Settings())
        for worker in (desktop, tab):
            for name in ("recording_started", "recording_saved", "segment_saved", "failed", "warning",
                         "finalizing", "chunk_rotated"):
                self.assertTrue(hasattr(worker, name), f"{type(worker).__name__} has no {name} signal")
            self.assertTrue(callable(getattr(worker, "cut_chunk", None)))
        # A tab chunk can only be cut once the connected extension has agreed to rotate
        # its encoder, so the capability is unknown before /begin and the control waits.
        self.assertFalse(tab.supports_cut)

    def test_bridge_rejects_a_non_ascii_token_instead_of_dropping_the_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory)/"video.webm", Settings())
            try:
                session.ready = True
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.request(session, "/config", token="é"*32)
                self.assertEqual(error.exception.code, 403)
                self.request(session, "/config")
            finally:
                session.close()

    def test_tab_recording_is_saved_when_the_audio_source_fails(self):
        class Audio:
            def __init__(self, settings, directory):
                self.origin = None

            def prepare(self):
                pass

            def start(self, origin):
                self.origin = origin

            def check(self):
                pass

            def finish(self, check=True):
                raise RuntimeError("microphone failed")

        with tempfile.TemporaryDirectory() as directory:
            input_file = Path(directory)/"input.webm"
            encoder = Encoder(input_file, 64, 48, 15, "webm", "balanced")
            for _ in range(15):
                encoder.write(bytes([20, 80, 140, 255])*64*48)
            encoder.finish()
            worker = BrowserWorker(Settings(output_dir=directory, audio_mode="microphone", filename_prefix="TabTest",
                                            filename_date=False, filename_time=False, filename_uuid=False))
            errors, saved, warnings = [], [], []
            worker.failed.connect(errors.append)
            worker.recording_saved.connect(saved.append)
            worker.warning.connect(warnings.append)
            with patch("screenrec.recorder.browser_tab.AudioSession", Audio):
                worker.start()
                deadline = time.monotonic()+15
                try:
                    while worker.session is None and time.monotonic() < deadline:
                        self.qt.processEvents()
                        time.sleep(.02)
                    self.assertIsNotNone(worker.session)
                    self.request(worker.session, "/begin", b'{"title":"Pinned tab"}')
                    self.request(worker.session, "/chunk?seq=0", input_file.read_bytes())
                    self.request(worker.session, "/end", b"{}")
                    while worker.isRunning() and time.monotonic() < deadline:
                        self.qt.processEvents()
                        time.sleep(.02)
                finally:
                    worker.stop()
                    worker.wait()
            self.qt.processEvents()
            self.assertEqual(errors, [])
            self.assertEqual([Path(path).name for path in saved], ["TabTest.mp4"])
            self.assertEqual(len(warnings), 1)
            self.assertIn("microphone failed", warnings[0])
            self.assertIn("TabTest.mp4", warnings[0])
            self.assertGreater(Path(saved[0]).stat().st_size, 100)
            self.assertFalse(list(Path(directory).glob(".*.parts")))

    def test_config_offers_the_chunk_protocol_and_the_machine_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory)/"tab-001.webm", Settings(machine_profile="full"), splitting=True)
            try:
                session.ready = True
                config = json.loads(self.request(session, "/config"))
                self.assertIn("split", config["caps"])
                self.assertFalse(config["split"], "no chunk is owed to the extension yet")
                self.assertEqual(config["chunk"], 1)
                self.assertEqual(config["tab"]["bitrate"], 12 * 1000 * 1000)
                self.assertEqual(config["tab"]["part"], 8 * 1024 * 1024)
                self.assertGreater(config["tab"]["retry"], 0)
            finally:
                session.close()

    def test_a_weak_machine_is_offered_the_cheaper_and_smaller_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory)/"tab-001.webm", Settings(machine_profile="low"))
            try:
                session.ready = True
                tab = json.loads(self.request(session, "/config"))["tab"]
                self.assertEqual(tab["bitrate"], 5 * 1000 * 1000)
                self.assertEqual(tab["part"], 4 * 1024 * 1024)
                self.assertGreaterEqual(tab["threads"], 1)
                self.assertLess(tab["hardQueue"], 512 * 1024 * 1024)
            finally:
                session.close()

    def test_bridge_rotates_the_raw_stream_into_numbered_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            session = TabSession(folder/"tab-001.webm", Settings(), base=folder/"Tab.webm", parts=folder,
                                 splitting=True)
            try:
                session.ready = True
                self.begin(session)
                self.request(session, "/chunk?seq=0", b"first-chunk")
                reply = json.loads(self.request(session, "/split", b"{}"))
                self.assertEqual(reply["chunk"], 2)
                self.assertTrue(reply["split"])
                self.assertEqual(session.take_rotations(), [2], "the tray label follows the new chunk")
                self.assertEqual(json.loads(self.request(session, "/chunk?seq=0", b"second-chunk")),
                                 {"ok": True, "stop": False, "split": False})
                self.request(session, "/end", b"{}")
                self.assertTrue(session.ended.is_set())
                self.assertEqual(session.sequence, 1)
                self.assertEqual([chunk.index for chunk in session.chunks], [1, 2])
                self.assertEqual([chunk.size for chunk in session.chunks], [11, 12])
                self.assertTrue(all(chunk.complete for chunk in session.chunks))
            finally:
                session.close()
            self.assertEqual((folder/"tab-001.webm").read_bytes(), b"first-chunk")
            self.assertEqual((folder/"tab-002.webm").read_bytes(), b"second-chunk")
            self.assertFalse((folder/"Tab.webm").exists(), "the plain name belongs to the worker, not the bridge")

    def test_the_split_request_reaches_the_extension_on_the_data_path(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory)/"tab-001.webm", Settings(), parts=Path(directory), splitting=True)
            try:
                session.ready = True
                self.begin(session)
                self.assertTrue(session.request_split())
                self.assertTrue(json.loads(self.request(session, "/config"))["split"])
                # A throttled background timer must not be the only way the extension
                # learns that a chunk is due, so the command rides along with the reply.
                self.assertTrue(json.loads(self.request(session, "/chunk?seq=0", b"frame"))["split"])
                self.assertTrue(json.loads(self.request(session, "/split", b"{}"))["split"])
                self.assertFalse(session.split_requested, "the request is spent once the chunk turned over")
                self.assertFalse(json.loads(self.request(session, "/chunk?seq=0", b"next"))["split"])
            finally:
                session.close()

    def test_a_split_of_an_empty_chunk_does_not_open_an_empty_file(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            session = TabSession(folder/"tab-001.webm", Settings(), parts=folder, splitting=True)
            try:
                session.ready = True
                self.begin(session)
                session.request_split()
                reply = json.loads(self.request(session, "/split", b"{}"))
                self.assertFalse(reply["split"])
                self.assertEqual(reply["chunk"], 1)
                self.assertEqual(session.rotations, 0)
                self.assertFalse((folder/"tab-002.webm").exists())
                self.assertFalse(session.split_requested, "a spent request must not be asked again")
                self.request(session, "/chunk?seq=0", b"data")
                self.request(session, "/end", b"{}")
            finally:
                session.close()
            self.assertEqual((folder/"tab-001.webm").read_bytes(), b"data")

    def test_an_extension_without_split_support_keeps_the_recording_in_one_file(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            session = TabSession(folder/"tab.webm", Settings(), parts=folder, splitting=True)
            try:
                session.ready = True
                self.begin(session, caps=())
                self.assertFalse(session.can_split)
                self.assertFalse(session.request_split(), "the application must not ask for what the bridge lacks")
                self.assertFalse(json.loads(self.request(session, "/config"))["split"])
                self.request(session, "/chunk?seq=0", b"only-chunk")
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.request(session, "/split", b"{}")
                self.assertEqual(error.exception.code, 409)
                self.request(session, "/end", b"{}")
            finally:
                session.close()
            self.assertEqual((folder/"tab.webm").read_bytes(), b"only-chunk")
            self.assertFalse(list(folder.glob("tab-*.webm")))

    def test_a_lost_reply_is_retried_without_losing_or_duplicating_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory)/"video.webm", Settings())
            try:
                session.ready = True
                self.request(session, "/begin", b'{"title":"Test"}')
                self.request(session, "/chunk?seq=0&part=0", b"abc", total=6)
                self.request(session, "/chunk?seq=0&part=0", b"abc", total=6)
                self.request(session, "/chunk?seq=0&part=3", b"def", total=6)
                self.request(session, "/chunk?seq=0", b"abc", total=6)
                self.assertEqual(session.sequence, 1)
                self.request(session, "/chunk?seq=1&part=0", b"ghi")
                self.request(session, "/end", b"{}")
                self.assertEqual(session.sequence, 2)
            finally:
                session.close()
            self.assertEqual((Path(directory)/"video.webm").read_bytes(), b"abcdefghi")

    def test_a_tab_recording_is_published_as_numbered_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = self.clip(directory).read_bytes()
            worker = BrowserWorker(Settings(output_dir=directory, audio_mode="none", machine_profile="full",
                                            segment_minutes=30, filename_prefix="TabCut", filename_date=False,
                                            filename_time=False, filename_uuid=False))
            errors, parts, rotated, saved = [], [], [], []
            worker.failed.connect(errors.append)
            worker.segment_saved.connect(parts.append)
            worker.chunk_rotated.connect(rotated.append)
            worker.recording_saved.connect(saved.append)
            worker.start()
            deadline = time.monotonic()+20
            try:
                session = self.wait_session(worker, deadline)
                self.assertTrue(session.splitting)
                self.begin(session)
                self.assertTrue(worker.supports_cut, "a connected extension can be asked to cut a chunk")
                self.request(session, "/chunk?seq=0", payload)
                self.request(session, "/split", b"{}")
                self.request(session, "/chunk?seq=0", payload)
                self.request(session, "/end", b"{}")
                while worker.isRunning() and time.monotonic() < deadline:
                    self.qt.processEvents()
                    time.sleep(.02)
                self.qt.processEvents()
                self.assertEqual(errors, [])
                self.assertEqual(rotated, [2])
                self.assertEqual([Path(path).name for path in parts], ["TabCut_001.mp4", "TabCut_002.mp4"])
                self.assertEqual([Path(path).name for path in saved], ["TabCut_001.mp4"])
                for path in parts:
                    self.assertGreater(Path(path).stat().st_size, 100)
                self.assertFalse(list(Path(directory).glob(".*.parts")))
            finally:
                worker.stop()
                worker.wait()

    def test_an_aborted_tab_recording_hands_over_the_chunks_it_delivered(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = self.clip(directory).read_bytes()
            worker = BrowserWorker(Settings(output_dir=directory, audio_mode="none", machine_profile="full",
                                            segment_minutes=30, filename_prefix="TabLoss", filename_date=False,
                                            filename_time=False, filename_uuid=False))
            errors, parts, saved = [], [], []
            worker.failed.connect(errors.append)
            worker.segment_saved.connect(parts.append)
            worker.recording_saved.connect(saved.append)
            worker.start()
            deadline = time.monotonic()+20
            try:
                session = self.wait_session(worker, deadline)
                self.begin(session)
                self.request(session, "/chunk?seq=0", payload)
                self.request(session, "/split", b"{}")
                self.request(session, "/chunk?seq=0", payload)
                self.request(session, "/abort", b'{"error":"The browser stopped sharing this tab"}')
                while worker.isRunning() and time.monotonic() < deadline:
                    self.qt.processEvents()
                    time.sleep(.02)
                self.qt.processEvents()
                self.assertEqual(len(errors), 1)
                self.assertIn("The browser stopped sharing this tab", errors[0])
                self.assertIn("2", errors[0], "the report says how much footage survived")
                self.assertEqual([Path(path).name for path in parts], ["TabLoss_001.mp4", "TabLoss_002.mp4"])
                self.assertEqual(len(saved), 1)
                self.assertFalse(list(Path(directory).glob(".*.parts")),
                                 "published chunks make the temporary folder redundant, even after a failure")
            finally:
                worker.stop()
                worker.wait()

    def test_a_webm_target_copies_the_browser_stream_instead_of_reencoding_it(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            raw = self.clip(directory, "tab-001.webm")
            session = TabSession(folder/"tab-002.webm", Settings(machine_profile="full"), base=folder/"Tab.webm",
                                 parts=folder, splitting=True)
            worker = BrowserWorker(Settings(output_dir=directory, file_format="webm", audio_mode="none",
                                            machine_profile="full"))
            chunk = TabChunk(1, raw, time.monotonic())
            chunk.size = raw.stat().st_size
            try:
                with patch("screenrec.recorder.browser_tab.subprocess.run") as run:
                    run.return_value.returncode = 0
                    worker._encode_chunk(session, chunk)
            finally:
                session.close()
            command = run.call_args[0][0]
            self.assertEqual(command[command.index("-c")+1], "copy", "the browser already made the final codec")
            self.assertNotIn("-crf", command)
            self.assertNotIn("-vf", command)
            self.assertEqual(Path(chunk.video).name, "video-001.webm")

    def test_the_background_conversion_is_given_only_part_of_the_machine(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            raw = self.clip(directory, "tab-001.webm")
            session = TabSession(folder/"tab-002.webm", Settings(machine_profile="low"), base=folder/"Tab.mp4",
                                 parts=folder, splitting=True)
            worker = BrowserWorker(Settings(output_dir=directory, audio_mode="none", machine_profile="low"))
            chunk = TabChunk(1, raw, time.monotonic())
            chunk.size = raw.stat().st_size
            try:
                # The bound is a processor bound: an encode that runs on the card has no
                # threads in this process to ration.  The selection is pinned rather than
                # left to the probe, which knows what this particular machine can do.
                with patch("screenrec.recorder.browser_tab.encoders.select", return_value="libx264"), \
                     patch("screenrec.recorder.browser_tab.subprocess.run") as run:
                    run.return_value.returncode = 0
                    worker._encode_chunk(session, chunk)
            finally:
                session.close()
            command = run.call_args[0][0]
            expected = convert_threads(machine_profile(Settings(machine_profile="low"))["cores"])
            self.assertEqual(command[command.index("-threads")+1], str(expected))
            self.assertIn("-c:v", command, "an H.264 target has no copy path and must be encoded")
            worker.stop_event.set()
            with patch("screenrec.recorder.browser_tab.encoders.select", return_value="libx264"), \
                 patch("screenrec.recorder.browser_tab.subprocess.run") as last:
                last.return_value.returncode = 0
                worker._encode_chunk(session, chunk)
            self.assertEqual(last.call_args[0][0][last.call_args[0][0].index("-threads")+1], "0",
                             "the tail of a session has no capture to share the machine with")
            with patch("screenrec.recorder.browser_tab.encoders.select", return_value="h264_nvenc"), \
                 patch("screenrec.config.encoders.ffmpeg_version", return_value=(7, 1)), \
                 patch("screenrec.recorder.browser_tab.subprocess.run") as card:
                card.return_value.returncode = 0
                worker._encode_chunk(session, chunk)
            command = card.call_args[0][0]
            self.assertEqual(command[command.index("-c:v")+1], "h264_nvenc")
            self.assertNotIn("-threads", command, "the card does its work outside this process")

    def test_bridge_rejects_malformed_json_and_incomplete_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            session = TabSession(Path(directory) / "video.webm", Settings())
            try:
                session.ready = True
                for route in ("/begin", "/abort"):
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        self.request(session, route, b"[]")
                    self.assertEqual(error.exception.code, 400)
                self.request(session, "/begin", b"{}")
                self.request(session, "/chunk?seq=0&part=0", b"abc", total=6)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.request(session, "/end", b"{}")
                self.assertEqual(error.exception.code, 409)
                self.assertFalse(session.ended.is_set())
                with self.assertRaises(urllib.error.HTTPError):
                    self.request(session, "/chunk?seq=0&part=3", b"d", total=4)
                self.request(session, "/chunk?seq=0&part=3", b"def", total=6)
                self.request(session, "/end", b"{}")
            finally:
                session.close()
            self.assertEqual((Path(directory) / "video.webm").read_bytes(), b"abcdef")
