"""Measure an uncertain live stream before claiming a resolution.

FFprobe stderr and commands contain signed URLs and must never be logged.
"""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess

from .platforms import ProbeError, StreamSource, choose_source, _transport_rank


_TIMEOUT = 8
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _rank(source: StreamSource) -> tuple[int, int, int]:
    quality = source.quality.lower()
    if quality in {"sd", "sd1", "standard", "sd2"}:
        rank = 0
    elif quality in {"hd", "hd1", "hd2", "high"}:
        rank = 1
    elif quality in {"origin", "od", "original", "full_hd1", "uhd", "uhd1"}:
        rank = 2
    elif quality in {"ld", "ld1", "low"}:
        rank = 4
    else:
        rank = 3
    return rank, _transport_rank(source), source.bitrate or 10**12


def _measure(ffprobe: Path, source: StreamSource) -> tuple[str, StreamSource | None]:
    """Return adequate metadata, confirmed missing AV, or an inconclusive failure."""
    command = [str(ffprobe), "-hide_banner", "-loglevel", "error", "-rw_timeout", "6000000",
               "-analyzeduration", "3000000", "-probesize", "2000000"]
    headers = []
    for name, value in source.headers.items():
        if any(c in str(name) + str(value) for c in "\r\n") or ":" in str(name):
            raise ProbeError("直播请求头格式错误，已停止连接。")
        headers.append(f"{name}: {value}\r\n")
    if headers:
        command += ["-headers", "".join(headers)]
    command += ["-i", source.url, "-show_entries", "stream=codec_type,width,height,bit_rate,sample_rate,channels",
                "-of", "json"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=_TIMEOUT,
                                creationflags=_NO_WINDOW, check=False)
        if result.returncode != 0:
            return "unknown", None
        raw = json.loads(result.stdout)
        streams = raw.get("streams")
        if not isinstance(streams, list):
            return "unknown", None
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if video is None or audio is None:
            return "missing_av", None
        # HLS can announce an AAC track before delivering usable audio packets.
        # Zero/unknown codec parameters do not establish an actual audio source.
        if int(audio.get("sample_rate", 0) or 0) <= 0 or int(audio.get("channels", 0) or 0) <= 0:
            return "missing_av", None
        width, height = int(video.get("width", 0)), int(video.get("height", 0))
        bitrate = int(video.get("bit_rate", 0) or 0)
        if width <= 0 or height <= 0:
            return "unknown", None
        return "measured", replace(source, width=width, height=height,
                                    bitrate=bitrate or source.bitrate)
    except (subprocess.TimeoutExpired, OSError, ValueError, TypeError, AttributeError):
        # In particular, do not propagate TimeoutExpired.command or stderr.
        return "unknown", None


def select_recording_source(ffprobe: Path, sources: list[StreamSource]) -> StreamSource:
    """Choose the smallest reliable adequate source, measuring at most four.

Known adequate SDK dimensions avoid a round trip. When SDK dimensions are absent,
try standard, high, then original, preferring FLV for each quality. If its codec
parameters or network fail, also try the same quality HLS when available. A measured
low-resolution source moves directly to the next quality. Four probes cap the
budget at 32 seconds. An inconclusive source remains explicitly unknown.
    """
    known = [s for s in sources if s.width > 0 and s.height > 0]
    adequate = [s for s in known if min(s.width, s.height) >= 480]
    if adequate:
        return choose_source(adequate)
    unknown = sorted((s for s in sources if s.url and not (s.width > 0 and s.height > 0)), key=_rank)
    groups: dict[int, list[StreamSource]] = {}
    for source in unknown:
        group = _rank(source)[0]
        groups.setdefault(group, []).append(source)
    measured, inconclusive = [], []
    attempts = 0
    for group in groups.values():
        primary = group[0]
        alternate = next((s for s in group if _transport_rank(s) != _transport_rank(primary)), None)
        for source in [primary, *([alternate] if alternate else [])]:
            if attempts >= 4:
                break
            attempts += 1
            state, result = _measure(ffprobe, source)
            if result:
                measured.append(result)
                if min(result.width, result.height) >= 480:
                    return result
                break
            elif state == "unknown":
                inconclusive.append(source)
        if attempts >= 4:
            break
    # If every sampled source was fully examined, choose the best actual source
    # even when it is below target. A failed probe remains explicitly unknown.
    if inconclusive:
        return choose_source(inconclusive)
    if measured or known:
        return choose_source([*known, *measured])
    if not groups:
        return choose_source(sources)
    raise ProbeError("当前直播源缺少可确认的画面或声音，稍后重试。")
