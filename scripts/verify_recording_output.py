r"""Read-only validation of actual GUI recording output; no recording/network.

Example:
  python scripts/verify_recording_output.py "fixtures/recordings" \
    --ffmpeg vendor/ffmpeg/ffmpeg.exe --ffprobe vendor/ffmpeg/ffprobe.exe

Only JSON containing local paths, fixed failure codes, AV metadata and numeric
volume measurements is printed. Recording files are never written or repaired.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import statistics
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from recorder_app.media import MediaError, _WindowsJob, probe_media


def frame_timing(ffprobe: Path, path: Path, timeout: int) -> dict:
    """Read decoded presentation times; codec FPS labels alone are insufficient."""
    command = [str(ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe",
               "-select_streams", "v:0", "-show_frames", "-show_entries",
               "frame=best_effort_timestamp_time:stream=r_frame_rate,avg_frame_rate,time_base",
               "-of", "json", str(path)]
    job, process = _WindowsJob(), None
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        job.attach(process)
        try:
            stdout, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"error_code": "frame_timing_timeout"}
        if process.returncode:
            return {"error_code": "frame_timing_probe_failed"}
        raw = json.loads(stdout)
        frames = raw.get("frames", [])
        timestamps = []
        for frame in frames:
            try:
                value = float(frame["best_effort_timestamp_time"])
                if math.isfinite(value):
                    timestamps.append(value)
            except (KeyError, TypeError, ValueError):
                continue
        if len(timestamps) < 2:
            return {"frame_count": len(frames), "error_code": "frame_timestamps_insufficient"}
        intervals = [b - a for a, b in zip(timestamps, timestamps[1:])]
        positive = sorted(value for value in intervals if value > 0)
        span = timestamps[-1] - timestamps[0]
        if not positive or span <= 0:
            return {"frame_count": len(frames), "error_code": "frame_timestamps_invalid"}
        p95_index = (len(positive) - 1) * 0.95
        lower, upper = math.floor(p95_index), math.ceil(p95_index)
        p95 = positive[lower] + (positive[upper] - positive[lower]) * (p95_index - lower)
        gaps = [{"at_relative_seconds": round(timestamps[index] - timestamps[0], 6),
                 "gap_seconds": round(value, 6)}
                for index, value in enumerate(intervals) if value > 0.5]
        stream = next(iter(raw.get("streams", [])), {})
        return {"error_code": "", "frame_count": len(frames), "timestamp_count": len(timestamps),
                "measured_fps": round((len(timestamps) - 1) / span, 4),
                "timestamp_span_seconds": round(span, 6),
                "codec_declared_fps": stream.get("r_frame_rate", ""),
                "container_average_fps": stream.get("avg_frame_rate", ""),
                "median_interval_ms": round(statistics.median(positive) * 1000, 4),
                "p95_interval_ms": round(p95 * 1000, 4),
                "max_interval_ms": round(max(positive) * 1000, 4),
                "nonincreasing_timestamp_count": sum(value <= 0 for value in intervals),
                "gaps_gt_0_5s_count": len(gaps),
                "gaps_gt_1s_count": sum(value > 1 for value in intervals),
                "long_gap_examples": gaps[:10]}
    except Exception:
        return {"error_code": "frame_timing_unavailable"}
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                try:
                    process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            if process.stdout:
                process.stdout.close()
        job.close()


def decode_and_volume(ffmpeg: Path, path: Path, timeout: int) -> dict:
    command = [str(ffmpeg), "-hide_banner", "-nostdin", "-nostats", "-xerror",
               "-protocol_whitelist", "file,pipe", "-i", str(path),
               "-map", "0:v:0", "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"]
    job = _WindowsJob()
    process = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        job.attach(process)
        try:
            _, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"full_decode": False, "error_code": "full_decode_timeout"}
        if process.returncode:
            return {"full_decode": False, "error_code": "full_decode_failed"}
        text = stderr.decode("utf-8", errors="replace")
        measurements = {}
        for key, label in (("audio_rms_dbfs", "mean_volume"), ("audio_peak_dbfs", "max_volume")):
            matches = re.findall(r"\b" + label + r":\s*(-?inf|[-+]?\d+(?:\.\d+)?)\s*dB", text)
            if not matches:
                return {"full_decode": True, "error_code": "volume_measurement_missing"}
            value = float(matches[-1])
            measurements[key] = round(value, 3) if math.isfinite(value) else None
        rms, peak = measurements["audio_rms_dbfs"], measurements["audio_peak_dbfs"]
        audible = rms is not None and peak is not None and (rms > -65 or peak > -45)
        return {"full_decode": True, **measurements, "audible_signal_detected": audible,
                "error_code": "" if audible else "audio_silent_or_near_silent"}
    except Exception:
        return {"full_decode": False, "error_code": "decoder_unavailable"}
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                try:
                    process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            if process.stderr:
                process.stderr.close()
        job.close()


def verify(directory: Path, ffmpeg: Path, ffprobe: Path, timeout: int) -> dict:
    if str(directory).startswith(("\\\\", "//")):
        return {"passed": False, "error_code": "local_directory_required", "files": []}
    if not directory.is_dir():
        return {"passed": False, "error_code": "directory_missing", "files": []}
    if not ffmpeg.is_file() or not ffprobe.is_file():
        return {"passed": False, "error_code": "media_components_missing", "files": []}
    directory, ffmpeg, ffprobe = directory.resolve(), ffmpeg.resolve(), ffprobe.resolve()
    paths = sorted(path for path in directory.rglob("part*.mp4")
                   if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(directory))
    if not paths:
        return {"directory": str(directory), "passed": False, "error_code": "no_mp4_files", "files": []}
    files = []
    for path in paths:
        result = {"file": str(path), "passed": False, "error_code": ""}
        try:
            # probe_media requires positive dimensions, duration, sample rate and
            # channels, so a merely announced but empty AAC track is rejected.
            metadata = probe_media(ffprobe, path)
            result["metadata"] = metadata
            result["target_480p_met"] = min(metadata["width"], metadata["height"]) >= 480
            result.update(decode_and_volume(ffmpeg, path, timeout))
            if not result["target_480p_met"] and not result["error_code"]:
                result["error_code"] = "resolution_below_480"
            result["av_passed"] = result["target_480p_met"] and not result["error_code"]
            timing = frame_timing(ffprobe, path, timeout)
            result["frame_timing"] = timing
            result["timing_check_passed"] = (not timing.get("error_code")
                                              and timing.get("gaps_gt_0_5s_count") == 0
                                              and timing.get("nonincreasing_timestamp_count") == 0)
            if not result["timing_check_passed"] and not result["error_code"]:
                result["error_code"] = timing.get("error_code") or "long_or_invalid_frame_intervals"
            result["passed"] = result["av_passed"] and result["timing_check_passed"]
        except MediaError:
            result["error_code"] = "av_metadata_invalid"
        except Exception:
            result["error_code"] = "file_validation_failed"
        files.append(result)
    return {"directory": str(directory), "passed": all(item["passed"] for item in files),
            "error_code": "" if all(item["passed"] for item in files) else "recording_validation_failed",
            "files": files}


def main() -> int:
    parser = argparse.ArgumentParser(description="只读验收 GUI 产生的本地 MP4，不联网、不录制、不改文件")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--ffmpeg", type=Path, required=True)
    parser.add_argument("--ffprobe", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=300, help="每个文件的整段解码超时秒数")
    args = parser.parse_args()
    try:
        report = (verify(args.directory, args.ffmpeg, args.ffprobe, args.timeout)
                  if 10 <= args.timeout <= 1800 else
                  {"passed": False, "error_code": "timeout_out_of_range", "files": []})
    except BaseException:
        report = {"passed": False, "error_code": "validation_failed", "files": []}
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
