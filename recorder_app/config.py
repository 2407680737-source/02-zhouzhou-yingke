from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


APP_NAME = "抖音直播录制"


def data_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local")) / "DouyinTrayRecorder"


@dataclass(frozen=True)
class AppConfig:
    link: str = "https://www.platform.example.invalid/user/EXAMPLE_PROFILE_01?from_tab_name=main"
    output_dir: str = str(Path.home() / "Videos" / APP_NAME)
    poll_seconds: int = 30
    segment_seconds: int = 600
    auto_monitor: bool = True
    single_file: bool = True

    def validate(self) -> None:
        if not self.link.strip():
            raise ValueError("请先粘贴主播主页或分享链接。")
        if not 20 <= self.poll_seconds <= 300:
            raise ValueError("检测间隔应在 20 至 300 秒之间。")
        if not 60 <= self.segment_seconds <= 3600:
            raise ValueError("安全分段应在 60 至 3600 秒之间。")
        if not isinstance(self.single_file, bool):
            raise ValueError("录制保存方式无效。")
        path = Path(self.output_dir)
        if not path.is_absolute():
            raise ValueError("请选择完整的保存文件夹路径。")
        path.mkdir(parents=True, exist_ok=True)
        test = path / f".write-test-{os.getpid()}"
        try:
            with test.open("x", encoding="utf-8") as handle:
                handle.write("ok")
        finally:
            test.unlink(missing_ok=True)


def load_config(folder: Path | None = None) -> AppConfig:
    try:
        raw = json.loads(((folder or data_dir()) / "config.json").read_text(encoding="utf-8"))
        valid = {key: value for key, value in raw.items() if key in AppConfig.__dataclass_fields__}
        cfg = AppConfig(**valid)
        if not isinstance(cfg.link, str) or not isinstance(cfg.output_dir, str):
            return AppConfig()
        if not isinstance(cfg.poll_seconds, int) or not 20 <= cfg.poll_seconds <= 300:
            return AppConfig()
        if not isinstance(cfg.segment_seconds, int) or not 60 <= cfg.segment_seconds <= 3600:
            return AppConfig()
        if not isinstance(cfg.single_file, bool):
            return AppConfig()
        return cfg
    except (OSError, ValueError, TypeError):
        return AppConfig()


def save_config(config: AppConfig, folder: Path | None = None) -> None:
    destination = folder or data_dir()
    destination.mkdir(parents=True, exist_ok=True)
    temp = destination / "config.json.tmp"
    temp.write_text(json.dumps(asdict(config), ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(destination / "config.json")


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _crypt(data: bytes, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Cookie 保护只支持 Windows。")
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    result = _Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    if decrypt:
        ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result))
    else:
        ok = crypt32.CryptProtectData(ctypes.byref(source), "DouyinTrayRecorder", None, None, None, 1, ctypes.byref(result))
    if not ok:
        raise OSError("无法使用当前 Windows 用户保护 Cookie。")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.WinDLL("kernel32").LocalFree(result.pbData)


def save_cookie(cookie: str, folder: Path | None = None) -> None:
    destination = folder or data_dir()
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / "cookie.dat"
    if not cookie:
        path.unlink(missing_ok=True)
        return
    if "\r" in cookie or "\n" in cookie:
        raise ValueError("Cookie 应为单行，请只粘贴 Cookie 请求头的值。")
    temp = destination / "cookie.dat.tmp"
    temp.write_bytes(base64.b64encode(_crypt(cookie.encode("utf-8"))))
    temp.replace(path)


def load_cookie(folder: Path | None = None) -> str:
    path = (folder or data_dir()) / "cookie.dat"
    if not path.exists():
        return ""
    try:
        return _crypt(base64.b64decode(path.read_bytes()), decrypt=True).decode("utf-8")
    except Exception as exc:
        raise ValueError("已保存的 Cookie 无法解密，请在高级设置重新粘贴或清除。") from exc
