"""Windows media engine using unmodified, signed VideoLAN libraries."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import replace

from recorder_app.media import (APP_MARKER, MediaError, _SessionLock, _WindowsJob,
                                _safe_name, _write_manifest)
from recorder_app.runtime import project_root

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def vlc_directory() -> Path:
    base = project_root()
    packaged = base / "vendor/vlc"
    return packaged if (packaged / "libvlc.dll").is_file() else base / "build/vlc-official/vlc-3.0.24"


def available(directory: Path) -> bool:
    return all((directory / name).is_file() for name in (
        "libvlc.dll", "libvlccore.dll", "vlc.exe", "plugins/plugins.dat", "plugins/stream_out/libstream_out_standard_plugin.dll",
        "plugins/mux/libmux_mp4_plugin.dll", "plugins/mux/libmux_ts_plugin.dll"))


def _spawn(directory: Path):
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    job = _WindowsJob()
    try:
        process = subprocess.Popen([str(python), "-E", "-s", "-B", "-m", "studio_app.vlc_worker",
                                    "--vlc-dir", str(directory.resolve())], cwd=project_root(),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   creationflags=NO_WINDOW)
        job.attach(process)
        return process, job
    except Exception:
        if "process" in locals():
            process.kill()
            process.wait(timeout=5)
        job.close()
        raise


def run_worker(directory: Path, request: dict, timeout=35) -> dict:
    process, job = _spawn(directory)
    try:
        output, _ = process.communicate((json.dumps(request, ensure_ascii=True) + "\n").encode(), timeout=timeout)
        rows = [json.loads(line) for line in output.splitlines() if line.startswith(b"{")]
        results = [row["result"] for row in rows if "result" in row]
        if process.returncode or not results:
            raise MediaError("媒体组件未能完成处理，原始录制文件已保留。")
        return results[-1]
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5)
        raise MediaError("整理录像超时，原始录制文件已保留，下次开启会重试。") from None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        job.close()


def probe(directory: Path, path: Path) -> dict:
    if path.suffix.lower() == ".mp4":
        from .timebase import verify_timeline
        verify_timeline(path)
    info = run_worker(directory, {"mode": "probe", "input": str(path)}, 25)
    if not all(info.get(key, 0) > 0 for key in ("width", "height", "audio_sample_rate", "audio_channels", "duration")):
        raise MediaError("录像的画面或声音信息不完整，原始录制文件已保留。")
    return info


def select_source(directory: Path, sources):
    from recorder_app.platforms import choose_source, ProbeError
    from recorder_app.selection import _rank
    adequate = [s for s in sources if s.width and s.height and min(s.width, s.height) >= 480]
    if adequate:
        return choose_source(adequate)
    measured = [s for s in sources if s.width and s.height]
    unknown = sorted([s for s in sources if not (s.width and s.height)], key=_rank)
    for source in unknown[:4]:
        try:
            info = run_worker(directory, {"mode": "inspect", "input": source.url, "headers": source.headers, "timeout": 8}, 11)
            candidate = replace(source, width=info["width"], height=info["height"])
            measured.append(candidate)
            if min(candidate.width, candidate.height) >= 480:
                return candidate
        except (MediaError, OSError, KeyError):
            continue
    if measured:
        return choose_source(measured)
    raise ProbeError("尚未确认直播源同时包含可用画面和声音，稍后重试。")


def finalize_session(directory: Path, folder: Path, metadata: dict, part_name="part_00000.ts") -> list[Path]:
    if not re.fullmatch(r"part_\d{5}\.ts", part_name):
        raise MediaError("恢复文件名无效，已跳过。")
    source = folder / part_name
    target = source.with_suffix(".mp4")
    temporary = folder / ("." + source.stem + ".tmp.mp4")
    if not source.exists() or source.stat().st_size == 0:
        metadata["state"] = "complete" if target.is_file() else "no_media"
        _write_manifest(folder, metadata)
        return [target] if target.is_file() else []
    if target.exists():
        # Never overwrite a recording, including after an interrupted recovery.
        probe(directory, target)
        return [target]
    from .transport import prepare_transport
    ready = folder / ".video-ready.ts"
    try:
        normalized = prepare_transport(source, ready)
    except ValueError:
        raise MediaError("尚未录到可独立解码的完整视频帧，原始内容已保留；不会把只有声音的临时文件当作录像。") from None
    metadata["video_start"] = normalized
    run_worker(directory, {"mode": "remux", "input": str(ready), "output": str(temporary), "timeout": 295}, 300)
    info = probe(directory, temporary)
    recorded = max(0, metadata.get("recorded_seconds", 0) - normalized["leading_seconds_skipped"])
    if recorded > 10 and abs(info["duration"] - recorded) > max(3, recorded * .02):
        raise MediaError("MP4 时长未通过检查，原始录制文件已保留。")
    tail = run_worker(directory, {"mode": "verify", "input": str(temporary),
                                  "start_seconds": max(0, info["duration"] - 5), "timeout": 25}, 30)
    if tail.get("decoded_video_frames", 0) < 1 or tail.get("decoded_audio_samples", 0) < 1:
        raise MediaError("MP4 末尾的画面或声音未通过检查，原始录制文件已保留。")
    info["tail_decode_passed"] = True
    temporary.replace(target)
    metadata.setdefault("parts", {})[target.name] = info
    metadata.update(state="complete", actual_resolution=[info["width"], info["height"]],
                    actual_audio_codec=info["audio_codec"],
                    finalized_at=datetime.now(timezone.utc).isoformat())
    _write_manifest(folder, metadata)
    if not metadata.get("preserve_original"):
        source.unlink()
    ready.unlink(missing_ok=True)
    return [target]


class VlcRecorder:
    def __init__(self, directory: Path, output_dir: Path, min_free_bytes=512 * 1024 * 1024, on_finalized=None):
        self.directory, self.output_dir = Path(directory), Path(output_dir)
        self.min_free_bytes = min_free_bytes
        self.session_dir = None
        self.metadata = {}
        self.last_error = ""
        self.fatal_error = False
        self._process = self._job = self._lock = None
        self._threads = []
        self._seconds = 0.0
        self._raw_seconds = 0.0
        self._has_video_frame = False
        self._leading_seconds = 0.0
        self._last_progress = time.monotonic()
        self._stop_event = threading.Event()
        self._stop_lock = threading.RLock()
        self._stopping = False
        self.on_finalized = on_finalized

    @property
    def recorded_seconds(self):
        return self._seconds

    @property
    def actual_resolution(self):
        return self.metadata.get("actual_resolution")

    def start(self, source, anchor_name):
        if self._lock or self.is_running():
            raise MediaError("当前录制尚未收尾。")
        if not available(self.directory):
            raise MediaError("缺少签名媒体组件，请重新安装舟舟映刻后重试。")
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(self.output_dir).free < self.min_free_bytes:
                raise MediaError("保存磁盘剩余空间不足 512 MB，已暂停开始录制。")
            self.session_dir = self.output_dir / f"录制_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}"
            self.session_dir.mkdir()
            self._lock = _SessionLock(self.session_dir)
            self.metadata = {"app": APP_MARKER, "schema": 1, "engine": "libvlc", "state": "recording",
                             "anchor": _safe_name(anchor_name), "created_at": datetime.now(timezone.utc).isoformat(),
                             "output_mode": "single_file", "segment_seconds": 0, "parts": {},
                             "selected_resolution": [source.width, source.height], "quality": source.quality[:80]}
            _write_manifest(self.session_dir, self.metadata)
            self._process, self._job = _spawn(self.directory)
            request = {"mode": "record", "input": source.url, "headers": source.headers,
                       "output": str(self.session_dir / "part_00000.ts")}
            self._process.stdin.write((json.dumps(request, ensure_ascii=True) + "\n").encode())
            self._process.stdin.flush()
            self._threads = [threading.Thread(target=self._read, daemon=True, name="vlc-progress"),
                             threading.Thread(target=self._watch, daemon=True, name="vlc-watchdog")]
            for thread in self._threads:
                thread.start()
            return self.session_dir
        except (MediaError, OSError) as exc:
            self.last_error = str(exc) if isinstance(exc, MediaError) else "无法启动签名媒体组件，请检查完整的软件包。"
            if isinstance(exc, OSError) and getattr(exc, "winerror", None) in {4551, 577}:
                self.last_error = "Windows 应用程序控制拦截了媒体组件，请使用受系统信任的正式组件。"
            self.stop()
            raise MediaError(self.last_error) from None

    def _read(self):
        try:
            for line in self._process.stdout:
                row = json.loads(line)
                current = max(0, row.get("milliseconds", 0)) / 1000
                self._raw_seconds = max(self._raw_seconds, current)
                if self._has_video_frame and current - self._leading_seconds > self._seconds:
                    self._seconds = max(0, current - self._leading_seconds)
                    self._last_progress = time.monotonic()
                info = row.get("media", {})
                if info.get("width") and info.get("height"):
                    self.metadata["actual_resolution"] = [info["width"], info["height"]]
                if info.get("audio_channels"):
                    self.metadata["actual_audio_codec"] = info.get("audio_codec", "")
                if row.get("error"):
                    if row["error"] in {"component_blocked", "component_unavailable"}:
                        self.fatal_error = True
                        self.last_error = ("Windows 应用程序控制拦截了媒体组件，请使用受系统信任的正式组件。"
                                           if row["error"] == "component_blocked" else
                                           "录制组件未能加载，请重新安装舟舟映刻后再开启。")
                    else:
                        self.last_error = "媒体连接未能完成，已保留当前录制并等待重新连接。"
        except (ValueError, OSError):
            pass

    def _watch(self):
        while not self._stop_event.wait(2):
            if not self._has_video_frame and self.session_dir:
                from .transport import first_keyframe
                try:
                    value = first_keyframe(self.session_dir / "part_00000.ts")
                    if value is not None:
                        self._has_video_frame = True
                        self._leading_seconds = value[2]
                        self._seconds = max(0, self._raw_seconds - self._leading_seconds)
                        self._last_progress = time.monotonic()
                except OSError:
                    pass
            if self.check():
                break

    def is_running(self):
        return self._process is not None and self._process.poll() is None

    def check(self):
        if self.is_running():
            try:
                if shutil.disk_usage(self.output_dir).free < self.min_free_bytes:
                    self.last_error = "保存磁盘空间不足，已停止录制并保留已有内容。"
                elif time.monotonic() - self._last_progress > 75:
                    self.last_error = "直播流超过 75 秒没有新内容，已保存当前内容并等待重新连接。"
            except OSError:
                self.last_error = "保存磁盘暂时不可用，已停止录制并保留已有内容。"
            if self.last_error:
                self.stop()
        elif self._process and self._process.returncode and not self._stopping:
            self.last_error = self.last_error or "媒体连接已中断，已有录制内容已保留。"
        return self.last_error or None

    def stop(self):
        self._stop_event.set()
        with self._stop_lock:
            self._stopping = True
            if self.is_running():
                try:
                    self._process.stdin.write(b"q\n")
                    self._process.stdin.flush()
                    self._process.wait(timeout=12)
                except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
                    self._process.kill()
                    self._process.wait(timeout=5)
            if self._job:
                self._job.close()
                self._job = None
            # The watchdog can be waiting for this same lock: do not join it.
            for thread in self._threads[:1]:
                if thread is not threading.current_thread():
                    thread.join(timeout=2)
            if self._process:
                for stream in (self._process.stdin, self._process.stdout):
                    if stream and not stream.closed:
                        stream.close()

    def finalize(self):
        self.stop()
        if self.session_dir is None:
            return []
        try:
            self.metadata["recorded_seconds"] = self._raw_seconds
            if self.last_error:
                self.metadata["recording_warning"] = self.last_error
            outputs = finalize_session(self.directory, self.session_dir, self.metadata)
            if outputs:
                self._seconds = self.metadata.get("parts", {}).get(outputs[0].name, {}).get("duration", self._seconds)
            if self.on_finalized:
                self.on_finalized(outputs)
                return []
            return outputs
        except (MediaError, OSError) as exc:
            self.last_error = str(exc) if isinstance(exc, MediaError) else "录像整理未完成，原始文件已保留。"
            self.metadata["state"] = "needs_recovery"
            _write_manifest(self.session_dir, self.metadata)
            return []
        finally:
            if self._lock:
                self._lock.close()
                self._lock = None


def recover_recordings(directory: Path, output: Path):
    recovered = []
    if not output.is_dir():
        return recovered
    for folder in sorted(output.iterdir()):
        manifest = folder / ".session.json"
        lock = None
        try:
            if not folder.is_dir() or not manifest.is_file() or manifest.stat().st_size > 1024 * 1024:
                continue
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if data.get("app") != APP_MARKER or data.get("engine") != "libvlc" or data.get("schema") != 1:
                continue
            if not (folder / "part_00000.ts").is_file():
                continue
            lock = _SessionLock(folder)
            recovered.extend(finalize_session(directory, folder, data))
        except (MediaError, OSError, ValueError, TypeError):
            continue
        finally:
            if lock:
                lock.close()
    return recovered
