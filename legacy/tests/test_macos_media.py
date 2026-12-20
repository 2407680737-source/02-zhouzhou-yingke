import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from recorder_app.media import APP_MARKER, MediaError
from studio_app import macos_media as media


INFO = {"width": 720, "height": 1280, "duration": 12.0, "video_codec": "h264", "audio_codec": "aac",
        "audio_sample_rate": 48000, "audio_channels": 2, "codec_signature": "matching codec headers",
        "codec_headers_measured": True}


class MacMediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.output = self.root / "recordings" / "主播_abcdef"
        self.library = media.FfmpegBroadcastLibrary(Path("ffmpeg"), Path("ffprobe"), self.output, "舟舟测试")

    def tearDown(self):
        self.tmp.cleanup()

    def add_clip(self, name, content=b"clip"):
        if self.library.group is None:
            recorder = self.library.new_recorder()
            self.assertIsInstance(recorder, media.PublishingMediaRecorder)
            self.assertEqual(recorder.segment_seconds, 0)
        path = self.library.group / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.library.add_parts([path])
        return path

    def test_single_clip_publishes_one_mp4_and_leaves_metadata_private(self):
        clip = self.add_clip("session/part_00000.mp4")
        group = self.library.group
        with patch.object(self.library, "_probe", return_value=INFO.copy()), patch.object(self.library, "_verify"):
            result = self.library.finish()
            self.assertEqual(self.library.finish(), [])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].parent, self.output)
        self.assertTrue(result[0].name.startswith("舟舟测试_"))
        self.assertEqual(result[0].read_bytes(), b"clip")
        self.assertFalse(clip.exists())
        self.assertEqual(list(self.output.iterdir()), result)
        self.assertFalse(group.is_relative_to(self.output))
        self.assertEqual(json.loads((group / ".broadcast.json").read_text(encoding="utf-8"))["state"], "complete")

    def test_reconnect_clips_publish_together_only_after_broadcast_finish(self):
        first = self.add_clip("session1/part_00000.mp4", b"one")
        second = self.add_clip("session2/part_00000.mp4", b"two")
        self.assertFalse(list(self.output.glob("*.mp4")))

        def merge(paths, target, measured):
            self.assertEqual(paths, [first, second])
            target.write_bytes(b"onetwo")

        def probe(path):
            return dict(INFO, duration=24.0 if path.name == ".whole-broadcast.mp4" else 12.0)

        with patch.object(self.library, "_merge", side_effect=merge), patch.object(
                self.library, "_probe", side_effect=probe), patch.object(self.library, "_verify"):
            result = self.library.finish()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].read_bytes(), b"onetwo")
        self.assertFalse(first.exists() or second.exists())

    def test_failed_publish_never_removes_inputs_or_exposes_partial_file(self):
        first = self.add_clip("s1/part_00000.mp4")
        second = self.add_clip("s2/part_00000.mp4")
        with patch.object(self.library, "_probe", return_value=INFO.copy()), patch.object(
                self.library, "_merge", side_effect=MediaError("未完成")):
            with self.assertRaises(MediaError):
                self.library.finish()
        self.assertTrue(first.exists() and second.exists())
        self.assertFalse(list(self.output.glob("*.mp4")))
        self.assertIsNotNone(self.library.group)

    def test_uncollected_completed_session_is_recovered_before_publish(self):
        self.library.new_recorder()
        folder = self.library.group / "session"
        folder.mkdir()
        clip = folder / "part_00000.mp4"
        clip.write_bytes(b"written just before GUI exit")
        (folder / ".session.json").write_text(json.dumps({"app": APP_MARKER, "schema": 1, "state": "complete"}))
        with patch.object(self.library, "_recover_session", return_value=[clip]) as recover, patch.object(
                self.library, "_probe", return_value=INFO.copy()), patch.object(self.library, "_verify"):
            result = self.library.finish()
        recover.assert_called_once()
        self.assertEqual(len(result), 1)

    def test_pending_transport_keeps_group_available_for_recovery(self):
        self.library.new_recorder()
        folder = self.library.group / "session"
        folder.mkdir()
        ts = folder / "part_00000.ts"
        ts.write_bytes(b"recoverable")
        metadata = {"app": APP_MARKER, "schema": 1, "state": "needs_recovery", "pending_parts": [ts.name]}
        (folder / ".session.json").write_text(json.dumps(metadata))
        with patch.object(media, "_require_macos"), patch.object(media, "_finalize_parts", return_value=([], "片段损坏")):
            with self.assertRaisesRegex(MediaError, "片段损坏"):
                self.library.finish()
        self.assertTrue(ts.exists())
        self.assertIsNotNone(self.library.group)
        self.assertFalse(list(self.output.glob("*.mp4")))

    def test_crash_after_atomic_publish_does_not_create_a_duplicate(self):
        self.add_clip("part_00000.mp4")
        group = self.library.group
        target = self.output / "already-published.mp4"
        self.output.mkdir(parents=True)
        target.write_bytes(b"verified")
        self.library._save("publishing", target)
        resumed = media.FfmpegBroadcastLibrary(Path("ffmpeg"), Path("ffprobe"), self.output, "舟舟测试")
        with patch.object(resumed, "_probe", return_value=INFO.copy()), patch.object(resumed, "_verify"):
            self.assertEqual(resumed.recover(), [target])
            self.assertEqual(resumed.recover(), [])
        self.assertEqual(list(self.output.iterdir()), [target])
        self.assertEqual(json.loads((group / ".broadcast.json").read_text(encoding="utf-8"))["state"], "complete")

    def test_real_mac_process_boundary_rejects_windows_without_spawning(self):
        with patch.object(media.sys, "platform", "win32"), patch.object(media, "_managed_run") as run:
            with self.assertRaisesRegex(MediaError, "Mac"):
                media._run(["ffmpeg", "-version"], 1)
        run.assert_not_called()

    def test_recorder_collects_verified_parts_and_corrects_saved_duration(self):
        self.library.new_recorder()
        clip = self.library.group / "part_00000.mp4"
        clip.write_bytes(b"verified")
        recorder = self.library._make_recorder()
        recorder._recorded_us = 99_000_000
        with patch.object(media, "_require_macos"), patch.object(media.MediaRecorder, "finalize", return_value=[clip]), patch.object(
                media, "probe_file", return_value=INFO.copy()), patch.object(media, "verify_file"):
            self.assertEqual(recorder.finalize(), [])
        self.assertEqual(self.library.parts, [clip])
        self.assertEqual(recorder.recorded_seconds, 12)

    def test_declared_audio_video_tracks_cannot_replace_actual_decoded_frames(self):
        audio_only = b"#format: frame checksums\n1, 0, 0, 1024, 4096, abcdef\n"
        with patch.object(media, "_run", return_value=subprocess.CompletedProcess([], 0, audio_only)):
            with self.assertRaisesRegex(MediaError, "画面或声音"):
                media.verify_file(Path("ffmpeg"), self.root / "candidate.mp4")
        both = audio_only + b"0, 0, 0, 1, 43200, abcdef\n"
        with patch.object(media, "_run", return_value=subprocess.CompletedProcess([], 0, both)):
            media.verify_file(Path("ffmpeg"), self.root / "candidate.mp4")

    def test_probe_rejects_audio_only_and_nonfinite_duration(self):
        video = {"codec_type": "video", "codec_name": "h264", "width": 720, "height": 1280}
        audio = {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2}
        for data in ({"streams": [audio], "format": {"duration": "12"}},
                     {"streams": [video, audio], "format": {"duration": "NaN"}}):
            with patch.object(media, "_run", return_value=subprocess.CompletedProcess([], 0, json.dumps(data).encode())):
                with self.assertRaises(MediaError):
                    media.probe_file(Path("ffprobe"), self.root / "candidate.mp4")

    def test_matching_headers_use_lossless_merge_and_keep_inputs_until_publish(self):
        paths = [self.root / "one.mp4", self.root / "two.mp4"]
        for path in paths:
            path.write_bytes(b"original")
        target = self.root / "whole.mp4"
        with patch.object(media, "_copy_concat") as concatenate, patch.object(media, "_normalize") as normalize, patch.object(
                media, "probe_file", return_value=dict(INFO, duration=24)), patch.object(media, "verify_file"):
            media.merge_clips(Path("ffmpeg"), Path("ffprobe"), paths, target, [INFO.copy(), INFO.copy()])
        concatenate.assert_called_once()
        normalize.assert_not_called()
        self.assertTrue(all(path.exists() for path in paths))

    def test_resolution_change_normalizes_private_copies_to_one_canvas(self):
        paths = [self.root / "one.mp4", self.root / "two.mp4"]
        for path in paths:
            path.write_bytes(b"original")
        small = dict(INFO, width=240, height=426, codec_signature="different")
        target = self.root / "whole.mp4"

        def normalize(_ffmpeg, _ffprobe, source, temporary, info, width, height):
            self.assertEqual((width, height), (720, 1280))
            temporary.write_bytes(b"normalized")

        with patch.object(media, "_copy_concat") as concatenate, patch.object(media, "_normalize", side_effect=normalize) as convert, patch.object(
                media, "probe_file", return_value=dict(INFO, duration=24)), patch.object(media, "verify_file"):
            media.merge_clips(Path("ffmpeg"), Path("ffprobe"), paths, target, [INFO.copy(), small])
        self.assertEqual(convert.call_count, 2)
        concatenate.assert_called_once()
        self.assertTrue(all(path.exists() for path in paths))
        self.assertFalse(list(self.root.glob(".normalized_*.mp4")))

    def test_concat_manifest_escapes_apostrophes_and_rejects_newline_paths(self):
        target = self.root / "parts.ffconcat"
        media._concat_list([self.root / "主播's clip.mp4"], target)
        self.assertIn("主播'\\''s clip.mp4", target.read_text(encoding="utf-8"))
        with self.assertRaises(MediaError):
            media._concat_list([self.root / "bad\nname.mp4"], target)


if __name__ == "__main__":
    unittest.main()
