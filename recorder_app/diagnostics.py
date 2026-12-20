"""Strictly local frozen-component validation; never makes network requests."""
from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import time


def _component_worker(connection) -> None:
    checks = {"worker_spawn": True, "streamget_import": False,
              "douyin_signing": False, "node_execution": False, "js_assets": False}
    try:
        from recorder_app.runtime import setup_runtime, tool_paths
        setup_runtime()
        import streamget
        from streamget import DouyinLiveStream
        from streamget.platforms.douyin.ab_sign import ab_sign
        checks["streamget_import"] = callable(DouyinLiveStream)
        signature = ab_sign("aid=6383&test=offline", "Mozilla/5.0 OfflineComponentTest")
        checks["douyin_signing"] = isinstance(signature, str) and len(signature) > 20
        script_directory = Path(streamget.__file__).resolve().parent / "js"
        checks["js_assets"] = (script_directory / "x-bogus.js").is_file()
        node = tool_paths()[2]
        result = subprocess.run([str(node), "-e", "console.log(1 + 2)"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=6, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        checks["node_execution"] = result.returncode == 0 and result.stdout.strip() == b"3"
    except BaseException as error:
        checks["error_type"] = type(error).__name__
    finally:
        try:
            connection.send(checks)
        finally:
            connection.close()


def run_component_test(report_path: Path) -> bool:
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=_component_worker, args=(child,), daemon=True)
    result = {"worker_spawn": False, "streamget_import": False,
              "douyin_signing": False, "node_execution": False, "js_assets": False}
    started = time.monotonic()
    try:
        process.start()
        child.close()
        if parent.poll(12):
            received = parent.recv()
            if isinstance(received, dict):
                result.update(received)
        else:
            result["error_type"] = "TimeoutError"
    except Exception as error:
        result["error_type"] = type(error).__name__
    finally:
        parent.close()
        child.close()
        if process.pid:
            process.join(0.1)
            if process.is_alive():
                process.terminate()
                process.join(1)
            process.close()
    success = all(result.get(key) is True for key in
                  ("worker_spawn", "streamget_import", "douyin_signing", "node_execution", "js_assets"))
    result["ok"] = success
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return success
