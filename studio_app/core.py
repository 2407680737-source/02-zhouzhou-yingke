from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import queue
import os
import threading
import time

from recorder_app.config import AppConfig
from recorder_app.engine import Monitor, Status
from recorder_app.media import MediaRecorder, _safe_name, recover_recordings
from recorder_app.platforms import DouyinProvider, normalize_link, choose_source
from recorder_app.runtime import tool_paths
from recorder_app.selection import select_recording_source
from .settings import Channel, Settings, MAX_CHANNELS, save_settings

LABELS = {"idle": "未开启", "checking": "正在检测", "waiting": "等待开播", "connecting": "正在连接",
          "recording": "录制中", "confirming": "确认下播", "saving": "正在保存", "retrying": "等待重试",
          "stopped": "已停止", "error": "需要处理", "warning": "录制提示"}


class Studio:
    """Independent bounded media workers; UI never performs network I/O."""

    def __init__(self, settings: Settings, folder: Path, *, provider_factory=None, selector=None,
                 ffmpeg: Path | None = None, ffprobe: Path | None = None):
        self.settings, self.folder = settings, Path(folder)
        default_ffmpeg, default_ffprobe, self.node = tool_paths()
        self.ffmpeg, self.ffprobe = ffmpeg or default_ffmpeg, ffprobe or default_ffprobe
        self.use_vlc = os.name == "nt" and ffmpeg is None and ffprobe is None
        if self.use_vlc:
            from .vlc_media import vlc_directory
            self.vlc = vlc_directory()
        self.provider_factory = provider_factory or (lambda: DouyinProvider(node_path=str(self.node)))
        if selector:
            self.selector = selector
        elif self.use_vlc:
            from .vlc_media import select_source
            self.selector = lambda sources: select_source(self.vlc, sources)
        else:
            self.selector = lambda sources: select_recording_source(self.ffprobe, sources)
        self.events = queue.Queue()
        self.monitors: dict[str, Monitor] = {}
        self.statuses: dict[str, Status] = {}
        self.preparing: set[str] = set()
        self.closing = False
        self._lock = threading.RLock()

    def save(self):
        save_settings(self.settings, self.folder)

    def channel(self, identity: str) -> Channel:
        return next(channel for channel in self.settings.channels if channel.id == identity)

    def output_for(self, channel: Channel) -> Path:
        return Path(self.settings.output_dir) / f"{_safe_name(channel.name)}_{channel.id[:6]}"

    def add(self, name: str, link: str) -> str:
        if len(self.settings.channels) >= MAX_CHANNELS:
            raise ValueError("最多可添加 8 个独立录制通道。")
        normalized = normalize_link(link)
        if any(c.link == normalized for c in self.settings.channels):
            raise ValueError("这个链接已经在通道列表中。")
        channel = Channel(name.strip()[:60] or "新主播", normalized)
        self.settings.channels.append(channel)
        self.save()
        return channel.id

    def active(self, identity: str) -> bool:
        monitor = self.monitors.get(identity)
        return identity in self.preparing or bool(monitor and monitor.alive)

    def start(self, identity: str):
        with self._lock:
            if self.closing or self.active(identity):
                return
            if sum(self.active(c.id) for c in self.settings.channels) >= MAX_CHANNELS:
                raise ValueError("8 个通道已全部开启。")
            channel = self.channel(identity)
            channel.link = normalize_link(channel.link)
            from .vlc_media import available
            media_available = available(self.vlc) if self.use_vlc else self.ffmpeg.is_file() and self.ffprobe.is_file()
            if not media_available or not self.node.is_file():
                raise ValueError("录制组件不完整，请重新运行舟舟映刻安装程序。")
            previously_enabled = channel.enabled
            channel.enabled = True
            try:
                self.save()
            except OSError:
                channel.enabled = previously_enabled
                raise
            self.preparing.add(identity)
            self.statuses[identity] = Status("checking", "正在检查录制文件并准备监控。")

        def prepare():
            try:
                directory = self.output_for(channel)
                directory.mkdir(parents=True, exist_ok=True)
                if self.use_vlc:
                    from .library import BroadcastLibrary
                    library = BroadcastLibrary(self.vlc, directory, channel.name)
                    library.recover()
                    recorder = library.new_recorder
                    broadcast_finalize = library.finish
                else:
                    recover_recordings(self.ffmpeg, self.ffprobe, directory)
                    recorder = lambda: MediaRecorder(self.ffmpeg, self.ffprobe, directory, segment_seconds=0)
                    broadcast_finalize = None
                config = AppConfig(link=channel.link, output_dir=str(directory), single_file=True)
                config.validate()
                monitor = Monitor(config, self.provider_factory(), recorder,
                                  lambda status: self.events.put((identity, status)), source_selector=self.selector,
                                  broadcast_finalize=broadcast_finalize)
                with self._lock:
                    self.monitors[identity] = monitor
                    self.preparing.discard(identity)
                    if channel.enabled and not self.closing:
                        monitor.start()
                    else:
                        self.events.put((identity, Status("stopped", "监控已停止。")))
            except Exception:
                with self._lock:
                    self.preparing.discard(identity)
                self.events.put((identity, Status("error", "无法准备录制，请检查组件和保存文件夹。")))
        threading.Thread(target=prepare, daemon=True, name=f"prepare-{identity[:6]}").start()

    def stop(self, identity: str, *, remember=True):
        with self._lock:
            monitor = self.monitors.get(identity)
            if monitor and monitor.alive:
                monitor.request_stop()
                self.statuses[identity] = Status("saving", "正在安全停止并保存这一路录制。")
            if remember:
                self.channel(identity).enabled = False
                self.save()

    def remove(self, identity: str):
        if self.active(identity):
            raise ValueError("请先停止这一通道，保存完成后再移除。")
        self.settings.channels = [c for c in self.settings.channels if c.id != identity]
        self.monitors.pop(identity, None)
        self.statuses.pop(identity, None)
        self.save()

    def update_link(self, identity: str, link: str):
        if self.active(identity):
            raise ValueError("请先停止这一通道，再更换直播链接。")
        normalized = normalize_link(link)
        if any(c.id != identity and c.link == normalized for c in self.settings.channels):
            raise ValueError("这个链接已经在其他通道中。")
        self.channel(identity).link = normalized
        self.save()

    def drain(self):
        while True:
            try:
                identity, status = self.events.get_nowait()
                self.statuses[identity] = status
                if status.state == "error":
                    self.channel(identity).enabled = False
                    try:
                        self.save()
                    except OSError:
                        pass
            except queue.Empty:
                break

    def snapshot(self) -> list[dict]:
        self.drain()
        rows = []
        for index, channel in enumerate(self.settings.channels):
            monitor = self.monitors.get(channel.id)
            status = self.statuses.get(channel.id, Status("idle", "添加后开启监控，开播时自动录制。"))
            seconds = monitor.recorded_seconds if monitor else 0
            if status.state == "connecting" and seconds > 0:
                status = replace(status, state="recording", message="正在录制画面和声音。关闭窗口后仍在托盘运行。")
            current_recorder = monitor.recorder if monitor else None
            metadata = getattr(current_recorder, "metadata", {}) if current_recorder else getattr(monitor, "last_media_metadata", {})
            resolution = metadata.get("actual_resolution") or metadata.get("selected_resolution")
            measured = f"{resolution[0]} × {resolution[1]}" if resolution and all(resolution) else "—"
            audio = metadata.get("actual_audio_codec", "")
            elapsed = int(max(0, seconds))
            rows.append({"channelId": channel.id, "number": f"{index + 1:02d}", "name": channel.name,
                         "initial": channel.name[:1], "link": channel.link, "state": status.state,
                         "statusLabel": LABELS.get(status.state, status.state), "message": status.message,
                         "elapsed": f"{elapsed // 3600:02d}:{elapsed // 60 % 60:02d}:{elapsed % 60:02d}",
                         "seconds": seconds, "resolution": measured,
                         "audio": (audio.upper() + " 有声") if audio and seconds > 0 else "—",
                         "active": self.active(channel.id), "isRecording": status.state == "recording",
                         "isBusy": status.state == "saving" or channel.id in self.preparing,
                         "outputFolder": str(self.output_for(channel)), "sessionFolder": monitor.folder if monitor else ""})
        return rows

    def request_shutdown(self):
        self.closing = True
        try:
            self.save()  # Preserve each channel's resume choice.
        finally:
            for channel in self.settings.channels:
                self.stop(channel.id, remember=False)

    def all_stopped(self) -> bool:
        return not self.preparing and not any(monitor.alive for monitor in self.monitors.values())
