from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import Path
import sys


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def tool_paths() -> tuple[Path, Path, Path]:
    base = Path(sys._MEIPASS) / "tools" if getattr(sys, "frozen", False) else project_root() / "vendor"
    extension = ".exe" if os.name == "nt" else ""
    media = base / "ffmpeg"
    if os.name != "nt" and (media / "bin" / "ffmpeg").is_file():
        media = media / "bin"
    return (media / ("ffmpeg" + extension), media / ("ffprobe" + extension),
            base / "node" / ("node" + extension))


def setup_runtime(*, configure_dpi: bool = True):
    if os.name == "nt" and configure_dpi:
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
    ffmpeg, _, node = tool_paths()
    os.environ["PATH"] = str(node.parent) + os.pathsep + str(ffmpeg.parent) + os.pathsep + os.environ.get("PATH", "")
    # StreamGet's optional JS runtime lookup is then deterministic.
    os.environ["EXECJS_RUNTIME"] = "Node"


class SingleInstance:
    def __init__(self, identity: str):
        self.handle = None
        self.already_running = False
        if os.name == "nt":
            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.CreateMutexW.restype = ctypes.c_void_p
            api.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            self._api = api
            name = "Local\\DouyinTrayRecorder-" + hashlib.sha256(identity.encode()).hexdigest()[:24]
            self.handle = api.CreateMutexW(None, False, name)
            if not self.handle:
                raise OSError("无法建立程序单实例锁。")
            self.already_running = ctypes.get_last_error() == 183

    def close(self):
        if self.handle:
            self._api.CloseHandle.argtypes = [ctypes.c_void_p]
            self._api.CloseHandle(self.handle)
            self.handle = None
