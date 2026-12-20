import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from recorder_app.platforms import ProbeError, StreamSource
from recorder_app.selection import select_recording_source


def source(quality, width=0, height=0):
    return StreamSource("https://cdn.example.test/" + quality + "?token=private_example", width, height, quality=quality)


def probe_result(width=480, height=854, audio=True):
    streams = [{"codec_type": "video", "width": width, "height": height, "bit_rate": "800000"}]
    if audio:
        streams.append({"codec_type": "audio", "sample_rate": "48000", "channels": 2})
    return subprocess.CompletedProcess([], 0, json.dumps({"streams": streams}).encode())


class SelectionTests(unittest.TestCase):
    @patch("recorder_app.selection.subprocess.run")
    def test_known_adequate_needs_no_extra_probe(self, run):
        picked = select_recording_source(Path("ffprobe.exe"), [source("origin", 1080, 1920), source("sd", 480, 854)])
        self.assertEqual(picked.quality, "sd")
        run.assert_not_called()

    @patch("recorder_app.selection.subprocess.run", return_value=probe_result(480, 846))
    def test_unfiltered_live_shape_prefers_standard_flv_before_hls(self, run):
        # Real API ordering: SDK HLS precedes fallback FLV maps.
        hls = [StreamSource("https://cdn.example.test/" + q + ".m3u8", quality=q)
               for q in ("origin", "sd", "md", "ao", "hd", "ld")]
        flv = [StreamSource("https://cdn.example.test/" + q + ".flv", quality=q)
               for q in ("FULL_HD1", "HD1", "SD1", "SD2")]
        picked = select_recording_source(Path("ffprobe.exe"), [*hls, *flv])
        self.assertEqual(picked.quality, "SD1")
        self.assertTrue(picked.url.endswith(".flv"))
        self.assertEqual((picked.width, picked.height), (480, 846))
        self.assertEqual(run.call_count, 1)

    @patch("recorder_app.selection.subprocess.run", side_effect=[subprocess.TimeoutExpired([],8), probe_result()])
    def test_same_quality_hls_fallback_if_flv_transport_fails(self, run):
        hls = StreamSource("https://cdn.example.test/sd.m3u8", quality="sd")
        flv = StreamSource("https://cdn.example.test/sd.flv", quality="SD1")
        picked = select_recording_source(Path("ffprobe.exe"), [hls, flv])
        self.assertIsNot(picked, flv)
        self.assertTrue(picked.url.endswith(".m3u8"))
        self.assertEqual(run.call_count, 2)

    @patch("recorder_app.selection.subprocess.run", side_effect=[probe_result(360,640), probe_result(720,1280)])
    def test_measured_low_flv_skips_same_quality_hls_and_tries_high(self, run):
        sources = [StreamSource("https://cdn.example.test/sd.m3u8", quality="sd"),
                   StreamSource("https://cdn.example.test/sd.flv", quality="SD1"),
                   StreamSource("https://cdn.example.test/hd.flv", quality="HD1")]
        picked = select_recording_source(Path("ffprobe.exe"), sources)
        self.assertEqual(picked.quality, "HD1")
        self.assertEqual(run.call_count, 2)

    @patch("recorder_app.selection.subprocess.run", return_value=probe_result())
    def test_unknown_standard_measured_before_original(self, run):
        picked = select_recording_source(Path("ffprobe.exe"), [source("origin"), source("hd"), source("sd")])
        self.assertEqual((picked.quality, picked.width, picked.height), ("sd", 480, 854))
        self.assertEqual(run.call_count, 1)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 8)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)

    @patch("recorder_app.selection.subprocess.run", side_effect=[probe_result(360, 640), probe_result(720, 1280)])
    def test_hd_tried_when_standard_below_target(self, run):
        picked = select_recording_source(Path("ffprobe.exe"), [source("origin"), source("hd"), source("sd")])
        self.assertEqual((picked.quality, picked.width), ("hd", 720))
        self.assertEqual(run.call_count, 2)

    @patch("recorder_app.selection.subprocess.run", side_effect=subprocess.TimeoutExpired(["private"], 8))
    def test_timeouts_never_expose_command_or_invent_pixels(self, run):
        picked = select_recording_source(Path("ffprobe.exe"), [source("origin"), source("hd"), source("sd"), source("ld")])
        self.assertEqual((picked.quality, picked.width), ("sd", 0))
        self.assertEqual(run.call_count, 4)

    @patch("recorder_app.selection.subprocess.run", side_effect=[probe_result(audio=False), probe_result(720, 1280)])
    def test_confirmed_silent_source_skipped(self, run):
        picked = select_recording_source(Path("ffprobe.exe"), [source("sd"), source("hd")])
        self.assertEqual(picked.quality, "hd")

    @patch("recorder_app.selection.subprocess.run", return_value=probe_result(audio=False))
    def test_all_confirmed_silent_sources_fail_safely(self, run):
        with self.assertRaisesRegex(ProbeError, "声音") as caught:
            select_recording_source(Path("ffprobe.exe"), [source("sd")])
        self.assertNotIn("private", str(caught.exception))

    @patch("recorder_app.selection.subprocess.run")
    def test_announced_aac_without_initialized_parameters_is_skipped(self, run):
        empty_audio = probe_result()
        data = json.loads(empty_audio.stdout)
        data["streams"][1]["sample_rate"] = "0"
        data["streams"][1]["channels"] = 0
        empty_audio.stdout = json.dumps(data).encode()
        run.side_effect = [empty_audio, probe_result(720, 1280)]
        picked = select_recording_source(Path("ffprobe.exe"), [source("sd"), source("hd")])
        self.assertEqual(picked.quality, "hd")

    @patch("recorder_app.selection.subprocess.run", side_effect=[probe_result(240, 426), probe_result(360, 640)])
    def test_only_below_target_sources_keep_real_dimensions(self, run):
        picked = select_recording_source(Path("ffprobe.exe"), [source("sd"), source("hd")])
        self.assertEqual((picked.width, picked.height), (360, 640))

    @patch("recorder_app.selection.subprocess.run")
    def test_invalid_header_rejected_before_subprocess(self, run):
        candidate = source("sd")
        candidate.headers = {"X-Test": "value\r\nCookie: private_example"}
        with self.assertRaises(ProbeError):
            select_recording_source(Path("ffprobe.exe"), [candidate])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
