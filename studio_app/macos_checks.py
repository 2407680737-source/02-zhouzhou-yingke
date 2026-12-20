"""Credential-free checks run by the shipped Mac itself, never by Windows."""
import json
from pathlib import Path
import platform
import subprocess
import sys

from recorder_app.runtime import tool_paths
from . import VERSION


def run_checks(destination: Path):
    report = {"application_version": VERSION, "platform": sys.platform, "machine": platform.machine(),
              "macos": platform.mac_ver()[0], "python": platform.python_version(), "checks": {}, "passed": False}
    if sys.platform == "darwin":
        ffmpeg, ffprobe, node = tool_paths()
        for name, command in (("ffmpeg", [str(ffmpeg), "-hide_banner", "-protocols"]),
                              ("ffprobe", [str(ffprobe), "-version"]), ("node", [str(node), "--version"])):
            try:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
                output = result.stdout.decode("utf-8", "replace")
                check = {"started": result.returncode == 0}
                if name == "ffmpeg":
                    inputs = output.split("Input:")[-1].split("Output:")[0].split()
                    check["network_protocols"] = {value: value in inputs for value in ("http", "https", "tls", "tcp")}
                    check["passed"] = check["started"] and all(check["network_protocols"].values())
                else:
                    check["passed"] = check["started"]
                report["checks"][name] = check
            except Exception as error:
                report["checks"][name] = {"passed": False, "error_type": type(error).__name__}
        report["passed"] = platform.machine() == "arm64" and all(c["passed"] for c in report["checks"].values())
    else:
        report["reason"] = "This check requires the Apple-silicon Mac runtime."
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
