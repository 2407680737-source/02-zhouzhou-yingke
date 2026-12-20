from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import threading
import time
from typing import Any, Callable

from .config import AppConfig
from .platforms import ProbeError, choose_source


@dataclass(frozen=True)
class Status:
    state: str
    message: str
    anchor: str = ""
    quality: str = ""
    folder: str = ""
    time: str = ""


class Monitor:
    """One worker owns all recorder mutations; network errors never count as offline."""

    def __init__(self, config: AppConfig, provider: Any, recorder_factory: Callable,
                 on_status: Callable[[Status], None], *,
                 clock: Callable[[], float] = time.monotonic,
                 offline_confirmations: int = 3, offline_grace: float = 40,
                 source_selector: Callable = choose_source, broadcast_finalize: Callable | None = None):
        self.config, self.provider = config, provider
        self.recorder_factory, self.on_status = recorder_factory, on_status
        self.clock = clock
        self.offline_confirmations, self.offline_grace = offline_confirmations, offline_grace
        self.source_selector = source_selector
        self.broadcast_finalize = broadcast_finalize
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.recorder = None
        self.offline_count = 0
        self.first_offline: float | None = None
        self.failures = 0
        self.anchor, self.quality, self.folder = "", "", ""
        self.state = "idle"
        self.completed: list[str] = []
        self.last_save_warning = ""
        self.last_media_metadata = {}
        self._recorded_seconds = 0.0
        self._broadcast_ended = False

    @property
    def recorded_seconds(self) -> float:
        current = getattr(self.recorder, "recorded_seconds", 0) if self.recorder else 0
        return self._recorded_seconds + max(0, float(current))

    def _emit(self, state: str, message: str):
        self.state = state
        self.on_status(Status(state, message, self.anchor, self.quality, self.folder,
                              datetime.now().strftime("%H:%M:%S")))

    def _recording_state(self) -> str:
        if self.recorder is None:
            return "retrying"
        return "recording" if getattr(self.recorder, "recorded_seconds", 0) > 0 else "connecting"

    @property
    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        if self.alive:
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="live-monitor", daemon=True)
        self.thread.start()

    def request_stop(self):
        self.stop_event.set()

    def _finish(self):
        recorder, self.recorder = self.recorder, None
        if recorder is None:
            return
        self._emit("saving", "正在安全收尾并生成 MP4，请稍候…")
        recorder.stop()
        before_duration = max(0, float(getattr(recorder, "recorded_seconds", 0)))
        self._recorded_seconds += before_duration
        try:
            files = recorder.finalize()
            self.completed.extend(str(path) for path in files)
            if recorder.last_error:
                self.last_save_warning = recorder.last_error
                self._emit("warning", recorder.last_error)
        except Exception:
            # No exception text: third-party failures may contain signed URLs.
            self.last_save_warning = "MP4 收尾未完成，原始分段仍保留；下次启动会尝试恢复。"
            self._emit("warning", self.last_save_warning)
        finally:
            self._recorded_seconds += max(0, float(getattr(recorder, "recorded_seconds", 0))) - before_duration
            self.last_media_metadata = dict(getattr(recorder, "metadata", {}))

    def _finish_broadcast(self):
        if self.broadcast_finalize is None or self._broadcast_ended:
            return
        try:
            files = self.broadcast_finalize()
            self.completed.extend(str(path) for path in files)
            self._broadcast_ended = True
        except Exception:
            self.last_save_warning = "整场 MP4 尚未保存完成，原始内容已保留在内部恢复目录，下次开启会继续处理。"
            self._emit("warning", self.last_save_warning)

    def tick(self) -> float:
        """Perform one bounded probe; returned interval is interruptible by stop_event."""
        if self.recorder is not None:
            issue = self.recorder.check()
            if issue and (getattr(self.recorder, "fatal_error", False) or "应用程序控制" in issue):
                self._finish()
                self._emit("error", issue)
                self.stop_event.set()
                return 0
            if issue and "空间" in issue:
                self._finish()
                self._emit("error", "磁盘空间不足，已停止录制并保留已有内容。清理空间后重新开启监控。")
                self.stop_event.set()
                return 0
            if not self.recorder.is_running():
                self._finish()
                self._emit("retrying", "直播连接已中断，已保存分段，正在重新检查直播状态…")
        try:
            info = self.provider.probe(self.config.link)
        except ProbeError as exc:
            self.offline_count, self.first_offline = 0, None
            self.failures += 1
            delay = min(120, self.config.poll_seconds * (2 ** min(self.failures - 1, 3)))
            if self.recorder is not None:
                delay = min(20, delay)
            state = self._recording_state()
            self._emit(state, f"状态检测暂不可用，{delay} 秒后重试。{str(exc)}")
            return delay
        except Exception:
            self.offline_count, self.first_offline = 0, None
            self.failures += 1
            self._emit(self._recording_state(),
                       "检测失败，稍后自动重试；如持续失败，请检查网络或更新 Cookie。")
            return min(120, self.config.poll_seconds * max(1, self.failures))
        self.failures = 0
        self.anchor = info.anchor_name or "主播"
        if self.stop_event.is_set():
            return 0
        if info.is_live:
            self.offline_count, self.first_offline = 0, None
            if self._broadcast_ended:
                self._recorded_seconds = 0
                self._broadcast_ended = False
            if self.recorder is None:
                try:
                    source = self.source_selector(info.sources)
                    self.quality = (f"{source.width} × {source.height}" if source.width and source.height
                                    else "源分辨率待核实")
                    if source.width and source.height and min(source.width, source.height) < 480:
                        self.quality += "（源低于 480P）"
                    self._emit("connecting", "已检测到开播，正在连接并录制…")
                    recorder = self.recorder_factory()
                    # Assign before start so a partial start can always be stopped.
                    self.recorder = recorder
                    self.last_media_metadata = {}
                    self.last_save_warning = ""
                    self.folder = str(recorder.start(source, self.anchor))
                    if self.stop_event.is_set():
                        return 0
                except Exception:
                    start_error = getattr(self.recorder, "last_error", "") if self.recorder else ""
                    disk_full = "空间" in start_error
                    component_blocked = "应用程序控制" in start_error
                    self._finish()
                    if component_blocked:
                        self._emit("error", start_error)
                        self.stop_event.set()
                        return 0
                    if disk_full:
                        self._emit("error", "磁盘空间不足，无法开始录制。请清理空间后重新开启监控。")
                        self.stop_event.set()
                        return 0
                    self._emit("retrying", "连接直播源失败，稍后重试。已有录制内容会保留。")
                    return self.config.poll_seconds
            measured = getattr(self.recorder, "actual_resolution", None)
            if measured and all(measured):
                self.quality = f"实测 {measured[0]} × {measured[1]}"
                if min(measured) < 480:
                    self.quality += "（源低于 480P）"
            if self._recording_state() == "recording":
                self._emit("recording", "正在录制画面和声音。关闭此窗口后仍在托盘运行。")
            else:
                self._emit("connecting", "直播源已取得，正在等待音视频数据。收到数据后开始计时，请稍候…")
            return min(20, self.config.poll_seconds)
        self.offline_count += 1
        if self.first_offline is None:
            self.first_offline = self.clock()
        confirmed = (self.offline_count >= self.offline_confirmations and
                     self.clock() - self.first_offline >= self.offline_grace)
        if self.recorder is not None:
            if confirmed:
                self._finish()
                self._finish_broadcast()
                self._broadcast_ended = True
                message = "已多次确认下播，文件已保存。继续等待下次开播。"
                if self.last_save_warning:
                    message = self.last_save_warning + " 继续等待下次开播。"
                self._emit("waiting", message)
            else:
                self._emit("confirming", f"检测到可能下播，正在复核（{self.offline_count}/{self.offline_confirmations}）…")
            return min(20, self.config.poll_seconds)
        if confirmed:
            self._finish_broadcast()
            self._broadcast_ended = True
        self._emit("waiting", "主播尚未开播，正在自动等待。")
        return self.config.poll_seconds

    def _run(self):
        self._emit("checking", "监控已开启，正在检测主播状态…")
        try:
            while not self.stop_event.is_set():
                delay = self.tick()
                if self.stop_event.wait(delay):
                    break
        except Exception:
            self._emit("error", "监控出现异常，正在保存已有录制。请重新开启监控。")
        finally:
            error = self.state == "error"
            try:
                self._finish()
                self._finish_broadcast()
            except Exception:
                self._emit("warning", "收尾未完成，原始分段已保留，请重新启动工具恢复。")
            if not error:
                message = ("监控已停止，已有内容已安全收尾。" if self.completed
                           else "监控已停止，本次没有生成录制文件。")
                self._emit("stopped", self.last_save_warning or message)
