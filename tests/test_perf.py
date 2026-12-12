import os
import unittest

from screenrec.config.perf import (DISCONNECT_SECONDS, MACHINE_MODES, RETRY_WINDOW_SECONDS, convert_threads,
                                   detect, installed_memory_gb, is_weak, machine_profile, tab_policy, usable_cores)
from screenrec.config.settings import Settings


class MachineProfileTests(unittest.TestCase):
    def test_auto_profile_calls_a_small_machine_weak(self):
        self.assertTrue(detect("auto", cores=4, memory_gb=16)["low"])
        self.assertTrue(detect("auto", cores=8, memory_gb=8)["low"])
        self.assertFalse(detect("auto", cores=8, memory_gb=16)["low"])
        self.assertTrue(is_weak(2, 0), "a machine whose memory cannot be read is judged by its cores")

    def test_an_explicit_choice_overrides_the_probe(self):
        self.assertTrue(detect("low", cores=32, memory_gb=128)["low"])
        self.assertFalse(detect("full", cores=2, memory_gb=4)["low"])
        self.assertEqual(detect("low", cores=32, memory_gb=128)["source"], "setting")
        self.assertEqual(detect("nonsense", cores=32, memory_gb=128)["source"], "auto")

    def test_the_settings_only_accept_a_known_profile(self):
        self.assertEqual(Settings.from_data({"machine_profile": "weak"}).machine_profile, "auto")
        self.assertEqual(Settings.from_data({"machine_profile": "low"}).machine_profile, "low")
        self.assertEqual(machine_profile(Settings(machine_profile="low"))["low"], True)

    def test_a_weak_machine_gets_the_cheaper_browser_stream(self):
        low = tab_policy(Settings(machine_profile="low"))
        full = tab_policy(Settings(machine_profile="full"))
        self.assertEqual(full["bitrate"], 12 * 1000 * 1000)
        self.assertEqual(low["bitrate"], 5 * 1000 * 1000)
        self.assertEqual(full["part"], 8 * 1024 * 1024)
        self.assertEqual(low["part"], 4 * 1024 * 1024)
        self.assertGreater(low["queue"], full["queue"], "a weak machine routinely runs a deeper queue")
        self.assertLess(low["hardQueue"], full["hardQueue"], "but it has less memory to spend on it")
        self.assertFalse(full["low"])
        self.assertEqual(low["codecs"], ["vp9", "vp8"])

    def test_quality_selects_the_bitrate_ladder(self):
        self.assertEqual(tab_policy(Settings(quality="high", machine_profile="full"))["bitrate"], 20 * 1000 * 1000)
        self.assertEqual(tab_policy(Settings(quality="compact", machine_profile="low"))["bitrate"], 2500 * 1000)
        self.assertEqual(tab_policy(Settings(quality="unknown", machine_profile="full"))["bitrate"], 12 * 1000 * 1000)

    def test_background_conversion_leaves_the_capture_a_core(self):
        self.assertEqual(convert_threads(1), 1)
        self.assertEqual(convert_threads(2), 1)
        self.assertEqual(convert_threads(4), 2)
        self.assertEqual(convert_threads(16), 8)
        self.assertEqual(tab_policy(Settings(machine_profile="low"))["threads"], convert_threads(
            machine_profile(Settings(machine_profile="low"))["cores"]))

    def test_the_watchdog_outlives_the_extension_retries(self):
        self.assertGreater(DISCONNECT_SECONDS, RETRY_WINDOW_SECONDS,
                           "the application must not give up before the extension finishes retrying")

    def test_the_probe_reports_the_real_machine(self):
        self.assertGreaterEqual(usable_cores(), 1)
        self.assertGreaterEqual(installed_memory_gb(), 0.0)
        profile = machine_profile(Settings())
        self.assertIn(profile["profile"], MACHINE_MODES)
        self.assertLessEqual(profile["cores"], max(1, os.cpu_count() or 1) * 4)


if __name__ == "__main__":
    unittest.main()
