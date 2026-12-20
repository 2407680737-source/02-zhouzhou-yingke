"""Eight concurrent real FFmpeg recorders over loopback; no platform request."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from recorder_app.platforms import LiveInfo, StreamSource
from recorder_app.runtime import tool_paths
from scripts.verify_recording_output import verify
from studio_app.settings import Channel, Settings
from studio_app.core import Studio


def main():
    work = ROOT / ".validation" / ("studio-eight-" + time.strftime("%Y%m%d_%H%M%S"))
    work.mkdir(parents=True)
    ffmpeg, ffprobe, _ = tool_paths()
    source = ROOT / ".validation/whole_recording_sample/input_over_ten_minutes.mp4"
    transport = work / "fixture.ts"
    subprocess.run([str(ffmpeg), "-v", "error", "-nostdin", "-i", str(source), "-c", "copy",
                    "-f", "mpegts", str(transport)], check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/MP2T")
            self.send_header("Content-Length", str(transport.stat().st_size))
            self.end_headers()
            try:
                with transport.open("rb") as stream:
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
            return LiveInfo(True, "本机音视频验收", sources=[StreamSource(url, 480, 854)])
    settings = Settings(str(work / "recordings"), [Channel(f"通道 {i+1}", f"https://live.platform.example.invalid/localtest{i}") for i in range(8)])
    studio = Studio(settings, work / "settings", provider_factory=Provider, selector=lambda sources: sources[0])
    concurrent = 0
    isolated_stop = False
    try:
        for channel in settings.channels:
            studio.start(channel.id)
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            rows = studio.snapshot()
            processes = [m.recorder._process for m in studio.monitors.values() if m.recorder is not None]
            concurrent = max(concurrent, sum(p is not None and p.poll() is None for p in processes))
            if len(rows) == 8 and all(row["seconds"] > 2 for row in rows) and concurrent == 8:
                break
            time.sleep(.2)
        time.sleep(2)
        studio.stop(settings.channels[0].id)
        deadline = time.monotonic() + 20
        while studio.active(settings.channels[0].id) and time.monotonic() < deadline:
            studio.snapshot()
            time.sleep(.2)
        isolated_stop = all(studio.monitors[c.id].recorder is not None and
                            studio.monitors[c.id].recorder.is_running() for c in settings.channels[1:])
    finally:
        for channel in settings.channels:
            studio.stop(channel.id)
        deadline = time.monotonic() + 40
        while not studio.all_stopped() and time.monotonic() < deadline:
            studio.snapshot()
            time.sleep(.2)
        server.shutdown()
        server.server_close()
    acceptance = [verify(studio.output_for(channel), ffmpeg, ffprobe, 60) for channel in settings.channels]
    report = {"passed": concurrent == 8 and isolated_stop and studio.all_stopped() and
                         all(result["passed"] and len(result["files"]) == 1 for result in acceptance),
              "network_scope": "loopback_only", "real_ffmpeg_processes_concurrent": concurrent,
              "stopping_one_keeps_other_seven_recording": isolated_stop,
              "all_workers_stopped": studio.all_stopped(), "channels": acceptance}
    (work / "validation_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "report": str(work / "validation_report.json"),
                      "concurrent": concurrent, "independent_stop": isolated_stop,
                      "validated_files": sum(len(r["files"]) for r in acceptance)}, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
