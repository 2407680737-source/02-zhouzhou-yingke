from __future__ import annotations

import argparse
import json
import multiprocessing
from pathlib import Path
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description="舟舟映刻 · 8 路独立直播录制")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--design-preview", action="store_true")
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--quit-after", type=int, default=0)
    parser.add_argument("--preview-width", type=int, default=0)
    parser.add_argument("--preview-height", type=int, default=0)
    parser.add_argument("--preview-platform", choices=["native", "macos"], default="native")
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        from studio_app.macos_checks import run_checks
        target = Path.home() / "Library/Logs/舟舟映刻/component-check.json"
        return 0 if run_checks(target)["passed"] else 1
    if args.preview_platform != "native" and not args.design_preview:
        parser.error("--preview-platform requires --design-preview")
    from recorder_app.runtime import setup_runtime, project_root
    setup_runtime(configure_dpi=False)
    from PySide6.QtCore import QLockFile, QTimer, QUrl, QEvent, Qt
    from PySide6.QtGui import QIcon, QAction, QFont, QFontDatabase, QKeySequence
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuickControls2 import QQuickStyle
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QMenu, QMessageBox, QMenuBar
    from studio_app import PRODUCT_NAME, VERSION
    from studio_app.settings import Settings, Channel, settings_dir, load_settings
    from studio_app.core import Studio
    from studio_app.bridge import Bridge

    QQuickStyle.setStyle("Basic")
    class StudioApplication(QApplication):
        can_quit = False
        safe_quit_callback = None
        reopen_callback = None

        def event(self, event):
            if sys.platform == "darwin":
                if event.type() == QEvent.Type.Quit and not self.can_quit and self.safe_quit_callback:
                    self.safe_quit_callback()
                    event.ignore()
                    return True
                if (event.type() == QEvent.Type.ApplicationStateChange and
                        self.applicationState() == Qt.ApplicationState.ApplicationActive and self.reopen_callback):
                    QTimer.singleShot(0, self.reopen_callback)
            return super().event(event)

    app = StudioApplication(sys.argv[:1])
    app.setApplicationName(PRODUCT_NAME)
    app.setApplicationDisplayName(PRODUCT_NAME)
    app.setApplicationVersion(VERSION)
    app.setOrganizationName("Zhouzhou")
    app.setQuitOnLastWindowClosed(False)
    if sys.platform == "darwin":
        app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
        ui_font = QFontDatabase.systemFont(QFontDatabase.GeneralFont)
        ui_font.setFamilies([ui_font.family(), "PingFang SC"])
    else:
        font_root = project_root() / "studio_app" / "assets" / "fonts"
        QFontDatabase.addApplicationFont(str(font_root / "InterVariable.ttf"))
        QFontDatabase.addApplicationFont(str(font_root / "NotoSansSC.ttf"))
        ui_font = QFont()
        ui_font.setFamilies(["Inter Variable Text", "Noto Sans SC"])
    ui_font.setPixelSize(14)
    ui_font.setHintingPreference(QFont.PreferNoHinting)
    app.setFont(ui_font)
    folder = args.data_dir or settings_dir()
    folder.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(folder / "application.lock"))
    if not lock.tryLock(0):
        QMessageBox.information(None, PRODUCT_NAME, "应用已经运行，请通过托盘图标打开窗口。")
        return 0
    settings = load_settings(folder)
    studio = Studio(settings, folder)
    if args.design_preview:
        from types import SimpleNamespace
        from recorder_app.engine import Status
        names = ["主播 01", "主播 02", "主播 03", "主播 04", "主播 05", "主播 06", "主播 07", "主播 08"]
        seconds = [2178, 4325, 521, 8253, 1451, 0, 0, 0]
        settings.channels = [Channel(name, "https://live.platform.example.invalid/preview" + str(i)) for i, name in enumerate(names)]
        for i, channel in enumerate(settings.channels):
            live = i < 5
            studio.statuses[channel.id] = Status("recording" if live else "waiting", "设计预览，未进行真实录制。")
            size = [1280, 720] if i in (2, 4) else [540, 952]
            studio.monitors[channel.id] = SimpleNamespace(alive=True, recorded_seconds=seconds[i], folder="",
                recorder=SimpleNamespace(metadata={"actual_resolution": size, "actual_audio_codec": "aac"}))
    bridge = Bridge(studio, preview=args.design_preview)
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("bridge", bridge)
    engine.rootContext().setContextProperty("uiFont", ui_font)
    engine.rootContext().setContextProperty("platformIsMac", sys.platform == "darwin" or args.preview_platform == "macos")
    engine.rootContext().setContextProperty("productVersion", VERSION)
    engine.load(QUrl.fromLocalFile(str(project_root() / "studio_app" / "qml" / "Main.qml")))
    if not engine.rootObjects():
        return 2
    window = engine.rootObjects()[0]
    if args.design_preview:
        window.setTitle(PRODUCT_NAME + " · 界面预览")
        if args.preview_width and args.preview_height:
            window.setWidth(args.preview_width)
            window.setHeight(args.preview_height)
    icon_path = project_root() / "studio_app" / "assets" / "app.png"
    if not icon_path.is_file():
        icon_path = project_root() / "assets" / "app.png"
    icon = QIcon(str(icon_path))
    app.setWindowIcon(icon)
    tray_icon = icon
    if sys.platform == "darwin":
        tray_icon = QIcon(str(project_root() / "studio_app/assets/icons/record-light.svg"))
        tray_icon.setIsMask(True)
    tray = QSystemTrayIcon(tray_icon, app)
    tray.setToolTip(PRODUCT_NAME + " · 8 路直播录制")
    menu = QMenu()

    def show():
        window.showNormal()
        window.raise_()
        window.requestActivate()
    def reopen():
        if not studio.closing and (not window.isVisible() or window.isMinimized()):
            show()
    app.reopen_callback = reopen
    show_action = QAction("打开舟舟映刻", menu)
    show_action.triggered.connect(show)
    menu.addAction(show_action)
    menu.addSeparator()
    for label, callback in (("全部开启监控", bridge.startAll), ("全部停止并保存", bridge.stopAll)):
        action = QAction(label, menu)
        action.triggered.connect(callback)
        menu.addAction(action)
    menu.addSeparator()
    quit_action = QAction("安全退出", menu)
    menu.addAction(quit_action)
    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: show() if reason == QSystemTrayIcon.DoubleClick else None)
    tray.show()

    def hide():
        if sys.platform == "darwin" or QSystemTrayIcon.isSystemTrayAvailable():
            window.hide()
        else:
            bridge.toast.emit("系统托盘不可用，请保持窗口开启。")

    def quit_safely():
        if args.design_preview:
            tray.hide()
            app.can_quit = True
            app.quit()
            return
        if studio.closing:
            return
        try:
            studio.request_shutdown()
        except OSError:
            bridge.toast.emit("设置暂未保存，正在安全结束所有录制。")
        show()
        bridge.toast.emit("正在结束检测并安全保存所有通道，请稍候。")

    app.safe_quit_callback = quit_safely

    if sys.platform == "darwin":
        native_menu = QMenuBar()
        native_menu.setNativeMenuBar(True)
        application_menu = native_menu.addMenu(PRODUCT_NAME)
        about_action = QAction("关于" + PRODUCT_NAME, native_menu)
        about_action.setMenuRole(QAction.MenuRole.AboutRole)
        about_action.triggered.connect(lambda: QMessageBox.about(None, PRODUCT_NAME,
            f"{PRODUCT_NAME} {VERSION}\n8 路独立录制 · 整场保存 MP4"))
        application_menu.addAction(about_action)
        preferences = QAction("设置…", native_menu)
        preferences.setMenuRole(QAction.MenuRole.PreferencesRole)
        preferences.setShortcut(QKeySequence.StandardKey.Preferences)
        preferences.triggered.connect(lambda: (show(), window.setProperty("page", 2)))
        application_menu.addAction(preferences)
        native_quit = QAction("退出" + PRODUCT_NAME, native_menu)
        native_quit.setMenuRole(QAction.MenuRole.QuitRole)
        native_quit.setShortcut(QKeySequence.StandardKey.Quit)
        native_quit.triggered.connect(quit_safely)
        application_menu.addAction(native_quit)
        file_menu = native_menu.addMenu("文件")
        add_action = QAction("添加主播…", native_menu)
        add_action.setShortcut(QKeySequence.StandardKey.New)
        add_action.triggered.connect(lambda: (show(), window.setProperty("page", 0), bridge.showAddChannel()))
        file_menu.addAction(add_action)
        close_action = QAction("关闭窗口", native_menu)
        close_action.setShortcut(QKeySequence.StandardKey.Close)
        close_action.triggered.connect(window.close)
        file_menu.addAction(close_action)
        for label, callback in (("全部开启监控", bridge.startAll), ("全部停止并保存", bridge.stopAll),
                                ("打开录像文件夹", bridge.openOutput)):
            action = QAction(label, native_menu)
            action.triggered.connect(callback)
            file_menu.addAction(action)
        window_menu = native_menu.addMenu("窗口")
        window_menu.addAction("显示录制中心", lambda: (show(), window.setProperty("page", 0)))
        help_menu = native_menu.addMenu("帮助")
        help_menu.addAction("检测录制组件", bridge.runComponentCheck)
        bridge.componentCheckReady.connect(lambda message: QMessageBox.information(None, PRODUCT_NAME, message),
                                           Qt.ConnectionType.QueuedConnection)

    bridge.hideRequested.connect(hide)
    bridge.quitRequested.connect(quit_safely)
    quit_action.triggered.connect(quit_safely)

    def poll():
        bridge.refresh()
        if studio.closing and studio.all_stopped():
            tray.hide()
            app.can_quit = True
            app.quit()

    timer = QTimer(app)
    timer.timeout.connect(poll)
    timer.start(500)
    if not args.design_preview and settings.resume_on_launch:
        for channel in settings.channels:
            if channel.enabled:
                studio.start(channel.id)
    if args.screenshot:
        def capture():
            args.screenshot.parent.mkdir(parents=True, exist_ok=True)
            window.grabWindow().save(str(args.screenshot))
            args.screenshot.with_suffix(".json").write_text(json.dumps({
                "version": VERSION, "design_preview": args.design_preview,
                "width": window.width(), "height": window.height(), "channel_count": bridge.channelCount,
                "recording_count": bridge.recordingCount, "tray_available": QSystemTrayIcon.isSystemTrayAvailable(),
                "host_platform": sys.platform, "preview_platform": args.preview_platform,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        QTimer.singleShot(2200, capture)
    if args.quit_after:
        QTimer.singleShot(args.quit_after * 1000, quit_safely)
    result = app.exec()
    lock.unlock()
    return result


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
