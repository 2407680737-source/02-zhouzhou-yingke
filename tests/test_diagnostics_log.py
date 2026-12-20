from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from recorder_app.diagnostics_log import DiagnosticsLog, build_fingerprint, safe_detail


class DiagnosticsLogTests(unittest.TestCase):
    def read_all(self, folder):
        return "\n".join(p.read_text(encoding="utf-8") for p in Path(folder).glob("*.json*"))

    def test_snapshot_identifies_state_build_and_local_time_without_ui(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder), clock=lambda: datetime(2026, 10, 26, 13, 27, tzinfo=timezone.utc))
            self.assertTrue(logger.status("connecting", "已检测到开播，正在连接并录制…",
                                          anchor="示例主播（示例分店）", quality="SD1", recorded_seconds=0,
                                          monitor_enabled=True))
            snapshot = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["state"], "connecting")
            self.assertEqual(snapshot["recorded_seconds"], 0)
            self.assertTrue(snapshot["monitor_enabled"])
            self.assertEqual(snapshot["pid"], os.getpid())
            self.assertEqual(snapshot["quality"], "SD1")
            self.assertIn("13:27:00", snapshot["timestamp_utc"])
            self.assertIn("21:27:00", snapshot["timestamp_local"])
            self.assertTrue(snapshot["timestamp_local"].endswith("+08:00"))
            self.assertRegex(snapshot["build_fingerprint"], r"^sha256:[a-f0-9]{64}$")
            self.assertEqual(snapshot["last_event"], "status")

    def test_unknown_fields_never_serialize_credentials_commands_or_headers(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            secret = "EXAMPLE_SESSION_VALUE"
            self.assertTrue(logger.event("probe_error", state="retrying", error_type=TimeoutError(secret),
                                         cookie=secret, link="https://example.test/?token=" + secret,
                                         query=secret, request_headers={"Cookie": secret}, headers=secret,
                                         stderr=secret, command=["ffmpeg", secret], traceback=secret,
                                         output_dir=secret, folder=secret, pid=secret,
                                         app_version=secret, build_fingerprint=secret))
            content = self.read_all(folder)
            self.assertNotIn(secret, content)
            for key in ("cookie", "link", "query", "request_headers", "stderr", "command", "traceback", "output_dir", "folder"):
                self.assertNotIn('"' + key + '":', content)
            snapshot = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["error_type"], "TimeoutError")
            self.assertEqual(snapshot["pid"], os.getpid())

    def test_allowed_text_fields_reject_urls_queries_and_cookie_values(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            secret = "EXAMPLE_TOKEN_VALUE"
            for text in ("https://cdn.test/live.flv?token=" + secret,
                         "Cookie: sessionid=" + secret, "?token=" + secret,
                         "ｈｔｔｐｓ：／／cdn.test/?token=" + secret,
                         "准备就绪\r\nsessionid=" + secret):
                self.assertTrue(logger.event("status", state="retrying", detail=text, message=text,
                                             anchor=text, quality=text, source_host=text))
            self.assertNotIn(secret, self.read_all(folder))
            self.assertNotIn("cdn.test", self.read_all(folder))

    def test_event_state_and_exception_codes_are_not_arbitrary_strings(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            secret = "UNRECOGNIZED_PRIVATE_VALUE"
            self.assertTrue(logger.event(secret, state=secret, error_type=secret, error_code=secret,
                                         detail=secret, message=secret, video_codec=secret,
                                         audio_codec=secret, source_protocol=secret))
            self.assertNotIn(secret, self.read_all(folder))
            snapshot = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["state"], "unknown")
            self.assertEqual(snapshot["last_event"], "unknown_event")
            self.assertEqual(snapshot["error_type"], "UnknownError")

    def test_explicit_media_fields_preserve_safe_diagnostic_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            self.assertTrue(logger.event("source_selected", state="connecting", source_host="pull-flv.example.test",
                                         source_protocol="https", source_format="flv", quality="SD1",
                                         width=480, height=846, audio_codec="aac", video_codec="h264",
                                         audio_sample_rate=44100, audio_channels=2, ffmpeg_pid=54321))
            snapshot = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["source_host"], "pull-flv.example.test")
            self.assertEqual(snapshot["width"], 480)
            self.assertEqual(snapshot["audio_sample_rate"], 44100)
            self.assertEqual(snapshot["ffmpeg_pid"], 54321)
            self.assertTrue(logger.snapshot(state="recording", recorded_seconds=12.34567))
            later = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(later["recorded_seconds"], 12.346)
            self.assertEqual(later["source_host"], snapshot["source_host"])

    def test_incremental_progress_keeps_detail_and_success_clears_stale_error(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            self.assertTrue(logger.event("probe_error", state="retrying", error_type="ReadTimeout",
                                         message="直播间状态查询失败（HTTP 403），稍后自动重试。"))
            self.assertTrue(logger.snapshot(state="retrying", recorded_seconds=0))
            failed = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertIn("HTTP 403", failed["detail"])
            self.assertEqual(failed["error_type"], "ReadTimeout")
            self.assertTrue(logger.status("recording", recorded_seconds=1))
            success = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertNotIn("error_type", success)
            self.assertEqual(success["detail"], "正在录制画面和声音。")

    def test_numeric_fields_reject_nan_infinity_huge_integer_and_boolean(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            for bad in (float("nan"), float("inf"), -(10**1000), 10**1000, True, "secret"):
                self.assertTrue(logger.snapshot(recorded_seconds=bad, width=bad, ffmpeg_pid=bad))
            snapshot = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["recorded_seconds"], 0)
            self.assertNotIn("width", snapshot)
            self.assertNotIn("ffmpeg_pid", snapshot)

    def test_rotation_bounds_every_jsonl_and_total_file_count(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder), max_bytes=1024, max_files=3)
            for attempt in range(80):
                self.assertTrue(logger.event("recording_progress", state="recording", recorded_seconds=attempt,
                                             anchor="测试主播" * 40, source_host="a" * 60 + ".example.test",
                                             detail="正在录制画面和声音。关闭此窗口后仍在托盘运行。"))
            logs = list(Path(folder).glob("events*.jsonl"))
            self.assertEqual(len(logs), 3)
            for log in logs:
                self.assertLessEqual(log.stat().st_size, 1024)
                for line in log.read_text(encoding="utf-8").splitlines():
                    json.loads(line)
            snapshot = json.loads(logger.snapshot_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["recorded_seconds"], 79)
            self.assertFalse(list(Path(folder).glob("*.tmp")))

    def test_single_file_mode_remains_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder), max_bytes=1024, max_files=1)
            for _ in range(20):
                self.assertTrue(logger.status("checking"))
            self.assertEqual(len(list(Path(folder).glob("events*.jsonl"))), 1)
            self.assertLessEqual(logger.event_path.stat().st_size, 1024)

    def test_atomic_snapshot_failure_preserves_previous_valid_status(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            self.assertTrue(logger.snapshot(state="waiting"))
            old = logger.snapshot_path.read_bytes()
            with patch.object(Path, "replace", side_effect=PermissionError("sensitive raw upstream text")):
                self.assertFalse(logger.snapshot(state="error"))
            self.assertEqual(logger.snapshot_path.read_bytes(), old)
            self.assertFalse(list(Path(folder).glob("*.tmp")))
            self.assertTrue(logger.snapshot(state="recording"))

    def test_unwritable_destination_does_not_break_recording_caller(self):
        with tempfile.TemporaryDirectory() as folder:
            blocked = Path(folder) / "file-instead-of-directory"
            blocked.write_text("unrelated content", encoding="utf-8")
            logger = DiagnosticsLog(blocked)
            self.assertFalse(logger.event("app_start", state="idle"))
            self.assertFalse(logger.snapshot(state="recording"))
            self.assertEqual(blocked.read_text(encoding="utf-8"), "unrelated content")

    def test_shared_logger_has_no_interleaved_or_partial_json_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            logger = DiagnosticsLog(Path(folder))
            def worker(number):
                return all(logger.event("recording_progress", state="recording", recorded_seconds=number * 20 + i)
                           for i in range(20))
            with ThreadPoolExecutor(max_workers=6) as pool:
                self.assertTrue(all(pool.map(worker, range(6))))
            lines = logger.event_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 120)
            self.assertTrue(all(json.loads(line)["event"] == "recording_progress" for line in lines))
            json.loads(logger.snapshot_path.read_text(encoding="utf-8"))

    def test_fingerprint_tracks_source_changes_and_ignores_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "recorder_app").mkdir()
            code = root / "recorder_app" / "ui.py"
            code.write_text("version = 1", encoding="utf-8")
            first = build_fingerprint(root)
            (root / "config.json").write_text('{"cookie":"EXAMPLE_COOKIE"}', encoding="utf-8")
            (root / "cookie.dat").write_bytes(b"private")
            self.assertEqual(first, build_fingerprint(root))
            code.write_text("version = 2", encoding="utf-8")
            self.assertNotEqual(first, build_fingerprint(root))

    def test_known_safe_status_and_failure_categories_remain_useful(self):
        self.assertEqual(safe_detail("已检测到开播，正在连接并录制…", "connecting"),
                         "已检测到开播，正在连接并录制…")
        self.assertIn("ROOM_JSON", safe_detail("直播间查询未返回可解析数据（ROOM_JSON），稍后自动重试。", "retrying"))
        self.assertIn("HTTP 403", safe_detail("直播间状态查询失败（HTTP 403），稍后自动重试。", "retrying"))
        self.assertIn("ReadTimeout", safe_detail("直播状态查询失败（ReadTimeout），稍后自动重试。", "retrying"))
        self.assertIn("30 秒", safe_detail("状态检测暂不可用，30 秒后重试。检测抖音超时，稍后自动重试；不会将网络超时当作下播。", "retrying"))


if __name__ == "__main__":
    unittest.main()
