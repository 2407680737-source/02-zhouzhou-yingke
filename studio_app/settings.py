from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

MAX_CHANNELS = 8
_WRITE_LOCK = threading.RLock()


def settings_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "LiveRecorderStudio"
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "LiveRecorderStudio"


def default_output() -> str:
    return str(Path.home() / ("Movies" if sys.platform == "darwin" else "Videos") / "舟舟映刻")


@dataclass
class Channel:
    name: str
    link: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    enabled: bool = False


@dataclass
class Settings:
    output_dir: str = field(default_factory=default_output)
    channels: list[Channel] = field(default_factory=list)
    resume_on_launch: bool = True
    reduce_motion: bool = False


def load_settings(folder: Path | None = None) -> Settings:
    destination = folder or settings_dir()
    try:
        data = json.loads((destination / "settings.json").read_text(encoding="utf-8"))
        channels = []
        seen = set()
        for item in data.get("channels", [])[:MAX_CHANNELS]:
            if not isinstance(item, dict):
                continue
            identity = item.get("id", "")
            if not isinstance(identity, str) or len(identity) != 32 or any(c not in "0123456789abcdef" for c in identity) or identity in seen:
                continue
            if not isinstance(item.get("name"), str) or not isinstance(item.get("link"), str):
                continue
            seen.add(identity)
            channels.append(Channel(item["name"][:60], item["link"][:4096], identity, item.get("enabled") is True))
        output = data.get("output_dir", default_output())
        if not isinstance(output, str) or not Path(output).is_absolute():
            output = default_output()
        return Settings(output, channels, data.get("resume_on_launch", True) is True,
                        data.get("reduce_motion", False) is True)
    except (OSError, ValueError, TypeError, AttributeError):
        return Settings()


def save_settings(settings: Settings, folder: Path | None = None) -> None:
    destination = folder or settings_dir()
    destination.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK:
        temporary = destination / ("settings." + uuid.uuid4().hex + ".tmp")
        try:
            temporary.write_text(json.dumps({"schema": 1, **asdict(settings)}, ensure_ascii=False, indent=2), encoding="utf-8")
            for attempt in range(6):
                try:
                    temporary.replace(destination / "settings.json")
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(.05 * (attempt + 1))
        finally:
            temporary.unlink(missing_ok=True)
