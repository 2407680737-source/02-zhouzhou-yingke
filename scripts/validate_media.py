r"""Real local media integration; no Douyin connection or credentials needed.

Run: .venv\Scripts\python.exe scripts\validate_media.py
Creates a synthetic vertical 480x854 video with a 440 Hz tone, serves it over
throttled local HTTP, exercises safe stop and crash recovery, and decodes MP4s.
"""
from __future__ import annotations

import argparse
import ctypes
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from recorder_app.media import MediaRecorder, probe_media, recover_recordings


def run(command, timeout=60):
    result = subprocess.run([str(value) for value in command], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        # This script uses synthetic URLs and has no personal credentials.
        raise RuntimeError(result.stderr.decode(errors="replace")[-2000:])
    return result


def alive(pid):
    if os.name == "nt":
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def wait_for(predicate, seconds, message):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.25)
    raise AssertionError(message)


def verify_outputs(ffmpeg, ffprobe, outputs):
    assert outputs, "No playable MP4 produced"
    results = []
    for output in outputs:
        info = probe_media(ffprobe, output)
        assert (info["width"], info["height"]) == (480, 854), info
        assert info["audio_codec"] == "aac", info
        # Full decode catches a valid container with unusable media payload.
        run([ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-i", output,
             "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], timeout=30)
        volume = run([ffmpeg, "-hide_banner", "-i", output, "-vn", "-af", "volumedetect", "-f", "null", "-"], 30)
        text = volume.stderr.decode(errors="replace")
        assert "max_volume:" in text and "max_volume: -inf" not in text, text
        results.append({"file": str(output.relative_to(ROOT)), **info, "full_decode": True, "audible_tone": True})
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ffmpeg", type=Path, default=ROOT / "vendor/ffmpeg/ffmpeg.exe")
    parser.add_argument("--ffprobe", type=Path, default=ROOT / "vendor/ffmpeg/ffprobe.exe")
    parser.add_argument("--output", type=Path, default=ROOT / ".validation/media")
    parser.add_argument("--video-codec", choices=["libopenh264", "mpeg4"], default="libopenh264")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    # Independent runs retain their own evidence instead of deleting old files.
    work = args.output / time.strftime("run_%Y%m%d_%H%M%S")
    work.mkdir()
    fixture = work / "synthetic_vertical_audio.ts"
    video_options = ["-b:v", "700k"] if args.video_codec == "libopenh264" else ["-q:v", "7"]
    run([args.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=480x854:rate=15", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
         "-t", "20", "-c:v", args.video_codec, *video_options, "-g", "15", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "64k", "-f", "mpegts", fixture])
    content = fixture.read_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Cookie") != "EXAMPLE_TEST_VALUE":
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/MP2T")
            self.end_headers()
            started = time.monotonic()
            try:
                for offset in range(0, len(content), 1316):
                    self.wfile.write(content[offset:offset + 1316])
                    self.wfile.flush()
                    delay = started + (offset + 1316) / len(content) * 20 - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
            except (ConnectionError, OSError):
                pass

        def log_message(self, *unused):
            pass

    server = http.server.ThreadingHTTPServer(("localhost", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    source_url = f"http://localhost:{server.server_port}/live.ts?token=EXAMPLE_TEST_VALUE"
    source = SimpleNamespace(url=source_url, headers={"Cookie": "EXAMPLE_TEST_VALUE"}, width=480, height=854, quality="local")
    report = {"fixture": f"480x854 portrait {args.video_codec} video + AAC 440 Hz tone", "network": "throttled localhost HTTP"}
    try:
        normal = MediaRecorder(args.ffmpeg, args.ffprobe, work / "normal", segment_seconds=3, min_free_bytes=0)
        normal.start(source, "正常停止验证")
        ffmpeg_pid = normal._process.pid
        wait_for(lambda: any(path.stat().st_size > 64 * 1024 for path in normal.session_dir.glob("part_*.ts")),
                 15, "Recorder did not write actual stream bytes")
        time.sleep(5)
        started_stop = time.monotonic()
        normal.stop()
        stop_seconds = time.monotonic() - started_stop
        outputs = normal.finalize()
        assert not alive(ffmpeg_pid), "FFmpeg remained after safe stop"
        assert not normal.last_error, normal.last_error
        assert normal.recorded_seconds > 5, normal.recorded_seconds
        assert stop_seconds < 25, stop_seconds
        assert not list(normal.session_dir.glob("*.ts")), "Verified TS should be replaced by MP4"
        report["safe_stop"] = {"elapsed_seconds": round(stop_seconds, 2), "orphan_process": False,
                               "reported_recorded_seconds": round(normal.recorded_seconds, 3),
                               "outputs": verify_outputs(args.ffmpeg, args.ffprobe, outputs)}

        # Terminate the Python app process without calling stop/finalize. Windows
        # Job Object must terminate its FFmpeg child and release the session lock.
        ready = work / "crash_ready.json"
        child_code = """
import json, sys, time
from pathlib import Path
from types import SimpleNamespace
from recorder_app.media import MediaRecorder
ffmpeg, ffprobe, output, ready, url = sys.argv[1:]
r = MediaRecorder(Path(ffmpeg), Path(ffprobe), Path(output), segment_seconds=3, min_free_bytes=0)
r.start(SimpleNamespace(url=url, headers={'Cookie':'EXAMPLE_TEST_VALUE'}, width=480, height=854, quality='local'), '异常退出验证')
Path(ready).write_text(json.dumps({'pid':r._process.pid, 'session':str(r.session_dir)}))
time.sleep(120)
"""
        child = subprocess.Popen([sys.executable, "-c", child_code, str(args.ffmpeg), str(args.ffprobe),
                                  str(work / "crash"), str(ready), source_url], cwd=ROOT,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            wait_for(ready.is_file, 20, "Crash fixture child did not start")
            state = json.loads(ready.read_text())
            session = Path(state["session"])
            wait_for(lambda: any(path.stat().st_size > 64 * 1024 for path in session.glob("part_*.ts")),
                     15, "Crash fixture did not write stream bytes")
            time.sleep(4)
            child.kill()
            child.wait(timeout=10)
            wait_for(lambda: not alive(state["pid"]), 10, "FFmpeg orphan remained after app termination")
            assert list(session.glob("*.ts")), "Crash did not leave recoverable TS"
            recovered = recover_recordings(args.ffmpeg, args.ffprobe, work / "crash")
            report["abnormal_exit"] = {"orphan_process": False,
                                       "retained_original_ts": [path.name for path in session.glob("*.ts")],
                                       "recovered_outputs": verify_outputs(args.ffmpeg, args.ffprobe, recovered)}
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            child.stderr.close()

        for manifest in work.rglob(".session.json"):
            assert "EXAMPLE_TEST_VALUE" not in manifest.read_text(encoding="utf-8"), "Credential persisted in metadata"
        report["credentials_persisted"] = False
        report["passed"] = True
        destination = work / "validation_report.json"
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"passed": True, "report": str(destination)}, ensure_ascii=False))
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
