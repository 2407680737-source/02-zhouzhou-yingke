"""Bounded, allowlisted local diagnostics; never serialize arbitrary exceptions.

One instance can be shared by UI and worker threads. The default destination is
the current user's LocalAppData, independent of the video output directory.
No configuration, Cookie file, browser state, URL, command or stderr is read.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Callable
import unicodedata

from . import __version__
from .config import data_dir


LOCAL_TIMEZONE = timezone(timedelta(hours=8), "Asia/Shanghai")
EVENTS = frozenset({
    "app_start", "app_exit", "app_error", "window_show", "window_hide",
    "config_saved", "monitor_start", "monitor_stop", "monitor_status", "status",
    "probe_start", "probe_result", "probe_error", "source_selected",
    "recording_start", "recording_progress", "recording_stop", "recording_saved",
    "recording_error", "ffmpeg_start", "ffmpeg_exit", "component_error",
    "recovery_start", "recovery_done", "recovery_error", "safe_exit",
})
STATE_DETAILS = {
    "idle": "准备就绪。", "checking": "正在检测直播状态。",
    "waiting": "当前未开播，继续监测。", "retrying": "状态检测或连接失败，等待重试。",
    "connecting": "正在连接直播源，尚未确认写入媒体。",
    "recording": "正在录制画面和声音。", "confirming": "正在确认是否下播。",
    "saving": "正在安全保存已有内容。", "stopped": "监控已停止。",
    "warning": "操作未完成，已有内容保留。", "error": "出现错误，请检查诊断状态。",
    "recovering": "正在检查并恢复已有分段。", "exiting": "正在安全退出。",
    "unknown": "状态未识别。",
}
SAFE_DETAILS = frozenset(STATE_DETAILS.values()) | frozenset({
    "正在安全收尾并生成 MP4，请稍候…",
    "直播连接已中断，已保存分段，正在重新检查直播状态…",
    "已检测到开播，正在连接并录制…",
    "连接直播源失败，稍后重试。已有录制内容会保留。",
    "正在录制画面和声音。关闭此窗口后仍在托盘运行。",
    "直播源已取得，正在等待音视频数据。收到数据后开始计时，请稍候…",
    "主播尚未开播，正在自动等待。", "监控已开启，正在检测主播状态…",
    "监控出现异常，正在保存已有录制。请重新开启监控。",
    "收尾未完成，原始分段已保留，请重新启动工具恢复。",
    "监控已停止，已有内容已安全收尾。",
    "磁盘空间不足，已停止录制并保留已有内容。清理空间后重新开启监控。",
    "磁盘空间不足，无法开始录制。请清理空间后重新开启监控。",
    "当前直播源缺少可确认的画面或声音，稍后重试。",
    "无法运行 FFmpeg 组件，请检查软件文件是否完整、保存位置是否可写。",
    "缺少 FFmpeg 录制组件，请使用完整的软件文件夹。",
    "无法启动录制，请检查保存目录和软件组件。",
    "保存磁盘剩余空间不足 512 MB，已暂停开始录制。",
    "保存磁盘空间不足，已停止录制并保留已有内容。",
    "保存磁盘暂时不可用，已停止录制并尽量保留已有内容。",
    "直播流超过 75 秒没有新内容，已保存当前分段并等待重新连接。",
    "录制进程意外结束，已有分段已保留并等待重试。",
    "录制文件收尾未完成，已有文件已保留。",
    "分段缺少可确认的画面或声音，原始 TS 文件已保留。",
    "程序暂未读取到主播状态；会自动重试。可检查网络，必要时尝试高级设置登录配置或直播间链接。",
    "检测抖音超时，稍后自动重试；不会将网络超时当作下播。",
    "直播检测进程意外结束，稍后自动重试。", "抖音状态解析失败，稍后自动重试。",
})
ERROR_CODES = frozenset({
    "CONNECT_TIMEOUT", "READ_TIMEOUT", "NETWORK_ERROR", "PROXY_ERROR", "TLS_ERROR",
    "ROOM_RESPONSE", "ROOM_EMPTY", "ROOM_STATUS", "ROOM_JSON", "PROBE_TIMEOUT",
    "MISSING_AV", "FFMPEG_START", "FFMPEG_EXIT", "DISK_FULL", "NO_PROGRESS",
    "CONFIG_INVALID", "DEPENDENCY_MISSING", "PERMISSION", "UNKNOWN",
})
ERROR_TYPES = frozenset({
    "Exception", "ProbeError", "MediaError", "ValueError", "TypeError", "OSError",
    "PermissionError", "FileNotFoundError", "TimeoutError", "RuntimeError", "EOFError",
    "ConnectTimeout", "ReadTimeout", "ConnectError", "ReadError", "ProxyError",
    "HTTPStatusError", "JSONDecodeError", "SSLError", "ProcessLookupError",
    "BrokenPipeError", "ConnectionError", "CalledProcessError", "TimeoutExpired",
    "AttributeError", "KeyError", "UnknownError",
})
_QUALITY = re.compile(r"(?<![A-Z0-9_])(FULL_HD[12]?|STANDARD|ORIGINAL|ORIGIN|UHD[12]?|SD[12]?|HD[12]?|LD[12]?|OD)(?![A-Z0-9_])")
_SENSITIVE = re.compile(r"https?\s*[:/]|www\.|[?&][\w.-]+=|(?:cookie|sessionid|ttwid|authorization|bearer|__ac_[\w]+)\s*[:=]", re.I)
_HOST = re.compile(r"(?=.{1,253}\Z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_SNAPSHOT_KEYS = frozenset({
    "state", "detail", "anchor", "quality", "recorded_seconds", "monitor_enabled",
    "source_host", "source_protocol", "source_format", "width", "height",
    "error_type", "error_code", "http_status", "ffmpeg_pid", "process_exit_code",
    "audio_sample_rate", "audio_channels", "video_codec", "audio_codec",
})
_NORMALIZED_DETAILS = {unicodedata.normalize("NFKC", text): text for text in SAFE_DETAILS}


def _plain(value: object) -> str:
    return unicodedata.normalize("NFKC", value[:2048]) if type(value) is str else ""


def _state(value: object) -> str:
    text = _plain(value)
    return text if text in STATE_DETAILS else "unknown"


def safe_detail(value: object, state: str = "unknown") -> str:
    """Keep fixed messages and bounded known failure codes; discard free text."""
    text = _plain(value)
    if _SENSITIVE.search(text) or "\r" in text or "\n" in text:
        return "诊断文本已过滤，请查看状态和错误类型。"
    if text in _NORMALIZED_DETAILS:
        return _NORMALIZED_DETAILS[text]
    # Preserve only recognized fragments, never the surrounding upstream text.
    retry = re.fullmatch(r"状态检测暂不可用,(\d{1,3}) 秒后重试。(.*)", text)
    if retry:
        return f"状态检测暂不可用，{min(int(retry.group(1)), 999)} 秒后重试。" + safe_detail(retry.group(2), "retrying")
    codes = [code for code in sorted(ERROR_CODES) if re.search(r"(?<![A-Z_])" + code + r"(?![A-Z_])", text)]
    if codes:
        return "状态检测失败（" + ",".join(codes[:3]) + "），等待重试。"
    http = re.search(r"\bHTTP ([1-5]\d{2})\b", text)
    if http:
        return f"程序请求失败（HTTP {http.group(1)}），等待重试。"
    for error_type in sorted(ERROR_TYPES):
        if re.search(r"\b" + error_type + r"\b", text):
            return f"操作未完成（{error_type}），请检查状态。"
    return STATE_DETAILS.get(state, STATE_DETAILS["unknown"])


def _anchor(value: object) -> str:
    text = _plain(value).strip()
    if (_SENSITIVE.search(text) or any(c in text for c in ":/?&=\\@")
            or any(unicodedata.category(c).startswith("C") for c in text)):
        return "[已过滤]"
    return text[:64]


def _host(value: object) -> str:
    text = _plain(value).strip().lower()
    if _HOST.fullmatch(text):
        return text
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return ""


def _number(value: object, maximum: float, *, integer: bool = False, minimum: float = 0) -> int | float | None:
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        return None
    return int(value) if integer and int(value) == value else (None if integer else round(value, 3))


def _fields(values: dict) -> dict:
    result: dict = {}
    state = _state(values.get("state"))
    if "state" in values:
        result["state"] = state
    for key in ("detail", "message"):
        if key in values:
            result[key] = safe_detail(values[key], state)
    if "message" in result and "detail" not in result:
        result["detail"] = result["message"]
    if "anchor" in values:
        result["anchor"] = _anchor(values["anchor"])
    if "quality" in values:
        match = _QUALITY.search(_plain(values["quality"]).upper())
        result["quality"] = match.group(1) if match else ""
    if "source_host" in values:
        result["source_host"] = _host(values["source_host"])
    choices = {
        "source_protocol": {"http", "https"}, "source_format": {"flv", "hls", "mp4", "ts"},
        "video_codec": {"h264", "hevc", "av1", "mpeg4", "vp8", "vp9"},
        "audio_codec": {"aac", "mp3", "opus", "vorbis", "ac3", "eac3", "pcm_s16le"},
        "error_code": ERROR_CODES,
    }
    for key, allowed in choices.items():
        if key in values:
            text = _plain(values[key])
            result[key] = text if text in allowed else ""
    if "error_type" in values:
        value = values["error_type"]
        text = type(value).__name__ if isinstance(value, BaseException) else _plain(value)
        result["error_type"] = text if text in ERROR_TYPES else "UnknownError"
    limits = {
        "recorded_seconds": (366 * 24 * 3600, False, 0), "width": (32768, True, 0),
        "height": (32768, True, 0), "ffmpeg_pid": (2**32 - 1, True, 0),
        "process_exit_code": (2**32 - 1, True, -(2**31)), "http_status": (599, True, 100),
        "retry_seconds": (86400, False, 0), "attempt": (1000000, True, 0),
        "audio_sample_rate": (768000, True, 0), "audio_channels": (64, True, 0),
    }
    for key, (maximum, integer, minimum) in limits.items():
        if key in values:
            number = _number(values[key], maximum, integer=integer, minimum=minimum)
            if number is not None:
                result[key] = number
    if type(values.get("monitor_enabled")) is bool:
        result["monitor_enabled"] = values["monitor_enabled"]
    return result


def build_fingerprint(source_root: Path | None = None) -> str:
    """Hash only known application source files; never include their paths/text."""
    root = Path(source_root or Path(__file__).resolve().parent.parent).resolve()
    digest = hashlib.sha256()
    count = 0
    paths = [root / "main.py", root / "main.pyw", *sorted((root / "recorder_app").glob("*.py"))]
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
                continue
            digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
            with path.open("rb") as source:
                for block in iter(lambda: source.read(65536), b""):
                    digest.update(block)
            count += 1
        except OSError:
            return "unavailable"
    return "sha256:" + digest.hexdigest() if count else "unavailable"


class DiagnosticsLog:
    """Best-effort JSONL events plus an atomic latest-status snapshot.

    `event()` records an allowlisted event and refreshes the snapshot. `status()`
    is shorthand for a status event; `snapshot()` refreshes only the snapshot.
    Unknown fields are discarded. Failed writes return False and never abort
    recording. max_files counts the current file (default: three files total).
    """

    def __init__(self, folder: Path | None = None, *, max_bytes: int = 1024 * 1024,
                 max_files: int = 3, source_root: Path | None = None,
                 clock: Callable[[], datetime] | None = None):
        if type(max_bytes) is not int or not 1024 <= max_bytes <= 16 * 1024 * 1024:
            raise ValueError("max_bytes must be between 1024 and 16777216")
        if type(max_files) is not int or not 1 <= max_files <= 3:
            raise ValueError("max_files must be between 1 and 3")
        self.folder = Path(folder) if folder is not None else data_dir() / "diagnostics"
        self.event_path = self.folder / "events.jsonl"
        self.snapshot_path = self.folder / "latest_status.json"
        self.max_bytes, self.max_files = max_bytes, max_files
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._fingerprint = build_fingerprint(source_root)
        self._lock = threading.RLock()
        self._latest = {"state": "idle", "detail": STATE_DETAILS["idle"], "anchor": "",
                        "quality": "", "recorded_seconds": 0.0, "monitor_enabled": False}

    def _metadata(self) -> dict:
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        utc = now.astimezone(timezone.utc)
        return {"timestamp_utc": utc.isoformat(timespec="milliseconds"),
                "timestamp_local": utc.astimezone(LOCAL_TIMEZONE).isoformat(timespec="milliseconds"),
                "pid": os.getpid(), "app_version": __version__, "build_fingerprint": self._fingerprint}

    @staticmethod
    def _encode(record: dict, limit: int) -> bytes:
        encoded = (json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        if len(encoded) <= limit:
            return encoded
        # Large metadata cannot force a file beyond its configured size limit.
        reduced = {k: v for k, v in record.items() if k in {
            "timestamp_utc", "timestamp_local", "pid", "app_version", "build_fingerprint",
            "event", "last_event", "state", "recorded_seconds", "monitor_enabled"}}
        reduced.update(detail=STATE_DETAILS.get(record.get("state"), STATE_DETAILS["unknown"]), anchor="", quality="")
        return (json.dumps(reduced, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    def _prepare(self) -> None:
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _append(self, record: dict) -> None:
        line = self._encode(record, self.max_bytes)
        if self.event_path.exists() and self.event_path.stat().st_size + len(line) > self.max_bytes:
            if self.max_files == 1:
                self.event_path.unlink()
            else:
                for number in range(self.max_files - 1, 0, -1):
                    target = self.folder / f"events.{number}.jsonl"
                    source = self.event_path if number == 1 else self.folder / f"events.{number - 1}.jsonl"
                    if source.exists():
                        target.unlink(missing_ok=True)
                        source.replace(target)
        descriptor = os.open(self.event_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "ab") as output:
            output.write(line)

    def _snapshot(self, metadata: dict, fields: dict, event: str | None = None) -> None:
        previous_state = self._latest["state"]
        if ("state" in fields and fields["state"] != previous_state
                and fields["state"] not in {"retrying", "error", "warning"}):
            for key in ("error_type", "error_code", "http_status"):
                self._latest.pop(key, None)
        self._latest.update({k: v for k, v in fields.items() if k in _SNAPSHOT_KEYS})
        if "state" in fields and fields["state"] != previous_state and "detail" not in fields:
            self._latest["detail"] = STATE_DETAILS[fields["state"]]
        if event:
            self._latest["last_event"] = event
        record = {**self._latest, **metadata}
        temporary = self.folder / "latest_status.json.tmp"
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(self._encode(record, min(self.max_bytes, 8192)))
            temporary.replace(self.snapshot_path)
        finally:
            temporary.unlink(missing_ok=True)

    def event(self, event: str, **fields) -> bool:
        safe_event = event if type(event) is str and event in EVENTS else "unknown_event"
        clean = _fields(fields)
        with self._lock:
            try:
                self._prepare()
                metadata = self._metadata()
                self._append({**metadata, "event": safe_event, **clean})
                self._snapshot(metadata, clean, safe_event)
                return True
            except (OSError, ValueError, TypeError):
                return False

    def snapshot(self, **fields) -> bool:
        clean = _fields(fields)
        with self._lock:
            try:
                self._prepare()
                self._snapshot(self._metadata(), clean)
                return True
            except (OSError, ValueError, TypeError):
                return False

    def status(self, state: str, detail: str | None = None, **fields) -> bool:
        fields["state"] = state
        if detail is not None:
            fields["detail"] = detail
        return self.event("status", **fields)

    log_event = event
    write_snapshot = snapshot


RuntimeDiagnostics = DiagnosticsLog
