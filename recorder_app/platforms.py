"""Conservative Douyin adapter. Remote failures are never treated as going offline.

StreamGet owns live-room signing/parsing. Profile handling is kept here because a
profile secUID is not a live-room web_rid. No browser credentials are read.
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import json
import multiprocessing
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit, urlunsplit


@dataclass
class StreamSource:
    url: str
    width: int = 0
    height: int = 0
    bitrate: int = 0
    quality: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class LiveInfo:
    is_live: bool
    anchor_name: str = "主播"
    room_id: str = ""
    title: str = ""
    sources: list[StreamSource] = field(default_factory=list)
    detail: str = ""
    diagnostics: list[dict] = field(default_factory=list, repr=False)


class ProbeError(Exception):
    """A safe, user-visible error without URLs, cookies or server response text."""

    def __init__(self, message: str, diagnostics: list[dict] | None = None):
        if isinstance(message, ProbeError) and diagnostics is None:
            diagnostics = message.diagnostics
        super().__init__(str(message))
        self.diagnostics = _safe_diagnostics(diagnostics or [])


_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
_HOSTS = frozenset({
    "platform.example.invalid", "www.platform.example.invalid", "live.platform.example.invalid", "v.platform.example.invalid",
    "m.platform.example.invalid", "profile.example.invalid", "www.profile.example.invalid",
    "share.example.invalid", "www.share.example.invalid", "webcast.share.example.invalid",
})
_PROFILE_RE = re.compile(r"^/(?:user|share/user)/([A-Za-z0-9_-]{6,200})/?$")
_MAX_BODY = 8 * 1024 * 1024
_PROBE_TIMEOUT = 35.0


def _safe_diagnostics(rows: list[dict]) -> list[dict]:
    safe = []
    stages = {"直播分享状态查询", "直播间状态查询", "主播资料查询", "分享链接读取", "主播页面读取"}
    kinds = {"empty", "json", "html_or_script", "text"}
    for row in rows[-12:] if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("host") not in _HOSTS:
            continue
        safe.append({"host": row["host"],
                     "path_category": row.get("path_category") if row.get("path_category") in stages else "未知",
                     "http_status": _int(row.get("http_status")),
                     "content_kind": row.get("content_kind") if row.get("content_kind") in kinds else "未知",
                     "bytes": min(_MAX_BODY, _int(row.get("bytes"))),
                     "json_keys": [key for key in row.get("json_keys", [])[:12]
                                   if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_]{1,40}", key)]
                     if isinstance(row.get("json_keys"), list) else []})
    return safe


def normalize_link(text: str) -> str:
    """Accept a copied share message, not arbitrary hosts or credential URLs."""
    match = re.search(r"https?://[^\s<>\"'，。！；）)]+", str(text).strip())
    if not match:
        raise ProbeError("请输入完整的抖音主页、直播间或分享链接。")
    url = match.group(0).rstrip(".,;!】]}")
    _validate_platform_url(url)
    parts = urlsplit(url)
    return urlunsplit(("https", parts.netloc, parts.path, parts.query, parts.fragment))


def _validate_platform_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or parts.hostname not in _HOSTS
                or parts.username or parts.password or parts.port not in (None, 80, 443)):
            raise ValueError()
    except (ValueError, TypeError):
        raise ProbeError("链接必须来自抖音的主页或分享域名。") from None


def _sanitize_aliases(raw: dict | None) -> dict[str, str]:
    return {
        str(sec): str(alias) for sec, alias in (raw or {}).items()
        if re.fullmatch(r"[A-Za-z0-9_-]{6,200}", str(sec))
        and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", str(alias))
    } if isinstance(raw, dict) else {}


def _bundled_profile_aliases() -> dict[str, str]:
    try:
        data = json.loads(Path(__file__).with_name("profile_aliases.json").read_text(encoding="utf-8"))
        profiles = data.get("profiles", [])
        raw = {p["sec_uid"]: p["unique_id"] for p in profiles if isinstance(p, dict)
               and isinstance(p.get("sec_uid"), str) and isinstance(p.get("unique_id"), str)}
        return _sanitize_aliases(raw)
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def choose_source(sources: list[StreamSource], min_short_side: int = 480) -> StreamSource:
    """Smallest *measured* adequate stream; never infer pixels from quality labels."""
    usable = [s for s in sources if s.url]
    if not usable:
        raise ProbeError("主播正在直播，但暂时没有取得可录制的音视频源。")
    known = [s for s in usable if s.width > 0 and s.height > 0]
    adequate = [s for s in known if min(s.width, s.height) >= min_short_side]
    if adequate:
        return min(adequate, key=lambda s: (s.width * s.height, _transport_rank(s), s.bitrate or 10**12))
    unknown = [s for s in usable if not (s.width > 0 and s.height > 0)]
    if unknown:
        # SD is a fallback label, not a claim that 480 pixels are available.
        def fallback_rank(s: StreamSource) -> tuple[int, int, int]:
            q = s.quality.lower()
            rank = {"sd": 0, "sd1": 0, "standard": 0, "hd": 1, "hd1": 1,
                    "full_hd1": 2, "origin": 3, "od": 3, "ld": 4}.get(q, 2)
            return rank, _transport_rank(s), s.bitrate or 10**12
        return min(unknown, key=fallback_rank)
    return max(known, key=lambda s: (min(s.width, s.height), s.width * s.height))


def _transport_rank(source: StreamSource) -> int:
    path = urlsplit(source.url).path.lower()
    return 0 if path.endswith(".flv") else 1 if path.endswith(".m3u8") else 2


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _object(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and len(value) <= _MAX_BODY:
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, dict) else {}
        except (ValueError, TypeError):
            pass
    return {}


def _walk(value: Any, depth: int = 0):
    if depth > 18:
        return
    if isinstance(value, dict):
        yield value
        for child in value.values():
            if isinstance(child, str) and child[:1] in ("{", "["):
                try:
                    child = json.loads(child)
                except ValueError:
                    continue
            yield from _walk(child, depth + 1)
    elif isinstance(value, list):
        for child in value[:500]:
            yield from _walk(child, depth + 1)


def _payloads(page: str) -> list[dict]:
    """Read JSON bootstraps, including URI-encoded RENDER_DATA and RSC strings."""
    payloads: list[dict] = []
    for script in re.findall(r"<script\b[^>]*>(.*?)</script>", page, re.S | re.I):
        text = unquote(html.unescape(script.strip()))
        # Decode either a JSON object or a JSON string supplied to a JS push.
        decoder = json.JSONDecoder()
        attempts = 0
        for match in re.finditer(r'[\[{\"]', text):
            attempts += 1
            if attempts > 100:
                break
            try:
                obj, _ = decoder.raw_decode(text[match.start():])
                if isinstance(obj, str):
                    obj = _object(obj)
                if isinstance(obj, (dict, list)) and obj:
                    payloads.extend(_walk(obj))
                    break
            except ValueError:
                continue
    return payloads


def _find_profile(payloads: list[dict], sec_uid: str) -> dict | None:
    # The selected user must match the requested account, never a recommended user.
    for data in payloads:
        for item in _walk(data):
            identity = item.get("sec_uid", item.get("secUid", item.get("sec_user_id")))
            if identity == sec_uid and any(k in item for k in ("nickname", "unique_id", "uniqueId", "live_status", "liveStatus")):
                return item
    return None


def _profile_target(user: dict) -> tuple[str, str]:
    """Prefer current web room ID; unique_id is StreamGet's documented fallback."""
    room_data = _object(user.get("room_data", user.get("roomData")))
    for item in [user, *_walk(room_data)]:
        web_rid = item.get("web_rid", item.get("webRid"))
        if isinstance(web_rid, (str, int)) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(web_rid)):
            return str(web_rid), "web_rid"
    unique_id = user.get("unique_id", user.get("uniqueId"))
    if isinstance(unique_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", unique_id):
        return unique_id, "unique_id"
    return "", ""


def _reflow_ids(url: str) -> tuple[str, str] | None:
    """A live share's room_id is an internal ID, not a web_rid or a profile."""
    parts = urlsplit(url)
    match = re.fullmatch(r"/(?:douyin/)?(?:webcast/reflow|reflow|share/live)/(\d{5,30})/?", parts.path)
    sec_uid = parse_qs(parts.query).get("sec_user_id", [""])[0]
    if match and re.fullmatch(r"[A-Za-z0-9_-]{6,200}", sec_uid):
        return match.group(1), sec_uid
    return None


def _request_stage(url: str) -> str:
    parts = urlsplit(url)
    if "reflow/info" in parts.path:
        return "直播分享状态查询"
    if "/web/enter" in parts.path:
        return "直播间状态查询"
    if "/profile/" in parts.path or "/web/api/v2/user/info/" in parts.path:
        return "主播资料查询"
    return "分享链接读取" if parts.hostname == "v.platform.example.invalid" else "主播页面读取"


def _extract_sources(room: dict) -> list[StreamSource]:
    stream = _object(room.get("stream_url", room.get("streamUrl")))
    core = _object(stream.get("live_core_sdk_data", stream.get("liveCoreSdkData")))
    pull = _object(core.get("pull_data", core.get("pullData")))
    data = _object(pull.get("stream_data", pull.get("streamData")))
    sources: list[StreamSource] = []
    seen: set[str] = set()
    headers = {"User-Agent": _UA, "Referer": "https://live.platform.example.invalid/"}

    def add(url: Any, quality: str, metadata: dict | None = None) -> None:
        if not isinstance(url, str) or url in seen:
            return
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
                return
        except ValueError:
            return
        metadata = metadata or {}
        width = _int(metadata.get("vwidth", metadata.get("width", 0)))
        height = _int(metadata.get("vheight", metadata.get("height", 0)))
        # Do not turn names such as HD into made-up dimensions.
        seen.add(url)
        sources.append(StreamSource(url, width, height,
                                    _int(metadata.get("vbitrate", metadata.get("bitrate", 0))),
                                    str(quality), dict(headers)))

    for quality, item in _object(data.get("data")).items():
        main = _object(_object(item).get("main"))
        metadata = _object(main.get("sdk_params"))
        # SDK data preserves exact quality-to-dimension associations.
        # Preserve both transports: one can stall while the other remains live.
        add(main.get("hls"), str(quality), metadata)
        add(main.get("flv"), str(quality), metadata)
    for key in ("hls_pull_url_map", "hlsPullUrlMap", "flv_pull_url", "flvPullUrl"):
        for quality, url in _object(stream.get(key)).items():
            add(url, str(quality))
    return sources


def _room_info(raw: dict, room_id: str, anchor: str = "主播") -> LiveInfo:
    """The raw public API lets us reject unknown status, unlike permissive defaults."""
    if not isinstance(raw, dict) or raw.get("status_code", 0) != 0:
        raise ProbeError("直播状态查询未返回有效数据（ROOM_RESPONSE），稍后自动重试。")
    data = _object(raw.get("data"))
    rooms = data.get("data")
    room = rooms[0] if isinstance(rooms, list) and rooms and isinstance(rooms[0], dict) else data.get("room")
    if not isinstance(room, dict):
        raise ProbeError("直播状态查询没有返回直播间资料（ROOM_EMPTY），稍后自动重试。")
    user = _object(data.get("user")) or _object(room.get("owner"))
    anchor = str(user.get("nickname") or room.get("anchor_name") or anchor)
    status = room.get("status")
    if status == 4:
        return LiveInfo(False, anchor, room_id, detail="已确认主播未开播。")
    if status != 2:
        code = str(status) if isinstance(status, int) else "未知"
        raise ProbeError(f"直播间状态暂时无法确认（ROOM_STATUS {code}），稍后自动重试。")
    sources = _extract_sources(room)
    selected = choose_source(sources)
    if selected.width and selected.height:
        short = min(selected.width, selected.height)
        detail = f"源分辨率 {selected.width}×{selected.height}"
        if short < 480:
            detail += "（当前源低于 480P，不会放大伪装清晰度）"
    else:
        detail = "平台未提供可靠分辨率；录制后以实际视频信息为准。"
    return LiveInfo(True, anchor, room_id, str(room.get("title") or ""), sources, detail)


class _Resolver:
    """All network work lives in a disposable worker with a hard outer deadline."""
    def __init__(self, cookie: str = "", profile_aliases: dict[str, str] | None = None):
        self.cookie = cookie
        self.diagnostics: list[dict] = []
        # Public account names/IDs learned from a verified public profile. These
        # are routing hints, never credentials, and must still pass API identity
        # verification on every probe before either recording or going offline.
        self.profile_aliases = _sanitize_aliases(profile_aliases) if profile_aliases is not None else _bundled_profile_aliases()
        self.headers = {"User-Agent": _UA, "Referer": "https://www.platform.example.invalid/", "Accept-Language": "zh-CN,zh;q=0.9",
                        "Cache-Control": "no-cache"}
        if cookie:
            self.headers["Cookie"] = cookie

    def _record_response(self, url: str, status: int, body: bytes = b"") -> None:
        kind, keys = "empty", []
        text = body.lstrip()
        if text:
            kind = "html_or_script" if text[:1] == b"<" else "text"
            try:
                data = json.loads(body)
                kind = "json"
                if isinstance(data, dict):
                    # Key names only; values may contain signatures or tokens.
                    keys = [str(k)[:40] for k in list(data)[:12]]
            except (ValueError, UnicodeDecodeError):
                pass
        self.diagnostics.append({"host": urlsplit(url).hostname,
                                 "path_category": _request_stage(url), "http_status": status,
                                 "content_kind": kind, "bytes": len(body), "json_keys": keys})
        del self.diagnostics[:-12]

    async def _fetch(self, url: str, headers: dict | None = None) -> tuple[str, str]:
        import httpx
        try:
            return await self._fetch_checked(url, headers)
        except httpx.HTTPError as exc:
            safe_types = {"ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "ConnectError",
                          "ReadError", "WriteError", "RemoteProtocolError", "LocalProtocolError", "ProxyError"}
            kind = type(exc).__name__
            kind = kind if kind in safe_types else "NetworkError"
            raise ProbeError(f"{_request_stage(url)}失败（{kind}），稍后自动重试。") from None

    async def _fetch_checked(self, url: str, headers: dict | None = None) -> tuple[str, str]:
        import httpx
        _validate_platform_url(url)
        initial = urlsplit(url)
        url = urlunsplit(("https", initial.netloc, initial.path, initial.query, initial.fragment))
        request_headers = dict(headers or self.headers)
        # A Cookie entered for platform.example.invalid is never forwarded to another domain.
        async with httpx.AsyncClient(timeout=httpx.Timeout(9, connect=5), verify=True,
                                     follow_redirects=False, trust_env=True) as client:
            for _ in range(6):
                _validate_platform_url(url)
                host = urlsplit(url).hostname or ""
                if host != "platform.example.invalid" and not host.endswith(".platform.example.invalid"):
                    request_headers = {k: v for k, v in request_headers.items() if k.lower() != "cookie"}
                elif self.cookie:
                    # Upstream only honours supplied cookies containing ttwid;
                    # honour the user's complete value even if that key is absent.
                    request_headers = {k: v for k, v in request_headers.items() if k.lower() != "cookie"}
                    request_headers["Cookie"] = self.cookie
                async with client.stream("GET", url, headers=request_headers) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        self._record_response(url, response.status_code)
                        location = response.headers.get("location")
                        if not location:
                            raise ProbeError("抖音分享链接跳转失败，请重新复制主播主页链接。")
                        url = urljoin(url, location)
                        _validate_platform_url(url)
                        if urlsplit(url).scheme != "https":
                            raise ProbeError("抖音链接跳转到非加密地址，已停止连接，请重新复制主页链接。")
                        continue
                    if response.status_code != 200:
                        self._record_response(url, response.status_code)
                        raise ProbeError(f"{_request_stage(url)}失败（HTTP {response.status_code}），稍后自动重试。")
                    chunks, total = [], 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > _MAX_BODY:
                            raise ProbeError("抖音返回内容过大，请稍后重试。")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    self._record_response(url, response.status_code, body)
                    return url, body.decode("utf-8", errors="replace")
        raise ProbeError("抖音分享链接跳转次数过多，请重新复制主播主页链接。")

    async def _public_profile(self, sec_uid: str) -> dict | None:
        api = "https://www.profile.example.invalid/web/api/v2/user/info/?" + urlencode({"sec_uid": sec_uid})
        _, body = await self._fetch(api)
        raw = _object(body)
        user = _object(raw.get("user_info"))
        if raw.get("status_code") != 0 or user.get("sec_uid") != sec_uid:
            return None
        alias = str(user.get("unique_id") or "").strip()
        if not alias or alias == "0":
            alias = str(user.get("short_id") or "").strip()
        if alias == "0" or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", alias):
            return None
        # This public endpoint supplies the account alias, not authoritative
        # current live state. The room query must independently match secUID.
        return {"sec_uid": sec_uid, "unique_id": alias, "nickname": user.get("nickname") or "主播",
                "_public_alias_fallback": True}

    async def _profile(self, url: str, sec_uid: str, page: str = "") -> tuple[dict, str]:
        alias = self.profile_aliases.get(sec_uid)
        if alias:
            return {"sec_uid": sec_uid, "unique_id": alias, "_public_alias_fallback": True}, sec_uid
        if page:
            user = _find_profile(_payloads(page), sec_uid)
            if user:
                return user, sec_uid
        try:
            public_user = await self._public_profile(sec_uid)
            if public_user:
                return public_user, sec_uid
        except ProbeError:
            # A retired/unavailable public endpoint must not block the remaining
            # checked HTML and signed profile routes.
            pass
        if not page:
            _, page = await self._fetch(url)
        user = _find_profile(_payloads(page), sec_uid)
        if user:
            return user, sec_uid
        # Signed profile lookup is intentionally isolated behind the pinned
        # StreamGet version. It is an unofficial platform endpoint.
        from streamget.platforms.douyin.ab_sign import ab_sign
        params = {"device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
                  "sec_user_id": sec_uid, "publish_video_strategy_type": "2", "pc_client_type": "1",
                  "version_code": "170400", "version_name": "17.4.0", "cookie_enabled": "true",
                  "browser_language": "zh-CN", "browser_platform": "Win32", "browser_name": "Chrome",
                  "browser_version": "141.0.0.0", "browser_online": "true", "engine_name": "Blink",
                  "engine_version": "141.0.0.0", "os_name": "Windows", "os_version": "10"}
        query = urlencode(params)
        signed = ab_sign(query, _UA)
        api = "https://www.platform.example.invalid/aweme/v1/web/user/profile/other/?" + query + "&a_bogus=" + signed
        _, body = await self._fetch(api)
        raw = _object(body)
        if raw.get("status_code", 0) == 0:
            user = _find_profile([raw], sec_uid)
            if user:
                return user, sec_uid
        # The mobile share page is an independent bootstrap format.
        _, body = await self._fetch("https://www.profile.example.invalid/share/user/" + sec_uid)
        user = _find_profile(_payloads(body), sec_uid)
        if user:
            return user, sec_uid
        raise ProbeError("程序暂未读取到主播状态；会自动重试。可检查网络，必要时尝试高级设置登录配置或直播间链接。")

    async def probe(self, link: str) -> LiveInfo:
        from streamget import DouyinLiveStream
        import streamget.platforms.douyin.live_stream as douyin_module
        url = normalize_link(link)
        parts = urlsplit(url)
        page = ""
        if parts.hostname == "v.platform.example.invalid":
            url, page = await self._fetch(url)
            parts = urlsplit(url)
        match = _PROFILE_RE.fullmatch(parts.path)
        anchor = "主播"
        expected_sec_uid = ""
        require_identity = False
        reflow = _reflow_ids(url)
        if reflow:
            room_id, expected_sec_uid = reflow
            # Do not send share tracking parameters to the room endpoint.
            url = "https://webcast.share.example.invalid/webcast/reflow/" + room_id + "/?" + urlencode({"sec_user_id": expected_sec_uid})
        elif match:
            user, _ = await self._profile(url, match.group(1), page)
            expected_sec_uid = match.group(1)
            require_identity = bool(user.get("_public_alias_fallback"))
            anchor = str(user.get("nickname") or anchor)
            live_status = user.get("live_status", user.get("liveStatus"))
            if live_status == 0:
                return LiveInfo(False, anchor, detail="已确认主播主页显示未开播。")
            room_id, _ = _profile_target(user)
            if not room_id:
                raise ProbeError("已找到主播主页，但暂时无法取得直播间。稍后自动重试。")
            url = "https://live.platform.example.invalid/" + room_id
        elif parts.hostname == "live.platform.example.invalid" and re.fullmatch(r"/[A-Za-z0-9_.-]{1,100}/?", parts.path):
            room_id = parts.path.strip("/")
        else:
            # A room share reflow URL can contain a sec_user_id; resolve its
            # profile anew instead of pinning a room_id that may have ended.
            sec_uid = parse_qs(parts.query).get("sec_user_id", [""])[0]
            if sec_uid and re.fullmatch(r"[A-Za-z0-9_-]{6,200}", sec_uid):
                return await self.probe("https://www.platform.example.invalid/user/" + sec_uid)
            raise ProbeError("该分享链接没有指向主播主页或直播间，请重新复制主播主页链接。")

        async def safe_req(request_url, **kwargs):
            _, body = await self._fetch(request_url, kwargs.get("headers"))
            return body

        # StreamGet's default HTTP helper disables TLS verification, follows
        # arbitrary redirects, and returns exception text as data. The worker
        # substitutes a checked transport while keeping its public parser API.
        with contextlib.ExitStack() as stack:
            original = douyin_module.async_req
            douyin_module.async_req = safe_req
            stack.callback(setattr, douyin_module, "async_req", original)
            live = DouyinLiveStream(cookies=self.cookie or None)
            if reflow:
                # The library's URL resolver performs a second unrestricted
                # redirect request. We already validated this share, so provide
                # only its parsed IDs and keep all real requests on safe_req.
                utils = douyin_module.DouyinUtils
                original_ids = utils.get_sec_user_id
                async def validated_ids(*args, **kwargs):
                    return reflow
                utils.get_sec_user_id = staticmethod(validated_ids)
                stack.callback(setattr, utils, "get_sec_user_id", staticmethod(original_ids))
                try:
                    raw = await live.fetch_app_stream_data(url, process_data=False)
                except json.JSONDecodeError:
                    raise ProbeError("直播分享查询未返回可解析数据（ROOM_JSON），稍后自动重试。") from None
            else:
                try:
                    raw = await live.fetch_web_stream_data(url, process_data=False)
                except json.JSONDecodeError:
                    raise ProbeError("直播间查询未返回可解析数据（ROOM_JSON），稍后自动重试。") from None
        if expected_sec_uid:
            data = _object(_object(raw).get("data"))
            identities = [_object(data.get("user"))]
            rooms = data.get("data")
            if isinstance(rooms, list) and rooms:
                identities.append(_object(_object(rooms[0]).get("owner")))
            identities.append(_object(_object(data.get("room")).get("owner")))
            matched_identity = False
            for user in identities:
                identity = user.get("sec_uid", user.get("secUid", user.get("sec_user_id")))
                if identity and identity != expected_sec_uid:
                    raise ProbeError("直播间账号与监控主页不一致，等待下次重新检测。")
                if identity == expected_sec_uid:
                    matched_identity = True
            if require_identity and not matched_identity:
                raise ProbeError("公开账号标识暂未通过身份核对（PROFILE_IDENTITY），稍后自动重试。")
        return _room_info(raw, room_id, anchor)


def _probe_worker(connection, link: str, cookie: str, node_path: str | None,
                  profile_aliases: dict[str, str] | None = None) -> None:
    # Upstream exceptions can contain signed URLs; neither stdout nor stderr is
    # allowed to reach the application's log or the frozen console.
    resolver = None
    try:
        if node_path:
            node = Path(node_path)
            node_dir = node.parent if node.suffix.lower() == ".exe" else node
            os.environ["PATH"] = str(node_dir) + os.pathsep + os.environ.get("PATH", "")
        with open(os.devnull, "w", encoding="utf-8") as sink:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                resolver = _Resolver(cookie, profile_aliases)
                info = asyncio.run(asyncio.wait_for(resolver.probe(link), timeout=31))
                info.diagnostics = _safe_diagnostics(resolver.diagnostics)
        connection.send((True, info))
    except ProbeError as exc:
        connection.send((False, ProbeError(str(exc), resolver.diagnostics if resolver else [])))
    except BaseException:
        connection.send((False, ProbeError("程序暂未完成直播状态检测（PROBE_INTERNAL），会自动重试。",
                                          resolver.diagnostics if resolver else [])))
    finally:
        connection.close()


class DouyinProvider:
    def __init__(self, cookie: str = "", node_path: str | None = None,
                 profile_aliases: dict[str, str] | None = None):
        self.cookie = cookie
        self.node_path = node_path
        self.profile_aliases = _sanitize_aliases(profile_aliases) if profile_aliases is not None else _bundled_profile_aliases()
        self.last_diagnostics: list[dict] = []

    def probe(self, link: str) -> LiveInfo:
        link = normalize_link(link)
        self.last_diagnostics = []
        if "\r" in self.cookie or "\n" in self.cookie:
            raise ProbeError("Cookie 格式不正确，请只粘贴请求头中的 Cookie 值。")
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe(duplex=False)
        process = ctx.Process(target=_probe_worker,
                              args=(child, link, self.cookie, self.node_path, self.profile_aliases), daemon=True)
        started = time.monotonic()
        try:
            process.start()
            child.close()
            if not parent.poll(max(0.1, _PROBE_TIMEOUT - (time.monotonic() - started))):
                raise ProbeError("检测抖音超时，稍后自动重试；不会将网络超时当作下播。")
            try:
                success, result = parent.recv()
            except EOFError:
                raise ProbeError("直播检测进程意外结束，稍后自动重试。") from None
            if not success:
                self.last_diagnostics = _safe_diagnostics(getattr(result, "diagnostics", []))
                raise ProbeError(result)
            if not isinstance(result, LiveInfo):
                raise ProbeError("抖音状态解析失败，稍后自动重试。")
            self.last_diagnostics = _safe_diagnostics(result.diagnostics)
            return result
        finally:
            parent.close()
            child.close()
            if process.pid:
                process.join(0.1)
                if process.is_alive():
                    process.terminate()
                    process.join(1)
                process.close()
