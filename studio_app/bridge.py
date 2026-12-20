from __future__ import annotations

from pathlib import Path
import shutil
import threading

from PySide6.QtCore import QObject, Signal, Slot, Property, QAbstractListModel, QModelIndex, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog

from .core import Studio
from .settings import MAX_CHANNELS
from recorder_app.platforms import ProbeError


class ChannelModel(QAbstractListModel):
    KEYS = ["channelId", "number", "name", "initial", "link", "state", "statusLabel", "message", "elapsed",
            "seconds", "resolution", "audio", "active", "isRecording", "isBusy", "outputFolder", "sessionFolder"]

    def __init__(self):
        super().__init__()
        self.rows = []

    def roleNames(self):
        return {Qt.UserRole + i + 1: key.encode() for i, key in enumerate(self.KEYS)}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role):
        key = role - Qt.UserRole - 1
        if index.isValid() and 0 <= key < len(self.KEYS) and index.row() < len(self.rows):
            return self.rows[index.row()].get(self.KEYS[key])
        return None

    def update(self, rows):
        if [r["channelId"] for r in rows] != [r["channelId"] for r in self.rows]:
            self.beginResetModel()
            self.rows = rows
            self.endResetModel()
            return
        for i, row in enumerate(rows):
            changed = [Qt.UserRole + k + 1 for k, key in enumerate(self.KEYS) if row.get(key) != self.rows[i].get(key)]
            self.rows[i] = row
            if changed:
                self.dataChanged.emit(self.index(i), self.index(i), changed)


class Bridge(QObject):
    changed = Signal()
    selectedChanged = Signal()
    toast = Signal(str)
    quitRequested = Signal()
    hideRequested = Signal()
    filesChanged = Signal()
    addRequested = Signal()
    componentCheckReady = Signal(str)

    @Slot()
    def runComponentCheck(self):
        if getattr(self, "_component_check_running", False):
            return
        self._component_check_running = True
        self.toast.emit("正在检查录制组件，请稍候。")
        def check():
            from .macos_checks import run_checks
            destination = Path.home() / "Library/Logs/舟舟映刻/component-check.json"
            try:
                result = run_checks(destination)
                message = ("录制组件检查通过。" if result["passed"] else "录制组件检查未通过，请保留检测文件。")
                self.componentCheckReady.emit(message + "\n" + str(destination))
            except OSError:
                self.componentCheckReady.emit("检测文件未能保存，请检查用户文件夹是否可写。")
            finally:
                self._component_check_running = False
        threading.Thread(target=check, daemon=True).start()

    @Slot()
    def showAddChannel(self):
        if self.studio.closing:
            return
        if len(self.studio.settings.channels) >= MAX_CHANNELS and not self.preview:
            self.toast.emit("8 个通道已全部添加。")
            return
        self.addRequested.emit()

    def __init__(self, studio: Studio, *, preview=False):
        super().__init__()
        self.studio = studio
        self.preview = preview
        self.model = ChannelModel()
        self._selected = studio.settings.channels[0].id if studio.settings.channels else ""
        self._rows = []
        self._files = []
        self._filter = "all"
        self.refresh()

    @Property(QObject, constant=True)
    def channelModel(self):
        return self.model

    @Property(bool, constant=True)
    def isPreview(self):
        return self.preview

    @Property(str, notify=selectedChanged)
    def selectedId(self):
        return self._selected

    @Property("QVariantMap", notify=selectedChanged)
    def selected(self):
        return next((r for r in self._rows if r["channelId"] == self._selected), {})

    @Property(int, notify=changed)
    def channelCount(self):
        return len(self._rows)

    @Property(int, notify=changed)
    def recordingCount(self):
        return sum(r["isRecording"] for r in self._rows)

    @Property(int, notify=changed)
    def waitingCount(self):
        return sum(r["active"] and not r["isRecording"] for r in self._rows)

    @Property(str, notify=changed)
    def outputDirectory(self):
        return self.studio.settings.output_dir

    @Property(bool, notify=changed)
    def reduceMotion(self):
        return self.studio.settings.reduce_motion

    @Property(bool, notify=changed)
    def resumeOnLaunch(self):
        return self.studio.settings.resume_on_launch

    @Property(bool, notify=changed)
    def closing(self):
        return self.studio.closing

    @Property("QVariantList", notify=filesChanged)
    def recentFiles(self):
        return self._files

    def refresh(self):
        self._rows = self.studio.snapshot()
        visible = [r for r in self._rows if self._filter == "all" or
                   (self._filter == "recording" and r["isRecording"]) or
                   (self._filter == "waiting" and not r["isRecording"])]
        self.model.update(visible)
        self.changed.emit()
        self.selectedChanged.emit()

    def _run(self, action):
        if self.preview:
            self.toast.emit("这是界面预览，未启动真实录制。")
            return False
        try:
            action()
            self.refresh()
            return True
        except (ValueError, ProbeError, OSError, StopIteration) as error:
            message = str(error) if isinstance(error, (ValueError, ProbeError)) else "操作未完成，请检查保存位置。"
            self.toast.emit(message)
            return False

    @Slot(str)
    def selectChannel(self, identity):
        self._selected = identity
        self.selectedChanged.emit()

    @Slot(str)
    def setFilter(self, value):
        if value in {"all", "recording", "waiting"}:
            self._filter = value
            self.refresh()

    @Slot(str, str, result=bool)
    def addChannel(self, name, link):
        def action():
            self._selected = self.studio.add(name, link)
        return self._run(action)

    @Slot(str)
    def toggleChannel(self, identity):
        self._run(lambda: self.studio.stop(identity) if self.studio.active(identity) else self.studio.start(identity))

    @Slot()
    def startAll(self):
        self._run(lambda: [self.studio.start(c.id) for c in self.studio.settings.channels])

    @Slot()
    def stopAll(self):
        self._run(lambda: [self.studio.stop(c.id) for c in self.studio.settings.channels])

    @Slot()
    def removeSelected(self):
        def action():
            self.studio.remove(self._selected)
            self._selected = self.studio.settings.channels[0].id if self.studio.settings.channels else ""
        self._run(action)

    @Slot(str)
    def updateSelectedLink(self, value):
        if self._selected and value != self.selected.get("link"):
            self._run(lambda: self.studio.update_link(self._selected, value))

    @Slot()
    def chooseOutput(self):
        if any(self.studio.active(c.id) for c in self.studio.settings.channels):
            self.toast.emit("请先停止所有通道并等待保存完成，再更换保存位置。")
            return
        folder = QFileDialog.getExistingDirectory(None, "选择保存位置", self.outputDirectory)
        if folder:
            self.studio.settings.output_dir = folder
            self.studio.save()
            self.refresh()

    @Slot()
    def openOutput(self):
        folder = Path(self.selected.get("outputFolder", self.outputDirectory))
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    @Slot(bool)
    def setReduceMotion(self, value):
        self.studio.settings.reduce_motion = value
        self.studio.save()
        self.changed.emit()

    @Slot(bool)
    def setResumeOnLaunch(self, value):
        self.studio.settings.resume_on_launch = value
        self.studio.save()
        self.changed.emit()

    @Slot()
    def refreshFiles(self):
        files = []
        for channel in self.studio.settings.channels:
            root = self.studio.output_for(channel)
            if not root.exists():
                continue
            def add_file(file):
                if file.name.startswith(".") or ".tmp" in file.name or not file.is_file() or file.is_symlink():
                    return
                stat = file.stat()
                files.append({"name": channel.name, "fileName": file.name, "path": str(file),
                              "size": f"{stat.st_size / 1024 / 1024:.1f} MB", "time": stat.st_mtime})
            for file in root.glob("*.mp4"):
                add_file(file)
            for session in sorted(root.iterdir(), reverse=True)[:100]:
                if session.is_dir() and not session.is_symlink() and not session.name.startswith("."):
                    for file in session.glob("*.mp4"):
                        add_file(file)
        self._files = sorted(files, key=lambda f: f["time"], reverse=True)[:100]
        self.filesChanged.emit()

    @Slot(str)
    def openFile(self, value):
        if any(row["path"] == value for row in self._files):
            QDesktopServices.openUrl(QUrl.fromLocalFile(value))

    @Slot()
    def safeQuit(self):
        self.quitRequested.emit()

    @Slot()
    def hideWindow(self):
        self.hideRequested.emit()
