from pathlib import Path
import tempfile
import unittest

from recorder_app.config import AppConfig
from recorder_app.engine import Monitor
from recorder_app.platforms import LiveInfo, ProbeError, StreamSource


class Provider:
    def __init__(self, sequence):
        self.sequence = iter(sequence)

    def probe(self, _link):
        item = next(self.sequence)
        if isinstance(item, Exception):
            raise item
        return item


class Recording:
    def __init__(self):
        self.starts = self.stops = self.finalizes = 0
        self.running = False
        self.last_error = ""
        self.issue = None
        self.recorded_seconds = 0

    def start(self, source, name):
        self.starts += 1
        self.running = True
        return Path("session")

    def is_running(self):
        return self.running

    def stop(self):
        self.stops += 1
        self.running = False

    def check(self):
        return self.issue

    def finalize(self):
        self.finalizes += 1
        return [Path("session/001.mp4")]


LIVE = LiveInfo(True, "测试主播", sources=[StreamSource("https://example.invalid/live", 480, 854)])
OFF = LiveInfo(False, "测试主播")


class EngineTests(unittest.TestCase):
    def make_monitor(self, sequence):
        self.events, self.instances = [], []
        self.now = 0
        def factory():
            recorder = Recording()
            self.instances.append(recorder)
            return recorder
        monitor = Monitor(AppConfig(link="https://www.platform.example.invalid/user/example"), Provider(sequence),
                          factory, self.events.append, clock=lambda: self.now)
        return monitor

    def test_live_no_duplicate_and_confirmed_end(self):
        monitor = self.make_monitor([LIVE, LIVE, OFF, OFF, OFF, LIVE])
        monitor.tick()
        monitor.tick()
        self.assertEqual(len(self.instances), 1)
        recorder = self.instances[0]
        self.assertEqual(recorder.starts, 1)
        monitor.tick()
        self.now += 20
        monitor.tick()
        self.assertEqual(recorder.stops, 0)
        self.now += 20
        monitor.tick()
        self.assertEqual((recorder.stops, recorder.finalizes), (1, 1))
        self.assertEqual(monitor.state, "waiting")
        monitor.tick()
        self.assertEqual(len(self.instances), 2)

    def test_network_errors_never_stop_healthy_recorder(self):
        monitor = self.make_monitor([LIVE, OFF, ProbeError("网络暂不可用"), OFF, OFF, LIVE])
        for index in range(6):
            self.now = index * 30
            monitor.tick()
        self.assertEqual(len(self.instances), 1)
        self.assertEqual(self.instances[0].stops, 0)
        self.assertEqual(monitor.offline_count, 0)

    def test_grace_required_even_three_probes(self):
        monitor = self.make_monitor([LIVE, OFF, OFF, OFF])
        for _ in range(4):
            monitor.tick()
        self.assertEqual(self.instances[0].stops, 0)

    def test_disconnect_finalizes_then_reconnects(self):
        monitor = self.make_monitor([LIVE, LIVE])
        monitor.tick()
        self.instances[0].running = False
        monitor.tick()
        self.assertEqual(self.instances[0].finalizes, 1)
        self.assertEqual(len(self.instances), 2)

    def test_broadcast_publishes_once_after_confirmed_end_not_on_reconnect(self):
        monitor = self.make_monitor([LIVE, LIVE, OFF, OFF, OFF, OFF])
        calls = []
        def publish():
            calls.append(True)
            return [Path("whole-broadcast.mp4")]
        monitor.broadcast_finalize = publish
        monitor.tick()
        self.instances[0].running = False
        monitor.tick()
        self.assertEqual(calls, [])
        monitor.tick()
        self.now = 20
        monitor.tick()
        self.now = 40
        monitor.tick()
        self.assertEqual(calls, [True])
        monitor.tick()
        monitor._finish_broadcast()
        self.assertEqual(calls, [True])

    def test_space_exhaustion_stops_and_retains(self):
        monitor = self.make_monitor([LIVE])
        monitor.tick()
        self.instances[0].issue = "磁盘空间不足"
        monitor.tick()
        self.assertTrue(monitor.stop_event.is_set())
        self.assertEqual(self.instances[0].finalizes, 1)
        self.assertEqual(monitor.state, "error")

    def test_user_stop_finalizes_once(self):
        monitor = self.make_monitor([LIVE])
        monitor.tick()
        monitor.request_stop()
        monitor._finish()
        monitor._finish()
        self.assertEqual(self.instances[0].stops, 1)
        self.assertEqual(self.instances[0].finalizes, 1)

    def test_saved_media_measurements_survive_stop(self):
        monitor = self.make_monitor([LIVE])
        monitor.tick()
        recorder = self.instances[0]
        recorder.metadata = {"actual_resolution": [720, 1280], "actual_audio_codec": "aac"}
        monitor._finish()
        self.assertIsNone(monitor.recorder)
        self.assertEqual(monitor.last_media_metadata["actual_resolution"], [720, 1280])
        recorder.metadata["actual_audio_codec"] = "changed"
        self.assertEqual(monitor.last_media_metadata["actual_audio_codec"], "aac")

    def test_fatal_media_component_error_stops_instead_of_retrying(self):
        monitor = self.make_monitor([LIVE])
        monitor.tick()
        recorder = self.instances[0]
        recorder.fatal_error = True
        recorder.issue = "录制组件未能加载，请完整解压软件。"
        monitor.tick()
        self.assertTrue(monitor.stop_event.is_set())
        self.assertEqual(monitor.state, "error")
        self.assertEqual(recorder.finalizes, 1)

    def test_failed_probe_backs_off(self):
        monitor = self.make_monitor([ProbeError("网络错误")] * 5)
        self.assertEqual([monitor.tick() for _ in range(5)], [30, 60, 120, 120, 120])
        self.assertFalse(self.instances)

    def test_media_duration_accumulates_reconnect_and_resets_new_broadcast(self):
        monitor = self.make_monitor([LIVE, LIVE, OFF, OFF, OFF, LIVE])
        monitor.tick()
        self.instances[0].recorded_seconds = 8
        self.instances[0].running = False
        monitor.tick()
        self.instances[1].recorded_seconds = 6
        self.assertEqual(monitor.recorded_seconds, 14)
        monitor.tick()
        self.now = 20
        monitor.tick()
        self.now = 40
        monitor.tick()
        self.assertEqual(monitor.recorded_seconds, 14)
        monitor.tick()
        self.assertEqual(monitor.recorded_seconds, 0)

    def test_new_broadcast_resets_duration_after_disconnected_offline_end(self):
        monitor = self.make_monitor([LIVE, OFF, OFF, OFF, LIVE])
        monitor.tick()
        self.instances[0].recorded_seconds = 8
        self.instances[0].running = False
        monitor.tick()
        self.now = 20
        monitor.tick()
        self.now = 40
        monitor.tick()
        self.assertEqual(monitor.recorded_seconds, 8)
        monitor.tick()
        self.assertEqual(monitor.recorded_seconds, 0)

    def test_does_not_claim_recording_until_media_progress_exists(self):
        monitor = self.make_monitor([LIVE, LIVE, ProbeError("查询暂不可用")])
        monitor.tick()
        self.assertEqual(monitor.state, "connecting")
        self.instances[0].recorded_seconds = 2
        monitor.tick()
        self.assertEqual(monitor.state, "recording")
        monitor.tick()
        self.assertEqual(monitor.state, "recording")

    def test_blocked_component_stops_instead_of_repeated_launches(self):
        monitor = self.make_monitor([LIVE])
        recorder = Recording()
        def blocked_start(*args):
            recorder.last_error = "Windows 应用程序控制拦截了录制组件，当前无法录制。"
            raise RuntimeError("start denied")
        recorder.start = blocked_start
        recorder.finalize = lambda: []
        monitor.recorder_factory = lambda: recorder
        self.assertEqual(monitor.tick(), 0)
        self.assertTrue(monitor.stop_event.is_set())
        self.assertEqual(monitor.state, "error")
        self.assertIn("应用程序控制", self.events[-1].message)


if __name__ == "__main__":
    unittest.main()
