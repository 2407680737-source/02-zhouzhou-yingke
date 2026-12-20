import io
import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from recorder_app import media


INFO = {"width": 480, "height": 854, "duration": 12.0, "video_codec": "h264", "audio_codec": "aac"}


class MediaSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.session = self.root / "主播_测试"
        self.session.mkdir()
        self.ts = self.session / "part_00000.ts"
        self.ts.write_bytes(b"original recoverable bytes")
        self.metadata = {"app": media.APP_MARKER, "schema": 1, "state": "recording", "parts": {}}
        media._write_manifest(self.session, self.metadata)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_audio_is_rejected(self):
        response = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 480, "height": 854}],
                    "format": {"duration": "12"}}
        with patch.object(media, "_managed_run", return_value=subprocess.CompletedProcess([], 0, json.dumps(response).encode())):
            with self.assertRaisesRegex(media.MediaError, "声音"):
                media.probe_media(Path("ffprobe"), self.ts)

    def test_announced_aac_without_audio_initialization_is_rejected(self):
        # Observed on a stalled live HLS connection: the container declares AAC
        # but no usable audio header/frames have arrived. A codec label alone
        # must not be reported as a sound-preserving recording.
        response = {"streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 540, "height": 952},
            {"codec_type": "audio", "codec_name": "aac", "sample_rate": "0", "channels": 0},
        ], "format": {"duration": "2.955"}}
        with patch.object(media, "_managed_run", return_value=subprocess.CompletedProcess([], 0, json.dumps(response).encode())):
            with self.assertRaisesRegex(media.MediaError, "声音"):
                media.probe_media(Path("ffprobe"), self.ts)

    def test_failed_remux_keeps_original_and_marks_recovery(self):
        with patch.object(media, "probe_media", return_value=INFO.copy()), patch.object(
            media, "_managed_run", return_value=subprocess.CompletedProcess([], 1, b"")
        ):
            outputs, error = media._finalize_parts(Path("ffmpeg"), Path("ffprobe"), self.session, self.metadata)
        self.assertFalse(outputs)
        self.assertTrue(self.ts.exists())
        self.assertTrue(error)
        saved = json.loads((self.session / ".session.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "needs_recovery")
        self.assertEqual(saved["pending_parts"], [self.ts.name])

    def test_empty_connection_is_no_media_instead_of_complete(self):
        self.ts.unlink()
        with patch.object(media, "_managed_run") as run:
            outputs, warning = media._finalize_parts(Path("ffmpeg"), Path("ffprobe"), self.session, self.metadata)
            run.assert_not_called()
        self.assertEqual(outputs, [])
        self.assertEqual(self.metadata["state"], "no_media")
        self.assertIn("没有收到", warning)
        self.assertEqual(self.metadata["warning"], warning)
        self.assertFalse(self.metadata["error"])

    def test_invalid_aac_repairs_audio_and_always_retains_original(self):
        commands = []

        def fake_run(command, timeout):
            commands.append(command)
            if len(commands) == 1:
                return subprocess.CompletedProcess(command, 1, b"")
            if command[-1] != "-":
                Path(command[-1]).write_bytes(b"verified repaired MP4")
            return subprocess.CompletedProcess(command, 0, b"")

        with patch.object(media, "probe_media", side_effect=lambda *args: INFO.copy()), patch.object(
            media, "_managed_run", side_effect=fake_run
        ), patch.object(media, "_verify_full"):
            outputs, error = media._finalize_parts(Path("ffmpeg"), Path("ffprobe"), self.session, self.metadata)
        self.assertTrue(outputs)
        self.assertFalse(error)
        self.assertTrue(self.ts.exists())
        part = self.metadata["parts"]["part_00000.mp4"]
        self.assertTrue(part["audio_reencoded"])
        self.assertFalse(part["video_reencoded"])
        self.assertEqual(self.metadata["state"], "complete_with_originals")
        self.assertIn("损坏分段", self.metadata["warning"])

    def test_video_corruption_falls_back_to_h264_and_requires_full_decode(self):
        commands = []

        def fake_run(command, timeout):
            commands.append(command)
            if command[-1] != "-":
                Path(command[-1]).write_bytes(b"repaired MP4")
            return subprocess.CompletedProcess(command, 0, b"")

        with patch.object(media, "probe_media", side_effect=lambda *args: INFO.copy()), patch.object(
            media, "_managed_run", side_effect=fake_run
        ), patch.object(media, "_verify_full", side_effect=[media.MediaError("损坏画面"), None]) as verify:
            result = media._repair_part(Path("ffmpeg"), Path("ffprobe"), self.ts,
                                        self.session / ".part_00000.mp4.tmp", INFO.copy())
        self.assertTrue(result["audio_reencoded"])
        self.assertTrue(result["video_reencoded"])
        self.assertEqual(verify.call_count, 2)
        self.assertIn("libopenh264", commands[-1])
        self.assertTrue(self.ts.exists())

    def test_bad_output_duration_never_replaces_original(self):
        def fake_remux(command, timeout):
            if command[-1] != "-":
                Path(command[-1]).write_bytes(b"short output")
            return subprocess.CompletedProcess(command, 0, b"")

        short = dict(INFO, duration=1.0)
        with patch.object(media, "probe_media", side_effect=[INFO.copy(), short]), patch.object(
            media, "_managed_run", side_effect=fake_remux
        ):
            outputs, error = media._finalize_parts(Path("ffmpeg"), Path("ffprobe"), self.session, self.metadata)
        self.assertFalse(outputs)
        self.assertTrue(self.ts.exists())
        self.assertFalse(self.ts.with_suffix(".mp4").exists())
        self.assertIn("时长异常", error)

    def test_verified_output_atomically_replaces_ts_and_can_recover_twice(self):
        def fake_remux(command, timeout):
            if command[-1] != "-":
                Path(command[-1]).write_bytes(b"valid MP4 bytes")
            return subprocess.CompletedProcess(command, 0, b"")

        with patch.object(media, "probe_media", return_value=INFO.copy()), patch.object(
            media, "_managed_run", side_effect=fake_remux
        ):
            outputs = media.recover_recordings(Path("ffmpeg"), Path("ffprobe"), self.root)
            second = media.recover_recordings(Path("ffmpeg"), Path("ffprobe"), self.root)
        self.assertEqual(outputs, [self.ts.with_suffix(".mp4")])
        self.assertFalse(self.ts.exists())
        self.assertFalse(second)
        saved = json.loads((self.session / ".session.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["actual_resolution"], [480, 854])
        self.assertEqual(saved["parts"]["part_00000.mp4"]["audio_codec"], "aac")

    def test_legacy_migration_keeps_original_transport_after_verified_remux(self):
        def fake_remux(command, timeout):
            if command[-1] != "-":
                Path(command[-1]).write_bytes(b"verified MP4")
            return subprocess.CompletedProcess(command, 0, b"")

        self.metadata["preserve_original"] = True
        with patch.object(media, "probe_media", return_value=INFO.copy()), patch.object(
                media, "_managed_run", side_effect=fake_remux):
            outputs, error = media._finalize_parts(Path("ffmpeg"), Path("ffprobe"), self.session, self.metadata)
        self.assertFalse(error)
        self.assertEqual(outputs, [self.ts.with_suffix(".mp4")])
        self.assertTrue(self.ts.exists())
        self.assertIn(self.ts.name, self.metadata["retained_originals"])

    def test_actual_frame_verification_fails_before_original_transport_is_removed(self):
        def fake_remux(command, timeout):
            if command[-1] != "-":
                Path(command[-1]).write_bytes(b"container declares video but no frame decodes")
            return subprocess.CompletedProcess(command, 0, b"")

        with patch.object(media, "probe_media", return_value=INFO.copy()), patch.object(
                media, "_managed_run", side_effect=fake_remux):
            outputs, error = media._finalize_parts(Path("ffmpeg"), Path("ffprobe"), self.session, self.metadata,
                output_verifier=Mock(side_effect=media.MediaError("没有实际画面")))
        self.assertEqual(outputs, [])
        self.assertTrue(error)
        self.assertTrue(self.ts.exists())
        self.assertFalse(self.ts.with_suffix(".mp4").exists())
        self.assertEqual(self.metadata["state"], "needs_recovery")

    def test_recovery_skips_active_sessions_and_unrelated_user_ts(self):
        lock = media._SessionLock(self.session)
        other = self.root / "users-own-files"
        other.mkdir()
        other_ts = other / "part_00000.ts"
        other_ts.write_bytes(b"do not touch")
        try:
            with patch.object(media, "_managed_run") as run:
                self.assertEqual(media.recover_recordings(Path("ffmpeg"), Path("ffprobe"), self.root), [])
                run.assert_not_called()
            self.assertTrue(self.ts.exists())
            self.assertEqual(other_ts.read_bytes(), b"do not touch")
        finally:
            lock.close()

    def test_crashed_tail_salvages_prefix_and_retains_original(self):
        def fake_remux(command, timeout):
            if command[-1] != "-":
                Path(command[-1]).write_bytes(b"valid MP4 prefix")
            return subprocess.CompletedProcess(command, 0, b"")

        prefix = dict(INFO, duration=11.0)
        with patch.object(media, "probe_media", side_effect=[INFO.copy(), INFO.copy(), prefix]), patch.object(
            media, "_verify_tail", side_effect=[media.MediaError("损坏的末尾"), None]
        ), patch.object(media, "_managed_run", side_effect=fake_remux):
            outputs, error = media._finalize_parts(Path("ffmpeg"), Path("ffprobe"), self.session, self.metadata)
        self.assertTrue(outputs)
        self.assertFalse(error)
        self.assertTrue(self.ts.exists())
        self.assertEqual(self.metadata["state"], "complete_with_originals")
        self.assertEqual(self.metadata["retained_originals"], [self.ts.name])
        self.assertEqual(self.metadata["parts"]["part_00000.mp4"]["trimmed_tail_seconds"], 1.0)

    def test_progress_counts_only_media_and_survives_segment_timestamp_reset(self):
        recorder = media.MediaRecorder(Path("ffmpeg"), Path("ffprobe"), self.root)
        # ms is FFmpeg's legacy duplicate of us. Counting both would double the
        # recorded time. The final reset simulates a muxer resetting timestamps.
        recorder._process = SimpleNamespace(stdout=io.BytesIO(
            b"out_time_us=2000000\nout_time_ms=2000000\nout_time_us=5000000\n"
            b"out_time_ms=5000000\nout_time_us=1000000\nout_time_us=3000000\n"
        ))
        recorder._read_progress()
        self.assertEqual(recorder.recorded_seconds, 8.0)

    def test_disk_shortage_stops_before_filling_disk(self):
        recorder = media.MediaRecorder(Path("ffmpeg"), Path("ffprobe"), self.root, min_free_bytes=100)
        recorder._process = Mock()
        recorder._process.poll.return_value = None
        with patch.object(media.shutil, "disk_usage", return_value=SimpleNamespace(free=99)), patch.object(recorder, "stop") as stop:
            self.assertIn("空间不足", recorder.check())
            stop.assert_called_once()

    def test_media_stall_stops_even_if_process_remains_alive(self):
        recorder = media.MediaRecorder(Path("ffmpeg"), Path("ffprobe"), self.root, min_free_bytes=0)
        recorder._process = Mock()
        recorder._process.poll.return_value = None
        recorder._last_progress = time.monotonic() - 100
        with patch.object(recorder, "stop") as stop:
            self.assertIn("75 秒", recorder.check())
            stop.assert_called_once()

    def test_error_messages_cannot_echo_signed_url_or_cookie(self):
        recorder = media.MediaRecorder(Path("ffmpeg"), Path("ffprobe"), self.root)
        secret = "EXAMPLE_TOKEN_AND_COOKIE"
        recorder._process = SimpleNamespace(stderr=io.BytesIO(
            f"https://example.invalid/live?token={secret}: Server returned 403 Forbidden\n".encode()
        ))
        recorder._read_errors()
        self.assertNotIn(secret, recorder._stderr_error)
        self.assertIn("授权", recorder._stderr_error)

    def test_header_injection_is_rejected_before_starting_process(self):
        recorder = media.MediaRecorder(Path("ffmpeg"), Path("ffprobe"), self.root)
        recorder.session_dir = self.session
        source = SimpleNamespace(url="https://example.invalid/live", headers={"Cookie": "x\r\nInjected: yes"})
        with self.assertRaisesRegex(media.MediaError, "请求头"):
            recorder._command(source)

    def test_record_command_requires_audio_and_never_upscales(self):
        recorder = media.MediaRecorder(Path("ffmpeg"), Path("ffprobe"), self.root)
        recorder.session_dir = self.session
        source = SimpleNamespace(url="https://example.invalid/live", headers={})
        command = recorder._command(source)
        self.assertIn("0:a:0", command)
        self.assertNotIn("0:a:0?", command)
        self.assertNotIn("-vf", command)
        self.assertNotIn("-s", command)

    def test_whole_recording_has_no_timed_cut_or_duration_limit(self):
        recorder = media.MediaRecorder(Path("ffmpeg"), Path("ffprobe"), self.root)
        recorder.session_dir = self.session
        command = recorder._command(SimpleNamespace(url="https://example.invalid/live", headers={}))
        self.assertEqual(command[-2:], ["mpegts", str(self.session / "part_00000.ts")])
        self.assertNotIn("-segment_time", command)
        self.assertNotIn("-reset_timestamps", command)
        self.assertNotIn("-t", command)


if __name__ == "__main__":
    unittest.main()
