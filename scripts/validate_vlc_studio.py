"""Eight independent signed libVLC workers, full AV decode and whole-file check."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = Path(sys.argv[sys.argv.index("--app-root") + 1]).resolve() if "--app-root" in sys.argv else ROOT
sys.path.insert(0, str(APP_ROOT))
from recorder_app.platforms import LiveInfo, StreamSource
from studio_app.core import Studio
from studio_app.settings import Channel, Settings
from studio_app.vlc_media import VlcRecorder, probe, run_worker, vlc_directory


def verify(path, directory):
    try:
        metadata = probe(directory, path)
        decoded = run_worker(directory, {"mode": "verify", "input": str(path), "timeout": 90}, 95)
        passed = (decoded["decoded_video_frames"] > 0 and decoded["decoded_audio_seconds"] > 0
                  and decoded["decoded_audio_seconds"] >= metadata["duration"] - 1.5
                  and decoded["rms_db"] > -65 and decoded["video_gaps_over_half_second"] == 0
                  and decoded["nonincreasing_video_timestamps"] == 0)
        return {"file": str(path), "passed": passed, "metadata": metadata, "full_decode": decoded}
    except Exception:
        return {"file": str(path), "passed": False, "error": "verification_failed"}


def main():
    work = ROOT / ".validation" / ("vlc-studio-" + time.strftime("%Y%m%d_%H%M%S"))
    work.mkdir(parents=True)
    fixture = ROOT / ".validation/studio-eight-sample/fixture.ts"
    directory = vlc_directory()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/MP2T")
            self.send_header("Content-Length", str(fixture.stat().st_size))
            self.end_headers()
            try:
                with fixture.open("rb") as stream:
                    while block := stream.read(16384):
                        self.wfile.write(block)
                        self.wfile.flush()
                        time.sleep(.12)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
    server = ThreadingHTTPServer(("localhost", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://localhost:{server.server_port}/fixture.ts"
    class Provider:
        def probe(self, _):
            return LiveInfo(True, "签名组件验收", sources=[StreamSource(url, 480, 854)])
    settings = Settings(str(work / "recordings"), [Channel(f"通道 {i+1}", f"https://live.platform.example.invalid/local{i}") for i in range(8)])
    studio = Studio(settings, work / "settings", provider_factory=Provider, selector=lambda rows: rows[0])
    concurrent, isolated = 0, False
    try:
        for channel in settings.channels:
            studio.start(channel.id)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            rows = studio.snapshot()
            concurrent = max(concurrent, sum(m.recorder is not None and m.recorder.is_running() for m in studio.monitors.values()))
            if concurrent == 8 and all(row["seconds"] > 5 for row in rows):
                break
            time.sleep(.2)
        before = {c.id: studio.monitors[c.id].recorded_seconds for c in settings.channels[1:]}
        studio.stop(settings.channels[0].id)
        deadline = time.monotonic() + 30
        while studio.active(settings.channels[0].id) and time.monotonic() < deadline:
            studio.snapshot()
            time.sleep(.2)
        time.sleep(2)
        isolated = all(studio.monitors[c.id].recorder is not None and studio.monitors[c.id].recorder.is_running()
                       and studio.monitors[c.id].recorded_seconds > before[c.id] for c in settings.channels[1:])
    finally:
        for channel in settings.channels:
            studio.stop(channel.id)
        deadline = time.monotonic() + 50
        while not studio.all_stopped() and time.monotonic() < deadline:
            studio.snapshot()
            time.sleep(.2)
        server.shutdown()
        server.server_close()
    paths = [p for p in (work / "recordings").rglob("*.mp4") if ".舟舟映刻工作文件" not in p.parts and not p.name.startswith(".")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda path: verify(path, directory), paths))
    long_recorder = VlcRecorder(directory, work / "long-recording")
    long_recorder.start(StreamSource(fixture.resolve().as_uri(), 480, 854), "超过十分钟整场录制")
    deadline = time.monotonic() + 35
    while long_recorder.is_running() and time.monotonic() < deadline:
        time.sleep(.1)
    long_paths = long_recorder.finalize()
    long_result = verify(long_paths[0], directory) if len(long_paths) == 1 else {"passed": False}
    long_passed = (long_result["passed"] and long_result["metadata"]["duration"] > 650
                   and len(list(long_recorder.session_dir.glob("part_*.mp4"))) == 1
                   and not list(long_recorder.session_dir.glob("part_*.ts")))
    report = {"passed": concurrent == 8 and isolated and studio.all_stopped() and len(paths) == 8
                          and all(row["passed"] for row in results) and long_passed,
              "network_scope": "loopback_only", "signed_libvlc_workers_concurrent": concurrent,
              "stopping_one_keeps_other_seven_recording": isolated, "all_workers_stopped": studio.all_stopped(),
              "channels": results, "whole_file_over_ten_minutes": long_result,
              "whole_file_passed": long_passed}
    (work / "validation_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "report": str(work / "validation_report.json"),
                      "concurrent": concurrent, "independent_stop": isolated, "files": len(paths),
                      "long_passed": long_passed}, ensure_ascii=True), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
