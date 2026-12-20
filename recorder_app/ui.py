from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .config import APP_NAME, AppConfig, data_dir, load_config, load_cookie, save_config, save_cookie
from .engine import Monitor, Status
from . import __version__
from .diagnostics_log import DiagnosticsLog
from .media import MediaRecorder, recover_recordings
from .platforms import DouyinProvider, LiveInfo, normalize_link
from .runtime import tool_paths
from .selection import select_recording_source


class RecorderApp:
    def __init__(self, root: tk.Tk, smoke_report: Path | None = None, *, keep_window: bool = False):
        self.root, self.smoke_report = root, smoke_report
        self.keep_window = keep_window
        self.diagnostics = DiagnosticsLog()
        self.diagnostics.event("app_start", state="idle")
        self._diagnostic_heartbeat = time.monotonic()
        self.first_launch = not (data_dir() / "config.json").is_file()
        self.config = load_config()
        self._autostart_pending = not self.first_launch and self.config.auto_monitor
        self._monitor_started = False
        self._automatically_hidden = False
        self.events: queue.Queue = queue.Queue()
        self.monitor: Monitor | None = None
        self.tray = None
        self.tray_ready = False
        self.quitting = False
        self.recovering = False
        self.recovered: set[str] = set()
        self.ffmpeg, self.ffprobe, self.node = tool_paths()
        self.link = tk.StringVar(value=self.config.link)
        self.output = tk.StringVar(value=self.config.output_dir)
        self.auto = tk.BooleanVar(value=self.config.auto_monitor)
        self.status = tk.StringVar(value="准备就绪")
        self.detail = tk.StringVar(value="粘贴主播链接，选择保存位置，然后开启监控。")
        self.meta = tk.StringVar(value="自动检测开播 · 保留直播声音 · 下播后保存")
        self.last = tk.StringVar(value="")
        self.duration = tk.StringVar(value="本场已录制 00:00:00")
        self._build()
        self._start_tray()
        self.root.after(150, self._drain)
        if smoke_report:
            self.root.after(1000, self._smoke_capture)
            self.root.after(1300, self._smoke_hide)
            self.root.after(1800, self._show)
            self.root.after(3000, self._smoke_finish)
            if self._autostart_pending:
                self.root.after(350, lambda: self._recover(self.config.output_dir, self._start_monitor))
        else:
            self.root.after(350, lambda: self._recover(self.config.output_dir,
                            self._start_monitor if self._autostart_pending and self.config.link else None))

    def _build(self):
        root = self.root
        root.title(f"{APP_NAME} · {__version__}")
        scale = float(root.tk.call("tk", "scaling")) / (96 / 72)
        scale = min(scale, root.winfo_screenheight() / 740, root.winfo_screenwidth() / 850)
        root.tk.call("tk", "scaling", scale * (96 / 72))
        root.geometry(f"{int(720 * scale)}x{int(620 * scale)}")
        root.minsize(int(660 * scale), int(600 * scale))
        root.configure(bg="#f5f6fa")
        root.protocol("WM_DELETE_WINDOW", self._hide)
        root.bind("<Control-q>", lambda _: self._quit())
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f5f6fa")
        style.configure("TLabel", font=("Microsoft YaHei UI", 10), background="#f5f6fa", foreground="#243047")
        style.configure("TCheckbutton", background="#f5f6fa", font=("Microsoft YaHei UI", 9))
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=(13, 9))
        style.configure("Primary.TButton", foreground="white", background="#2863e8")
        style.map("Primary.TButton", background=[("active", "#1d4ed8"), ("disabled", "#99add5")])
        style.configure("TEntry", padding=9, font=("Microsoft YaHei UI", 10))
        box = ttk.Frame(root, padding=28)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text="直播录制", font=("Microsoft YaHei UI", 23, "bold")).pack(anchor="w")
        ttk.Label(box, text="开播自动录，下播自动存。平时留在托盘就好。", foreground="#64748b").pack(anchor="w", pady=(5, 24))
        ttk.Label(box, text="主播主页 / 分享链接").pack(anchor="w", pady=(0, 7))
        self.link_entry = ttk.Entry(box, textvariable=self.link)
        self.link_entry.pack(fill="x")
        ttk.Label(box, text="支持粘贴含链接的分享文字，也可使用直播间链接。", font=("Microsoft YaHei UI", 9), foreground="#64748b").pack(anchor="w", pady=(6, 17))
        ttk.Label(box, text="保存到电脑").pack(anchor="w", pady=(0, 7))
        row = ttk.Frame(box)
        row.pack(fill="x")
        self.output_entry = ttk.Entry(row, textvariable=self.output)
        self.output_entry.pack(side="left", fill="x", expand=True)
        self.browse_button = ttk.Button(row, text="选择文件夹", command=self._browse)
        self.browse_button.pack(side="left", padx=(8, 0))
        options = ttk.Frame(box)
        options.pack(fill="x", pady=(15, 20))
        ttk.Checkbutton(options, text="下次打开程序自动监控", variable=self.auto).pack(side="left")
        self.advanced_button = ttk.Button(options, text="高级设置", command=self._advanced)
        self.advanced_button.pack(side="right")
        card = tk.Frame(box, bg="white", highlightbackground="#e3e7ef", highlightthickness=1, padx=17, pady=14)
        card.pack(fill="x")
        tk.Label(card, textvariable=self.status, bg="white", fg="#2863e8", font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
        tk.Label(card, textvariable=self.detail, bg="white", fg="#334155", font=("Microsoft YaHei UI", 10), wraplength=int(590 * scale), justify="left").pack(anchor="w", pady=(8, 5))
        tk.Label(card, textvariable=self.meta, bg="white", fg="#64748b", font=("Microsoft YaHei UI", 9), wraplength=int(590 * scale), justify="left").pack(anchor="w")
        tk.Label(card, textvariable=self.duration, bg="white", fg="#334155", font=("Microsoft YaHei UI", 11)).pack(anchor="w", pady=(7, 0))
        actions = ttk.Frame(box)
        actions.pack(fill="x", pady=(20, 0))
        self.toggle_button = ttk.Button(actions, text="开启监控", style="Primary.TButton", command=self._toggle)
        self.toggle_button.pack(side="left")
        ttk.Button(actions, text="打开录制文件夹", command=self._open_folder).pack(side="left", padx=10)
        ttk.Button(actions, text="收起到托盘", command=self._hide).pack(side="right")
        ttk.Label(box, textvariable=self.last, font=("Microsoft YaHei UI", 8), foreground="#64748b").pack(anchor="w", pady=(12, 0))
        ttk.Label(box, text="关闭窗口会继续监控；完全退出请右键托盘图标。", font=("Microsoft YaHei UI", 9), foreground="#64748b").pack(anchor="w", pady=(8, 0))

    def _post(self, callback):
        self.events.put(callback)

    def _start_tray(self):
        from PIL import Image, ImageDraw
        import pystray
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((4, 4, 60, 60), radius=16, fill="#2863e8")
        draw.ellipse((18, 18, 46, 46), fill="white")
        draw.ellipse((25, 25, 39, 39), fill="#f43f5e")
        self.root.iconphoto(True, __import__("PIL.ImageTk", fromlist=["PhotoImage"]).PhotoImage(image))
        menu = pystray.Menu(
            pystray.MenuItem("打开设置", lambda *_: self._post(self._show), default=True),
            pystray.MenuItem("开启 / 停止监控", lambda *_: self._post(self._toggle)),
            pystray.MenuItem("打开保存文件夹", lambda *_: self._post(self._open_folder)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("安全退出", lambda *_: self._post(self._quit)),
        )
        self.tray = pystray.Icon("DouyinTrayRecorder", image, APP_NAME, menu)
        def setup(icon):
            icon.visible = True
            self._post(lambda: setattr(self, "tray_ready", True))
        def run():
            try:
                self.tray.run(setup=setup)
            except Exception:
                self._post(lambda: self.detail.set("托盘不可用，请保持窗口开启。"))
        threading.Thread(target=run, daemon=True, name="tray-icon").start()

    def _drain(self):
        try:
            while True:
                item = self.events.get_nowait()
                if isinstance(item, Status):
                    self._show_status(item)
                else:
                    item()
        except queue.Empty:
            pass
        if self.monitor:
            seconds = int(self.monitor.recorded_seconds)
            self.duration.set(f"本场已录制 {seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}")
        if time.monotonic() - self._diagnostic_heartbeat >= 5:
            self._diagnostic_heartbeat = time.monotonic()
            self.diagnostics.snapshot(recorded_seconds=self.monitor.recorded_seconds if self.monitor else 0,
                                      monitor_enabled=bool(self.monitor and self.monitor.alive))
        if self.monitor and not self.monitor.alive and not self.quitting and not self.recovering:
            self._controls(True)
        if self.quitting and not self.recovering and not (self.monitor and self.monitor.alive):
            self.diagnostics.event("app_exit", state="stopped", monitor_enabled=False)
            if self.tray:
                self.tray.stop()
            self.root.destroy()
            return
        self.root.after(150, self._drain)

    def _show_status(self, event: Status):
        self.diagnostics.status(event.state, event.message, anchor=event.anchor, quality=event.quality,
                                recorded_seconds=self.monitor.recorded_seconds if self.monitor else 0,
                                monitor_enabled=bool(self.monitor and self.monitor.alive))
        labels = {"checking": "正在检测", "waiting": "等待开播", "connecting": "正在连接",
                  "recording": "● 正在录制", "confirming": "正在确认下播", "saving": "正在保存",
                  "retrying": "等待重试", "stopped": "监控已停止", "error": "需要处理", "warning": "录制提示"}
        self.status.set(labels.get(event.state, event.state))
        self.detail.set(event.message)
        self.meta.set(" · ".join(x for x in (event.anchor, event.quality) if x) or "自动检测开播 · 保留直播声音")
        self.last.set(f"最近更新 {event.time}")
        if self.tray:
            self.tray.title = f"{APP_NAME} - {labels.get(event.state, event.state)}"

    def _controls(self, enabled: bool):
        for widget in (self.link_entry, self.output_entry, self.browse_button, self.advanced_button):
            widget.configure(state="normal" if enabled else "disabled")
        self.toggle_button.configure(state="normal", text="开启监控" if enabled else "停止监控")

    def _browse(self):
        folder = filedialog.askdirectory(initialdir=self.output.get() if Path(self.output.get()).exists() else str(Path.home()))
        if folder:
            self.output.set(folder)

    def _current_config(self) -> AppConfig:
        return replace(self.config, link=self.link.get().strip(), output_dir=self.output.get().strip(), auto_monitor=self.auto.get())

    def _toggle(self):
        if self.recovering or self.quitting:
            return
        if self.monitor and self.monitor.alive:
            self.diagnostics.event("monitor_stop")
            self.monitor.request_stop()
            self.status.set("正在安全停止")
            self.detail.set("正在结束检测并保存录制，请稍候。")
            self.toggle_button.configure(state="disabled")
            return
        self._start_monitor()

    def _start_monitor(self):
        if self.quitting:
            return
        try:
            config = self._current_config()
            config = replace(config, link=normalize_link(config.link))
            config.validate()
            if not self.ffmpeg.is_file() or not self.ffprobe.is_file():
                raise ValueError("录制组件缺失，请解压完整程序文件夹后再启动。")
            cookie = load_cookie()
            save_config(config)
            self.config = config
        except Exception as exc:
            messagebox.showerror("无法开启监控", str(exc), parent=self.root)
            return
        if config.output_dir not in self.recovered:
            self._recover(config.output_dir, self._start_monitor)
            return
        if self.smoke_report:
            # Explicit diagnostics never contact a platform, even with saved settings.
            class OfflineProvider:
                def probe(self, _):
                    return LiveInfo(False, "离线启动验证")
            provider = OfflineProvider()
        else:
            provider = DouyinProvider(cookie=cookie, node_path=str(self.node))
        factory = lambda: MediaRecorder(self.ffmpeg, self.ffprobe, Path(config.output_dir),
                                       segment_seconds=0 if config.single_file else config.segment_seconds)
        self.monitor = Monitor(config, provider, factory, self.events.put,
                               source_selector=lambda sources: select_recording_source(self.ffprobe, sources))
        self._controls(False)
        self.diagnostics.event("monitor_start", state="checking", monitor_enabled=True)
        self.monitor.start()
        self._monitor_started = True
        if self._autostart_pending:
            self._autostart_pending = False
            if not self.keep_window:
                self.root.after(150, self._auto_hide)

    def _auto_hide(self, remaining=20):
        if self.quitting:
            return
        if self.tray_ready:
            self._hide()
            self._automatically_hidden = self.root.state() == "withdrawn"
        elif remaining:
            self.root.after(250, lambda: self._auto_hide(remaining - 1))

    def _recover(self, folder: str, then=None):
        if self.recovering:
            return
        self.recovering = True
        self.diagnostics.event("recovery_start", state="recovering")
        self.toggle_button.configure(state="disabled")
        self.status.set("检查上次录制")
        self.detail.set("正在检查并恢复尚未收尾的分段…")
        def work():
            failed = False
            try:
                if self.ffmpeg.exists() and self.ffprobe.exists() and Path(folder).exists():
                    recover_recordings(self.ffmpeg, self.ffprobe, Path(folder))
                    for entry in Path(folder).iterdir():
                        manifest = entry / ".session.json"
                        if manifest.is_file() and manifest.stat().st_size < 1024 * 1024:
                            try:
                                state = json.loads(manifest.read_text(encoding="utf-8")).get("state")
                                failed = failed or state == "needs_recovery"
                            except (OSError, ValueError, TypeError):
                                pass
            except Exception:
                failed = True
            def done():
                self.diagnostics.event("recovery_error" if failed else "recovery_done",
                                       state="warning" if failed else "idle")
                self.recovering = False
                self.recovered.add(folder)
                self._controls(True)
                self.status.set("恢复检查完成" if not failed else "恢复检查未完成")
                self.detail.set("可以开启监控。原始安全分段会保留在录制文件夹。" if failed else "准备就绪，可以开启监控。")
                if then and not self.quitting:
                    then()
            self._post(done)
        threading.Thread(target=work, daemon=True, name="recording-recovery").start()

    def _advanced(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("高级设置")
        scale = float(self.root.tk.call("tk", "scaling")) / (96 / 72)
        dialog.geometry(f"{int(620 * scale)}x{int(365 * scale)}")
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=22)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="通常保持默认即可", font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(18, 14))
        ttk.Label(row, text="开播检测间隔（秒）").pack(side="left")
        interval = tk.StringVar(value=str(self.config.poll_seconds))
        ttk.Spinbox(row, from_=20, to=300, width=8, textvariable=interval).pack(side="right")
        ttk.Label(frame, text="抖音 Cookie（可选，仅在持续无法检测时填写）").pack(anchor="w")
        try:
            existing = load_cookie()
        except ValueError:
            existing = ""
        secret = tk.StringVar(value=existing)
        entry = ttk.Entry(frame, textvariable=secret, show="•")
        entry.pack(fill="x", pady=8)
        ttk.Label(frame, text="只粘贴你自己登录后获取的 Cookie 值。工具不会读取浏览器。\n保存在当前 Windows 用户的加密存储中，不会写入运行日志。", font=("Microsoft YaHei UI", 9), foreground="#64748b").pack(anchor="w", pady=(2, 14))
        ttk.Button(frame, text="查看登录配置步骤", command=lambda: self._cookie_help(dialog)).pack(anchor="w", pady=(0, 14))
        def save():
            try:
                seconds = int(interval.get())
                if not 20 <= seconds <= 300:
                    raise ValueError("检测间隔应为 20 至 300 秒。")
                save_cookie(secret.get().strip())
                self.config = replace(self._current_config(), poll_seconds=seconds)
                save_config(self.config)
            except Exception as exc:
                messagebox.showerror("设置未保存", str(exc), parent=dialog)
                return
            secret.set("")
            dialog.destroy()
        ttk.Button(frame, text="保存设置", command=save, style="Primary.TButton").pack(side="right")
        ttk.Button(frame, text="清除 Cookie", command=lambda: secret.set("")).pack(side="left")
        dialog.transient(self.root)
        dialog.grab_set()

    def _cookie_help(self, parent):
        import webbrowser
        dialog = tk.Toplevel(parent)
        dialog.title("只在本机配置抖音登录")
        scale = float(self.root.tk.call("tk", "scaling")) / (96 / 72)
        dialog.geometry(f"{int(650 * scale)}x{int(360 * scale)}")
        box = ttk.Frame(dialog, padding=24)
        box.pack(fill="both", expand=True)
        steps = (
            "1. 点击下方按钮，用你自己的浏览器正常登录抖音。\n\n"
            "2. 按 F12，打开「网络 / Network」，刷新抖音页面。\n\n"
            "3. 点一个发往 www.platform.example.invalid 的请求，在「请求标头 / Request Headers」找到 Cookie。\n\n"
            "4. 只复制 Cookie 这一项的值，粘贴到软件高级设置里，保存后再开启监控。\n\n"
            "遇到验证码请在浏览器正常完成。登录配置后仍需确认检测成功；Cookie 不保证能解决所有验证。请勿把 Cookie 发到聊天中。"
        )
        ttk.Label(box, text=steps, wraplength=int(590 * scale), justify="left").pack(anchor="w")
        ttk.Button(box, text="打开抖音登录", command=lambda: webbrowser.open("https://www.platform.example.invalid/")).pack(anchor="w", pady=(16, 0))
        dialog.transient(parent)
        dialog.grab_set()

    def _open_folder(self):
        try:
            folder = Path(self.output.get())
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except OSError:
            messagebox.showerror("无法打开", "保存文件夹暂不可访问。", parent=self.root)

    def _hide(self):
        if not self.tray_ready:
            self.detail.set("托盘正在准备，请稍后再收起窗口。")
            return
        if not self.smoke_report:
            try:
                self.config = self._current_config()
                save_config(self.config)
            except OSError:
                self.detail.set("设置未保存，请检查用户文件夹写入权限。")
        self.root.withdraw()
        self.diagnostics.event("window_hide")

    def _show(self):
        self.diagnostics.event("window_show")
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _quit(self):
        if self.quitting:
            return
        self.quitting = True
        self.diagnostics.event("safe_exit", state="exiting")
        if not self.smoke_report:
            try:
                save_config(self._current_config())
            except OSError:
                pass
        if self.monitor and self.monitor.alive:
            self.monitor.request_stop()
            self._show()
            self.status.set("正在安全退出")
            self.detail.set("正在结束检测并收尾视频，完成后会自动退出。")
            self.toggle_button.configure(state="disabled")

    def _smoke_hide(self):
        self._hide()
        self.smoke_hidden = self.root.state() == "withdrawn"

    def _smoke_capture(self):
        from PIL import ImageGrab
        try:
            self.root.update_idletasks()
            import ctypes
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            image = ImageGrab.grab(window=hwnd)
            self.smoke_report.parent.mkdir(parents=True, exist_ok=True)
            image.save(self.smoke_report.with_suffix(".png"))
        except OSError:
            pass

    def _smoke_finish(self):
        result = {"window": self.root.winfo_exists() == 1,
                  "window_restored": self.root.state() == "normal",
                  "tray_ready": self.tray_ready, "hide_to_tray": getattr(self, "smoke_hidden", False),
                  "saved_config_loaded": not self.first_launch,
                  "monitor_started": self._monitor_started,
                  "automatically_hidden": self._automatically_hidden}
        for name, path in (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe), ("node", self.node)):
            try:
                flag = "--version" if name == "node" else "-version"
                proc = subprocess.run([str(path), flag], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                result[name] = proc.returncode == 0
            except Exception:
                result[name] = False
        self.smoke_report.parent.mkdir(parents=True, exist_ok=True)
        self.smoke_report.write_text(json.dumps(result, indent=2), encoding="utf-8")
        self._quit()
