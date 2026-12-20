"""Crash-tolerant FFmpeg recording, with no stream URLs or credentials on disk.

The monitor owns source refresh/retry decisions. Each MediaRecorder owns one
FFmpeg process and one session directory. TS parts survive an interrupted process;
verified MP4 files replace them only after a successful, atomic remux.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit


APP_MARKER = "douyin-tray-recorder"
_PART_RE = re.compile(r"^part_\d{5}\.ts$")
_PROBE_TIMEOUT = 25
_REMUX_TIMEOUT = 300
_STALL_SECONDS = 75
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class MediaError(RuntimeError):
    """A user-safe error. Never include raw FFmpeg stderr in this exception."""


def _safe_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value)).strip(" .")
    cleaned = cleaned[:60] or "主播"
    if cleaned.split(".")[0].upper() in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        cleaned = "_" + cleaned
    return cleaned


def _write_manifest(directory: Path, metadata: dict[str, Any]) -> None:
    target = directory / ".session.json"
    temporary = directory / ".session.json.tmp"
    temporary.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


class _SessionLock:
    """An OS lock releases automatically if the application is killed."""

    def __init__(self, directory: Path):
        self._file = (directory / ".active.lock").open("a+b")
        try:
            self._file.seek(0, os.SEEK_END)
            if self._file.tell() == 0:
                self._file.write(b"1")
                self._file.flush()
            self._file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            self._file.close()
            raise MediaError("这场录制仍由另一个程序使用，已跳过恢复。") from None

    def close(self) -> None:
        if not self._file.closed:
            try:
                self._file.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
            finally:
                self._file.close()


class _WindowsJob:
    """Windows kills all managed FFmpeg children if this app exits abnormally."""

    def __init__(self) -> None:
        self._handle = None
        if os.name != "nt":
            return
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        self._kernel = kernel
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise MediaError("Windows 无法创建录制进程保护，请重启软件后重试。")
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise MediaError("Windows 无法启用录制进程保护，请重启软件后重试。")

    def attach(self, process: subprocess.Popen) -> None:
        if self._handle and not self._kernel.AssignProcessToJobObject(self._handle, int(process._handle)):
            raise MediaError("Windows 无法保护录制子进程，本次录制未启动，请重启软件后重试。")

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


def _managed_run(command: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Bounded helper processes; neither command nor stderr is logged."""
    job = _WindowsJob()
    process = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        job.attach(process)
        try:
            stdout, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=10)
            raise MediaError("整理录制文件超时；原始 TS 分段已保留，下次启动会再次尝试。") from None
        return subprocess.CompletedProcess(command, process.returncode, stdout, b"")
    except (FileNotFoundError, PermissionError, OSError):
        raise MediaError("无法运行 FFmpeg 组件，请检查软件文件是否完整、保存位置是否可写。") from None
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        job.close()


def probe_media(ffprobe: Path, path: Path) -> dict[str, Any]:
    result = _managed_run([
        str(ffprobe), "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,codec_name,width,height,sample_rate,channels", "-of", "json", str(path),
    ], _PROBE_TIMEOUT)
    if result.returncode != 0:
        raise MediaError("分段尚不能读取；已保留原始 TS 文件以便恢复。")
    try:
        data = json.loads(result.stdout)
        streams = data.get("streams", [])
        video = next(stream for stream in streams if stream.get("codec_type") == "video")
        audio = next(stream for stream in streams if stream.get("codec_type") == "audio")
        duration = float(data.get("format", {}).get("duration", 0))
        width, height = int(video.get("width", 0)), int(video.get("height", 0))
        sample_rate, channels = int(audio.get("sample_rate", 0)), int(audio.get("channels", 0))
        if duration <= 0 or width <= 0 or height <= 0 or sample_rate <= 0 or channels <= 0:
            raise ValueError
        return {"width": width, "height": height, "duration": round(duration, 3),
                "video_codec": video.get("codec_name", ""),
                "audio_codec": audio.get("codec_name", ""), "audio_sample_rate": sample_rate,
                "audio_channels": channels}
    except (ValueError, TypeError, KeyError, StopIteration):
        raise MediaError("分段缺少可确认的画面或声音，原始 TS 文件已保留。") from None


def _finalize_parts(ffmpeg: Path, ffprobe: Path, directory: Path,
                    metadata: dict[str, Any], *,
                    output_verifier: Callable[[Path], None] | None = None) -> tuple[list[Path], str]:
    outputs: list[Path] = []
    failures: list[str] = []
    part_metadata = metadata.setdefault("parts", {})
    retained = set(metadata.get("retained_originals", []))
    for source in sorted(directory.glob("part_*.ts")):
        if not _PART_RE.fullmatch(source.name):
            continue
        target = source.with_suffix(".mp4")
        temporary = source.with_name("." + source.stem + ".mp4.tmp")
        if source.name in retained and target.exists() and target.name in part_metadata and output_verifier is None:
            outputs.append(target)
            continue
        try:
            source_info = probe_media(ffprobe, source)
            if not target.exists():
                # Retain a safety margin during the temporary duplicate on disk.
                needed = source.stat().st_size + 16 * 1024 * 1024
                if shutil.disk_usage(directory).free < needed:
                    raise MediaError("磁盘剩余空间不足，无法整理 MP4；原始 TS 文件已保留。")
                command = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                           "-fflags", "+genpts+discardcorrupt", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0",
                           "-c", "copy", "-avoid_negative_ts", "make_zero"]
                if source_info["video_codec"] == "hevc":
                    command += ["-tag:v", "hvc1"]
                # Faststart is deliberately omitted: avoiding a second in-place
                # rewrite makes interrupted finalization safer and faster.
                command += ["-f", "mp4", str(temporary)]
                result = _managed_run(command, _REMUX_TIMEOUT)
                if result.returncode != 0:
                    output_info = _repair_part(ffmpeg, ffprobe, source, temporary, source_info)
                    retained.add(source.name)
                else:
                    output_info = probe_media(ffprobe, temporary)
                # A muxer can succeed despite losing almost all media after a
                # damaged packet. Do not discard the recoverable source then.
                if output_info["duration"] + 2 < source_info["duration"] * 0.9:
                    raise MediaError("整理后的时长异常，已保留原始 TS 文件以便恢复。")
                try:
                    _verify_tail(ffmpeg, temporary)
                    if output_verifier:
                        output_verifier(temporary)
                except MediaError:
                    # A forced termination can leave one incomplete final
                    # compressed frame. Salvage the valid prefix, retaining the
                    # TS original even after the shortened MP4 is verified.
                    trim = min(1.0, source_info["duration"] / 2)
                    salvage_command = command[:-1] + ["-t", str(source_info["duration"] - trim), str(temporary)]
                    salvage = _managed_run(salvage_command, _REMUX_TIMEOUT)
                    if salvage.returncode:
                        raise MediaError("异常片段暂时无法修复，原始 TS 文件已保留。")
                    output_info = probe_media(ffprobe, temporary)
                    _verify_tail(ffmpeg, temporary)
                    if output_verifier:
                        output_verifier(temporary)
                    output_info["trimmed_tail_seconds"] = round(max(0, source_info["duration"] - output_info["duration"]), 3)
                    retained.add(source.name)
                temporary.replace(target)
            else:
                output_info = probe_media(ffprobe, target)
                if output_info["duration"] + 2 < source_info["duration"] * 0.9:
                    raise MediaError("已有 MP4 的时长异常，原始 TS 文件已保留。")
                _verify_tail(ffmpeg, target)
                if output_verifier:
                    output_verifier(target)
            if metadata.get("preserve_original") or source_info["duration"] - output_info["duration"] > 0.25:
                retained.add(source.name)
            if source.name in retained:
                output_info["original_ts_retained"] = True
            part_metadata[target.name] = output_info
            metadata["retained_originals"] = sorted(retained)
            metadata["actual_resolution"] = [output_info["width"], output_info["height"]]
            _write_manifest(directory, metadata)
            # Only a fully probed, atomically installed MP4 can replace its TS.
            if source.name not in retained:
                source.unlink()
            outputs.append(target)
        except (MediaError, OSError) as exc:
            failures.append(str(exc) if isinstance(exc, MediaError) else "无法写入录制目录；原始文件已保留。")
    # Completed MP4 files from an earlier pass are still returned, without
    # reprobing/reopening every file in a long session.
    for target in sorted(directory.glob("part_*.mp4")):
        if re.fullmatch(r"part_\d{5}\.mp4", target.name) and target not in outputs:
            if target.name in part_metadata:
                outputs.append(target)
    ts_files = [path for path in directory.glob("part_*.ts") if _PART_RE.fullmatch(path.name)]
    pending = sorted(path.name for path in ts_files
                     if path.name not in retained or path.with_suffix(".mp4") not in outputs)
    no_media = not outputs and not ts_files
    empty_warning = "本次连接没有收到可保存的音视频，未生成录制文件。" if no_media else ""
    repaired = any(info.get("audio_reencoded") for info in part_metadata.values() if isinstance(info, dict))
    retained_warning = ("损坏分段已修复为 MP4，TS 原件保留在同一目录。" if repaired
                        else "异常片段末尾已修整，TS 原件保留在同一目录。") if retained else ""
    error = failures[0] if failures else empty_warning
    metadata.update({"state": "needs_recovery" if pending else "no_media" if no_media else "complete_with_originals" if retained else "complete",
                     "pending_parts": pending,
                     "warning": empty_warning or retained_warning,
                     "output_files": sorted(path.name for path in outputs), "error": failures[0] if failures else "",
                     "updated_at": datetime.now(timezone.utc).isoformat()})
    _write_manifest(directory, metadata)
    return sorted(outputs), error


def _verify_full(ffmpeg: Path, path: Path) -> None:
    result = _managed_run([
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
        "-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-",
    ], _REMUX_TIMEOUT)
    if result.returncode:
        raise MediaError("修复后的分段尚不能完整播放，原始 TS 文件已保留。")


def _repair_part(ffmpeg: Path, ffprobe: Path, source: Path, temporary: Path,
                 source_info: dict[str, Any]) -> dict[str, Any]:
    """Repair malformed packets only after lossless remux has failed.

    Try native AAC while retaining video first. Decode/re-encode damaged video
    only when necessary. Every repaired part must decode in full, and its TS is
    always retained. All mutations concern this app's temporary output file.
    """
    duration = max(0.1, float(source_info["duration"]))
    bitrate = max(300_000, min(1_600_000, int(source.stat().st_size * 8 / duration * 0.95)))
    required = int(duration * (bitrate + 128_000) / 8 * 1.3) + 16 * 1024 * 1024
    if shutil.disk_usage(source.parent).free < required:
        raise MediaError("磁盘空间不足以修复损坏分段，原始 TS 文件已保留。")
    for encode_video in (False, True):
        command = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err", "-i", str(source),
                   "-map", "0:v:0", "-map", "0:a:0"]
        if encode_video:
            encoder = "h264_videotoolbox" if sys.platform == "darwin" else "libopenh264"
            command += ["-c:v", encoder, "-b:v", str(bitrate), "-maxrate", str(int(bitrate * 1.15)),
                        "-bufsize", str(bitrate * 2), "-g", "50", "-pix_fmt", "yuv420p", "-fps_mode", "vfr"]
        else:
            command += ["-c:v", "copy"]
            if source_info.get("video_codec") == "hevc":
                command += ["-tag:v", "hvc1"]
        command += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
                    "-af", "aresample=async=1:first_pts=0", "-avoid_negative_ts", "make_zero",
                    "-f", "mp4", str(temporary)]
        try:
            result = _managed_run(command, _REMUX_TIMEOUT)
            if result.returncode:
                continue
            info = probe_media(ffprobe, temporary)
            if info["duration"] + 2 < duration * 0.9:
                continue
            _verify_full(ffmpeg, temporary)
            info.update({"audio_reencoded": True, "video_reencoded": encode_video,
                         "original_ts_retained": True})
            return info
        except MediaError:
            continue
    raise MediaError("损坏分段暂时无法修复为可播放 MP4，原始 TS 文件已保留。")


def _verify_tail(ffmpeg: Path, path: Path) -> None:
    # A crash may truncate the last PES packet. Probe alone cannot notice a
    # damaged final frame, so decode the last seconds before discarding TS.
    result = _managed_run([
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
        "-sseof", "-5", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0",
        "-f", "null", "-",
    ], _PROBE_TIMEOUT)
    if result.returncode:
        raise MediaError("分段末尾尚有损坏数据，已保留原始 TS 文件以便恢复。")


class MediaRecorder:
    """Record one selected source; call check() periodically from the monitor.

    The stream object supplies ``url`` and ``headers``. Optional ``width``,
    ``height`` and ``quality`` describe the selected source, not promised output.
    ``actual_resolution`` is set only after inspecting a recorded media part.
    """

    def __init__(self, ffmpeg: Path, ffprobe: Path, output_dir: Path,
                 segment_seconds: int = 0, min_free_bytes: int = 512 * 1024 * 1024,
                 output_verifier: Callable[[Path], None] | None = None):
        self.ffmpeg = Path(ffmpeg)
        self.ffprobe = Path(ffprobe)
        self.output_dir = Path(output_dir)
        # Zero records a continuous TS until the stream ends or the user stops.
        # The recoverable TS is finalized as one MP4 without a duration limit.
        self.segment_seconds = max(0, int(segment_seconds))
        self.min_free_bytes = max(0, int(min_free_bytes))
        self.output_verifier = output_verifier
        self.session_dir: Path | None = None
        self.last_error = ""
        self.metadata: dict[str, Any] = {}
        self._process: subprocess.Popen | None = None
        self._job: _WindowsJob | None = None
        self._lock: _SessionLock | None = None
        self._threads: list[threading.Thread] = []
        self._last_progress = time.monotonic()
        self._progress_value = -1
        self._recorded_us = 0
        self._previous_out_us: int | None = None
        self._stopping = False
        self._stderr_error = ""
        self._stop_event = threading.Event()
        self._stop_lock = threading.RLock()

    @property
    def actual_resolution(self) -> tuple[int, int] | None:
        value = self.metadata.get("actual_resolution")
        return tuple(value) if value else None

    @property
    def recorded_seconds(self) -> float:
        """Media output time, not wall time spent waiting for a connection."""
        return self._recorded_us / 1_000_000

    def _command(self, source: Any) -> list[str]:
        command = [str(self.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostats", "-y",
                   "-progress", "pipe:1", "-stats_period", "2"]
        url = str(source.url)
        if urlsplit(url).scheme.lower() in {"http", "https"}:
            command += ["-rw_timeout", "20000000", "-reconnect", "1", "-reconnect_streamed", "1",
                        "-reconnect_delay_max", "5", "-reconnect_on_network_error", "1",
                        "-reconnect_on_http_error", "5xx"]
            headers = getattr(source, "headers", {}) or {}
            header_lines = []
            for name, value in headers.items():
                if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", str(name)) or any(
                    char in str(value) for char in "\r\n\x00"
                ):
                    raise MediaError("直播源请求头格式无效，请重新解析主播链接。")
                header_lines.append(f"{name}: {value}\r\n")
            if header_lines:
                command += ["-headers", "".join(header_lines)]
        command += ["-fflags", "+genpts", "-i", url, "-map", "0:v:0", "-map", "0:a:0", "-c", "copy"]
        if self.segment_seconds:
            command += ["-f", "segment", "-segment_time", str(self.segment_seconds), "-reset_timestamps", "1",
                        "-segment_format", "mpegts", str(self.session_dir / "part_%05d.ts")]
        else:
            command += ["-f", "mpegts", str(self.session_dir / "part_00000.ts")]
        return command

    def start(self, source: Any, anchor_name: str) -> Path:
        if self.is_running() or self._lock is not None:
            raise MediaError("当前录制尚未收尾，请勿重复启动。")
        if not self.ffmpeg.is_file() or not self.ffprobe.is_file():
            raise MediaError("缺少 FFmpeg 录制组件，请使用完整的软件文件夹。")
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(self.output_dir).free < self.min_free_bytes:
                raise MediaError("保存磁盘剩余空间不足 512 MB，已暂停开始录制。")
            name = f"{_safe_name(anchor_name)}_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}"
            self.session_dir = self.output_dir / name
            self.session_dir.mkdir()
            self._lock = _SessionLock(self.session_dir)
            self.last_error = ""
            self._stderr_error = ""
            self._stopping = False
            self._stop_event.clear()
            self._last_progress = time.monotonic()
            self._progress_value = -1
            self._recorded_us = 0
            self._previous_out_us = None
            self.metadata = {"app": APP_MARKER, "schema": 1, "state": "recording",
                             "anchor": _safe_name(anchor_name), "created_at": datetime.now(timezone.utc).isoformat(),
                             "segment_seconds": self.segment_seconds, "parts": {},
                             "output_mode": "single_file" if not self.segment_seconds else "segmented",
                             "selected_resolution": [getattr(source, "width", 0), getattr(source, "height", 0)],
                             "quality": str(getattr(source, "quality", ""))[:80]}
            _write_manifest(self.session_dir, self.metadata)
            command = self._command(source)
            private_command = None
            if sys.platform == "darwin":
                private_command = command
                command = [sys.executable, "-E", "-s", str(Path(__file__).with_name("process_guard.py"))]
            self._job = _WindowsJob()
            self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, creationflags=_NO_WINDOW, bufsize=0)
            self._job.attach(self._process)
            if private_command is not None:
                self._process.stdin.write((json.dumps({"command": private_command}) + "\n").encode())
                self._process.stdin.flush()
            self._threads = [
                threading.Thread(target=self._read_progress, name="ffmpeg-progress", daemon=True),
                threading.Thread(target=self._read_errors, name="ffmpeg-errors", daemon=True),
                threading.Thread(target=self._watchdog, name="ffmpeg-watchdog", daemon=True),
                threading.Thread(target=self._read_first_info, name="ffmpeg-source-info", daemon=True),
            ]
            for thread in self._threads:
                thread.start()
            return self.session_dir
        except (MediaError, OSError) as exc:
            if isinstance(exc, OSError) and getattr(exc, "winerror", None) in {4551, 577}:
                self.last_error = "Windows 应用程序控制拦截了录制组件，当前无法录制；请使用签名有效且受系统信任的组件。"
            else:
                self.last_error = str(exc) if isinstance(exc, MediaError) else "无法启动录制，请检查保存目录和软件组件。"
            self.stop()
            if self._lock:
                self._lock.close()
                self._lock = None
            raise MediaError(self.last_error) from None

    def _read_progress(self) -> None:
        stream = self._process.stdout
        try:
            for line in iter(stream.readline, b""):
                key, _, raw = line.partition(b"=")
                if key == b"out_time_us":
                    try:
                        value = int(raw.strip())
                    except ValueError:
                        continue
                    if value < 0:
                        continue
                    previous = self._previous_out_us
                    delta = value if previous is None or value < previous else value - previous
                    self._previous_out_us = value
                    self._recorded_us += delta
                    if delta > 0:
                        self._progress_value = value
                        self._last_progress = time.monotonic()
        except (ValueError, OSError):
            pass

    def _read_errors(self) -> None:
        stream = self._process.stderr
        try:
            for raw in iter(stream.readline, b""):
                # Only fixed translated messages leave this function. Do not
                # store stderr: it may echo a signed URL or Cookie header.
                line = raw.decode("utf-8", errors="replace").lower()
                if "matches no streams" in line or "does not contain any stream" in line:
                    self._stderr_error = "直播源没有可用的音视频轨道，已停止本次录制并等待重试。"
                elif "no space left" in line:
                    self._stderr_error = "保存磁盘空间不足，已停止录制并保留已有内容。"
                elif "403 forbidden" in line or "401 unauthorized" in line:
                    self._stderr_error = "直播源授权已失效，需要重新获取直播源或检查 Cookie。"
                elif "error" in line or "failed" in line or "timed out" in line:
                    self._stderr_error = "直播流暂时中断或不可用，已有分段已保留，等待重新获取直播源。"
        except (ValueError, OSError):
            pass

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _watchdog(self) -> None:
        # Resolver calls may take tens of seconds. Protect the disk and restart
        # stalled inputs independently of network probing by the monitor.
        while not self._stop_event.wait(2):
            if not self.is_running():
                return
            if self.check():
                return

    def _read_first_info(self) -> None:
        # Inspect real bytes early; selected stream labels do not prove the
        # resolution or that audio actually reached disk.
        for _ in range(12):
            if self._stop_event.wait(2):
                return
            try:
                parts = sorted(self.session_dir.glob("part_*.ts"))
                if not parts or parts[0].stat().st_size < 64 * 1024:
                    continue
                info = probe_media(self.ffprobe, parts[0])
                self.metadata["actual_resolution"] = [info["width"], info["height"]]
                self.metadata["actual_audio_codec"] = info["audio_codec"]
                return
            except (MediaError, OSError):
                continue

    def check(self) -> str | None:
        """Return a safe failure reason; stop on disk shortage or stalled media."""
        if self.is_running():
            try:
                if shutil.disk_usage(self.output_dir).free < self.min_free_bytes:
                    self.last_error = "保存磁盘空间不足，已停止录制并保留已有内容。"
                elif time.monotonic() - self._last_progress > _STALL_SECONDS:
                    self.last_error = "直播流超过 75 秒没有新内容，已保存当前分段并等待重新连接。"
            except OSError:
                self.last_error = "保存磁盘暂时不可用，已停止录制并尽量保留已有内容。"
            if self.last_error:
                self.stop()
        elif self._process is not None and not self._stopping and self._process.returncode:
            self.last_error = self._stderr_error or "录制进程意外结束，已有分段已保留并等待重试。"
        return self.last_error or None

    def stop(self) -> None:
        """Finish the current TS part; bounded escalation also handles a hang."""
        self._stop_event.set()
        with self._stop_lock:
            self._stop_process()

    def _stop_process(self) -> None:
        self._stopping = True
        process = self._process
        try:
            if process is not None and process.poll() is None:
                try:
                    process.stdin.write(b"q\n")
                    process.stdin.flush()
                except (BrokenPipeError, OSError, ValueError, AttributeError):
                    pass
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
        finally:
            if self._job:
                self._job.close()
                self._job = None
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join(timeout=2)
            if process is not None:
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass

    def finalize(self) -> list[Path]:
        """Stop and atomically remux each TS part. Safe and idempotent."""
        self.stop()
        if self.session_dir is None:
            return []
        try:
            if self._lock is None:
                self._lock = _SessionLock(self.session_dir)
            if self.last_error or self._stderr_error:
                self.metadata["recording_warning"] = self.last_error or self._stderr_error
            outputs, error = _finalize_parts(self.ffmpeg, self.ffprobe, self.session_dir, self.metadata,
                                             output_verifier=self.output_verifier)
            if error:
                self.last_error = error
            return outputs
        except (MediaError, OSError) as exc:
            self.last_error = str(exc) if isinstance(exc, MediaError) else "录制文件收尾未完成，已有文件已保留。"
            return sorted(self.session_dir.glob("part_*.mp4"))
        finally:
            if self._lock:
                self._lock.close()
                self._lock = None


def recover_recordings(ffmpeg: Path, ffprobe: Path, output_dir: Path) -> list[Path]:
    """Recover this app's inactive sessions; never traverse arbitrary user files.

    Active sessions are skipped using a per-session OS lock. Recovery cannot
    recover packets never written before a crash, but it preserves every TS part
    that cannot yet be verified as an MP4 with both video and audio.
    """
    recovered: list[Path] = []
    output_dir = Path(output_dir)
    if not output_dir.is_dir():
        return recovered
    for directory in sorted(output_dir.iterdir()):
        manifest = directory / ".session.json"
        if not directory.is_dir() or not manifest.is_file():
            continue
        lock = None
        try:
            if manifest.stat().st_size > 1024 * 1024:
                continue
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
            if metadata.get("app") != APP_MARKER or metadata.get("schema") != 1:
                continue
            retained = set(metadata.get("retained_originals", []))
            has_pending = any(path.name not in retained or not path.with_suffix(".mp4").exists()
                              for path in directory.glob("part_*.ts"))
            if metadata.get("state") in {"complete", "complete_with_originals", "no_media"} and not has_pending:
                continue
            lock = _SessionLock(directory)
            outputs, _ = _finalize_parts(Path(ffmpeg), Path(ffprobe), directory, metadata)
            recovered.extend(outputs)
        except (MediaError, OSError, ValueError, TypeError):
            # A failed/locked session is retained, without blocking new sessions.
            continue
        finally:
            if lock:
                lock.close()
    return recovered
