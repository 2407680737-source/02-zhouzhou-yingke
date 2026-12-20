"""Offline integration check: more than ten minutes still yields one MP4."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from recorder_app.media import MediaRecorder, probe_media
from recorder_app.platforms import StreamSource
from scripts.verify_recording_output import verify


def main() -> int:
    work = ROOT / ".validation" / "whole_recording_sample"
    work.mkdir(parents=True, exist_ok=True)
    tools = ROOT / "dist" / "抖音直播录制-便携测试版" / "vendor" / "ffmpeg"
    ffmpeg, ffprobe = tools / "ffmpeg.exe", tools / "ffprobe.exe"
    # Generate eleven minutes of continuous local media, avoiding concatenated
    # sample boundaries and touching no user recordings or live URLs.
    assembled = work / "input_over_ten_minutes.mp4"
    prepared = subprocess.run([
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=480x854:rate=5",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "660",
        "-c:v", "libopenh264", "-b:v", "180k", "-g", "10", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-shortest", str(assembled),
    ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if prepared.returncode:
        raise RuntimeError("Local sample preparation failed")
    input_info = probe_media(ffprobe, assembled)
    recorder = MediaRecorder(ffmpeg, ffprobe, work / "recordings", segment_seconds=0)
    directory = recorder.start(StreamSource(str(assembled), 480, 854), "整场保存验证")
    try:
        deadline = time.monotonic() + 60
        while recorder.is_running() and time.monotonic() < deadline:
            time.sleep(0.1)
        if recorder.is_running():
            raise RuntimeError("Offline recording exceeded its test deadline")
        temporary_count = len(list(directory.glob("part_*.ts")))
        outputs = recorder.finalize()
    finally:
        recorder.stop()
    acceptance = verify(directory, ffmpeg, ffprobe, 300)
    duration = acceptance.get("files", [{}])[0].get("metadata", {}).get("duration", 0)
    report = {"passed": bool(acceptance["passed"] and temporary_count == 1 and len(outputs) == 1
                              and duration > 600 and abs(duration - input_info["duration"]) < 2),
              "network_used": False, "input_kind": "synthetic_h264_aac_11_minutes",
              "mode": "single_file", "input_duration": input_info["duration"],
              "temporary_ts_count": temporary_count, "final_mp4_count": len(outputs),
              "acceptance": acceptance}
    (work / "validation_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
