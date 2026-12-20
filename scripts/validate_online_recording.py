"""One explicitly scoped public-share AV check, without personal app settings.

The share is supplied at execution time and never written to reports. This
diagnostic accepts only the public inputs explicitly approved for this test. It does
not load user configuration, browser state, user Cookie, or recording folders.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from recorder_app.media import MediaRecorder, _WindowsJob, probe_media
from recorder_app.platforms import DouyinProvider, ProbeError
from recorder_app.selection import select_recording_source

_APPROVED_INPUTS = {
    "EXAMPLE_SHARE_SHA256": "public_share",
    "EXAMPLE_ROOM_SHA256": "public_live_room",
}
_MEDIA_DOMAIN_SUFFIXES = (".media.example.invalid",)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ValidationFailure(Exception):
    pass


def source_allowed(source) -> bool:
    try:
        parsed = urlsplit(source.url)
        host = parsed.hostname or ""
        return (parsed.scheme in {"http", "https"} and not parsed.username and not parsed.password
                and parsed.port in {None, 80, 443}
                and any(host.endswith(suffix) for suffix in _MEDIA_DOMAIN_SUFFIXES)
                and not any(str(name).lower() == "cookie" for name in source.headers))
    except (ValueError, TypeError):
        return False


def transport_diagnostic(source) -> dict:
    """One bounded same-source Range request; persist metadata, never content."""
    import httpx
    diagnostic = {"method": "GET", "range_request": True, "trust_env": True,
                  "proxy_environment_keys_present": [key for key in os.environ if "proxy" in key.lower()]}
    started = time.monotonic()
    try:
        headers = dict(source.headers)
        headers["Range"] = "bytes=0-65535"
        with httpx.Client(timeout=httpx.Timeout(10, connect=5), verify=True, trust_env=True,
                          follow_redirects=False) as client:
            with client.stream("GET", source.url, headers=headers) as response:
                diagnostic["http_status"] = response.status_code
                content_type = response.headers.get("content-type", "").split(";", 1)[0]
                diagnostic["content_type"] = content_type if re.fullmatch(r"[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+", content_type) else "unknown"
                total, prefix = 0, b""
                for chunk in response.iter_bytes():
                    if not prefix:
                        prefix = chunk[:3]
                    total += len(chunk)
                    if total >= 65536:
                        break
                diagnostic["sampled_bytes"] = min(total, 65536)
                diagnostic["flv_header_detected"] = prefix == b"FLV"
    except Exception as exc:
        allowed = {"ConnectTimeout", "ReadTimeout", "ConnectError", "ReadError", "RemoteProtocolError", "ProxyError"}
        kind = type(exc).__name__
        diagnostic["failure_kind"] = kind if kind in allowed else "NetworkError"
    diagnostic["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return diagnostic


def decode_and_measure_audio(ffmpeg: Path, path: Path) -> dict:
    """Decode every recorded packet and extract only numeric RMS/peak metadata."""
    command = [str(ffmpeg), "-hide_banner", "-nostdin", "-xerror", "-i", str(path),
               "-map", "0:v:0", "-map", "0:a:0", "-af", "astats=metadata=0:reset=0",
               "-f", "null", "-"]
    job = _WindowsJob()
    process = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
        job.attach(process)
        try:
            _, output = process.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=10)
            raise ValidationFailure("decode_timeout") from None
        if process.returncode:
            raise ValidationFailure("full_decode_failed")
        text = output.decode("utf-8", errors="replace")
        rms = re.findall(r"RMS level dB:\s*(-?inf|[-+]?\d+(?:\.\d+)?)", text)
        peaks = re.findall(r"Peak level dB:\s*(-?inf|[-+]?\d+(?:\.\d+)?)", text)
        if not rms or not peaks:
            raise ValidationFailure("audio_measurement_missing")
        rms_db, peak_db = float(rms[-1]), float(peaks[-1])
        audible = (math.isfinite(rms_db) and math.isfinite(peak_db)
                   and (rms_db > -65 or peak_db > -45))
        return {"full_decode": True, "audio_rms_dbfs": round(rms_db, 3) if math.isfinite(rms_db) else None,
                "audio_peak_dbfs": round(peak_db, 3) if math.isfinite(peak_db) else None,
                "audible_signal_detected": audible}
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="已明确授权的单条公开直播分享短时音视频验证")
    parser.add_argument("--share", required=True)
    parser.add_argument("--seconds", type=int, default=120, choices=range(30, 181))
    parser.add_argument("--prefer-flv", action="store_true", help="只选择本场返回的允许域名 FLV 源")
    parser.add_argument("--diagnose-only", action="store_true", help="仅做同源限量传输诊断，不录制")
    args = parser.parse_args(argv)
    # This diagnostic is intentionally narrower than the normal application's
    # link input. No fallback URL or retry route is attempted after a failure.
    input_kind = _APPROVED_INPUTS.get(hashlib.sha256(args.share.encode("utf-8")).hexdigest())
    if not input_kind:
        print("validation_stopped=share_outside_approved_scope")
        return 2
    ffmpeg = ROOT / "vendor" / "ffmpeg" / "ffmpeg.exe"
    ffprobe = ROOT / "vendor" / "ffmpeg" / "ffprobe.exe"
    node = ROOT / "vendor" / "node" / "node.exe"
    run = ROOT / ".validation" / "online" / datetime.now().strftime("run_%Y%m%d_%H%M%S")
    run.mkdir(parents=True)
    report = {"test_kind": "explicitly_authorized_public_share_short_recording",
              "approved_input_kind": input_kind,
              "started_at": datetime.now(timezone.utc).isoformat(), "requested_seconds": args.seconds,
              "user_cookie_used": False, "browser_credentials_read": False, "user_config_read": False,
              "automatic_retry_or_alternate_route": False, "outputs": [], "passed": False}
    stage, recorder = "platform_probe", None
    try:
        if not all(path.is_file() for path in (ffmpeg, ffprobe, node)):
            raise ValidationFailure("local_components_missing")
        print("stage=public_platform_probe", flush=True)
        info = DouyinProvider(cookie="", node_path=str(node)).probe(args.share)
        report["platform_live"] = info.is_live
        report["available_source_count"] = len(info.sources)
        if not info.is_live:
            raise ValidationFailure("broadcaster_not_live")
        allowed = [source for source in info.sources if source_allowed(source)]
        if args.prefer_flv:
            allowed = [source for source in allowed if urlsplit(source.url).path.lower().endswith(".flv")]
            report["explicit_source_preference"] = "flv"
        if not allowed:
            raise ValidationFailure("no_media_source_within_fixed_allowlist")
        stage = "source_measurement"
        source = select_recording_source(ffprobe, allowed)
        quality = str(source.quality)
        quality = quality if re.fullmatch(r"[A-Za-z0-9_ -]{1,40}", quality) else "unknown"
        source = replace(source, quality=quality)
        parsed_source = urlsplit(source.url)
        report["selected_source"] = {"quality": quality, "width": source.width, "height": source.height,
                                     "bitrate": source.bitrate, "scheme": parsed_source.scheme,
                                     "host": parsed_source.hostname,
                                     "format": "flv" if parsed_source.path.lower().endswith(".flv") else "hls_or_other"}
        report["transport_diagnostic"] = transport_diagnostic(source)
        print(json.dumps({"stage": "source_transport", "selected_source": report["selected_source"],
                          "transport": report["transport_diagnostic"]}, ensure_ascii=False), flush=True)
        status = report["transport_diagnostic"].get("http_status")
        if status in {401, 403, 429, 451}:
            raise ValidationFailure("source_access_restriction")
        if args.diagnose_only:
            report["passed"] = status in {200, 206}
            report["diagnostic_only"] = True
            return 0 if report["passed"] else 1
        stage = "recording"
        recorder = MediaRecorder(ffmpeg, ffprobe, run / "recordings", segment_seconds=60)
        recorder.start(source, "公开直播验证")
        started = time.monotonic()
        next_update = 30
        while recorder.recorded_seconds < args.seconds:
            if recorder.check():
                report["recording_failure_reason"] = recorder.last_error
                raise ValidationFailure("recording_interrupted")
            if not recorder.is_running():
                raise ValidationFailure("source_ended_before_test_duration")
            elapsed = time.monotonic() - started
            if elapsed > args.seconds + 75:
                raise ValidationFailure("recording_wall_time_bound_exceeded")
            if elapsed >= next_update:
                print(f"stage=recording elapsed_seconds={int(elapsed)} recorded_seconds={recorder.recorded_seconds:.1f}", flush=True)
                next_update += 30
            time.sleep(1)
        stop_started = time.monotonic()
        recorder.stop()
        report["safe_stop_seconds"] = round(time.monotonic() - stop_started, 3)
        report["recorded_seconds"] = round(recorder.recorded_seconds, 3)
        stage = "finalization"
        outputs = recorder.finalize()
        if not outputs or recorder.last_error:
            raise ValidationFailure("finalization_incomplete")
        stage = "media_verification"
        for path in outputs:
            metadata = probe_media(ffprobe, path)
            measured = decode_and_measure_audio(ffmpeg, path)
            report["outputs"].append({"file": str(path), "file_bytes": path.stat().st_size,
                                      **metadata, **measured})
        enough = recorder.recorded_seconds >= max(20, args.seconds - 15)
        has_sound = any(item["audible_signal_detected"] for item in report["outputs"])
        report["duration_check_passed"] = enough
        report["audible_signal_detected"] = has_sound
        report["minimum_short_side"] = min(min(item["width"], item["height"]) for item in report["outputs"])
        report["target_480p_met"] = report["minimum_short_side"] >= 480
        report["upscaled"] = False
        report["passed"] = enough and has_sound and all(item["full_decode"] for item in report["outputs"])
        report["failure_code"] = "" if report["passed"] else "insufficient_duration_or_silent_broadcast"
    except ValidationFailure as exc:
        report["failure_code"] = str(exc)  # Only fixed codes created in this file.
        report["failure_stage"] = stage
    except ProbeError:
        report["failure_code"] = "platform_or_source_probe_failed"
        report["failure_stage"] = stage
    except BaseException:
        # Raw third-party exceptions/tracebacks can contain stream URLs, signed
        # queries or request headers; none are printed or persisted.
        report["failure_code"] = "bounded_validation_failed"
        report["failure_stage"] = stage
    finally:
        if recorder is not None:
            try:
                recorder.stop()
                if not report["outputs"]:
                    # Preserve useful media even when this acceptance check fails.
                    report["preserved_files"] = [str(path) for path in recorder.finalize()]
            except BaseException:
                report["cleanup_warning"] = "media_preserved_for_next_start_recovery"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        target = run / "validation_report.json"
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        print(json.dumps({"passed": report["passed"], "report": str(target),
                          "failure_code": report.get("failure_code", "")}, ensure_ascii=False), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
