import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

from recorder_app.platforms import (
    DouyinProvider, LiveInfo, ProbeError, StreamSource, _Resolver, _extract_sources,
    _find_profile, _payloads, _profile_target, _room_info, choose_source, normalize_link,
)


SEC = "EXAMPLE_PROFILE_02"


def source(quality, width, height, bitrate=0):
    return StreamSource("https://cdn.example.test/" + quality, width, height, bitrate, quality)


def room(status=2):
    return {"status_code": 0, "data": {"user": {"nickname": "测试主播", "sec_uid": SEC}, "data": [
        {"status": status, "title": "测试直播", "stream_url": {"live_core_sdk_data": {"pull_data": {
            "stream_data": json.dumps({"data": {
                "origin": {"main": {"hls": "https://cdn.example.test/origin.m3u8", "sdk_params": json.dumps({"vwidth": 1080, "vheight": 1920, "vbitrate": 3000000})}},
                "sd": {"main": {"hls": "https://cdn.example.test/sd.m3u8", "sdk_params": json.dumps({"vwidth": 480, "vheight": 854, "vbitrate": 800000})}},
                "ld": {"main": {"hls": "https://cdn.example.test/ld.m3u8", "sdk_params": json.dumps({"vwidth": 360, "vheight": 640, "vbitrate": 400000})}},
            }})
        }}}}
    ]}}


class LinkTests(unittest.TestCase):
    def test_share_text(self):
        self.assertEqual(normalize_link("分享主播 https://v.platform.example.invalid/abc123/ 复制打开抖音"), "https://v.platform.example.invalid/abc123/")

    def test_legacy_http_links_upgraded_before_request(self):
        self.assertEqual(normalize_link("http://live.platform.example.invalid/123"), "https://live.platform.example.invalid/123")

    def test_reject_hosts_and_credentials(self):
        for link in ("https://platform.example.invalid.evil.test/user/anything", "https://evil.test/?platform.example.invalid",
                     "https://example:placeholder@www.platform.example.invalid/user/abcdef", "http://localhost/", "https://www.platform.example.invalid:1234/user/a"):
            with self.subTest(link=link), self.assertRaises(ProbeError):
                normalize_link(link)

    def test_profile_payloads_match_requested_identity(self):
        data = {"user": {"sec_uid": SEC, "nickname": "测试", "live_status": 0},
                "recommend": [{"sec_uid": "another", "nickname": "其他"}]}
        for script in (json.dumps(data), quote(json.dumps(data)), "window._ROUTER_DATA=" + json.dumps(data) + ";"):
            with self.subTest(script=script):
                user = _find_profile(_payloads("<script>" + script + "</script>"), SEC)
                self.assertEqual(user["nickname"], "测试")
                self.assertIsNone(_find_profile(_payloads("<script>" + script + "</script>"), "missing"))

    def test_profile_target_is_not_internal_room_id(self):
        self.assertEqual(_profile_target({"room_id": "12345"}), ("", ""))
        self.assertEqual(_profile_target({"room_data": json.dumps({"owner": {"web_rid": "45678"}})}), ("45678", "web_rid"))
        self.assertEqual(_profile_target({"unique_id": "anchor_name"}), ("anchor_name", "unique_id"))

    def test_bundled_public_alias_loads_and_empty_override_disables_it(self):
        target = "EXAMPLE_PROFILE_01"
        self.assertEqual(DouyinProvider().profile_aliases.get(target), "example_channel_01")
        self.assertEqual(_Resolver().profile_aliases.get(target), "example_channel_01")
        self.assertEqual(_Resolver(profile_aliases={}).profile_aliases, {})

    def test_public_alias_hints_cannot_be_urls(self):
        self.assertEqual(_Resolver(profile_aliases={SEC: "https://evil.example/"}).profile_aliases, {})


class SourceTests(unittest.TestCase):
    def test_lowest_true_adequate_dimensions(self):
        sources = [source("origin", 1080, 1920), source("hd", 720, 1280), source("sd", 480, 854), source("ld", 360, 640)]
        self.assertEqual(choose_source(sources).quality, "sd")

    def test_landscape_short_side(self):
        self.assertEqual(choose_source([source("a", 854, 480), source("b", 1280, 720)]).quality, "a")

    def test_known_equivalent_resolution_prefers_flv(self):
        hls = StreamSource("https://cdn.example.test/sd.m3u8", 480, 854, quality="sd")
        flv = StreamSource("https://cdn.example.test/sd.flv", 480, 854, quality="SD1")
        self.assertIs(choose_source([hls, flv]), flv)

    def test_below_target_is_not_upscaled(self):
        picked = choose_source([source("ld", 240, 426), source("sd", 360, 640)])
        self.assertEqual((picked.width, picked.height), (360, 640))

    def test_unknown_quality_has_no_fake_dimensions(self):
        picked = choose_source([source("origin", 0, 0), source("sd", 0, 0)])
        self.assertEqual((picked.quality, picked.width, picked.height), ("sd", 0, 0))

    def test_sdk_metadata_preserved(self):
        info = _room_info(room(), "12345")
        self.assertTrue(info.is_live)
        picked = choose_source(info.sources)
        self.assertEqual((picked.width, picked.height), (480, 854))
        self.assertNotIn("Cookie", picked.headers)
        self.assertIn("480×854", info.detail)

    def test_fallback_map_dimensions_unknown(self):
        sources = _extract_sources({"stream_url": {"hls_pull_url_map": {"SD1": "https://cdn.example.test/a.m3u8"}}})
        self.assertEqual((sources[0].width, sources[0].height), (0, 0))

    def test_both_sdk_transports_preserve_quality_and_dimensions(self):
        sdk = {"data": {"sd": {"main": {"hls": "https://cdn.example.test/sd.m3u8",
                                               "flv": "https://cdn.example.test/sd.flv",
                                               "sdk_params": {"vwidth": 480, "vheight": 854}}}}}
        streams = _extract_sources({"stream_url": {"live_core_sdk_data": {"pull_data": {"stream_data": json.dumps(sdk)}}}})
        self.assertEqual(len(streams), 2)
        self.assertEqual([(s.width, s.height, s.quality) for s in streams], [(480, 854, "sd"), (480, 854, "sd")])

    def test_refuses_empty_and_non_http_media(self):
        with self.assertRaises(ProbeError):
            choose_source([])
        self.assertEqual(_extract_sources({"stream_url": {"hls_pull_url_map": {"SD": "file:///example"}}}), [])


class ConservativeStatusTests(unittest.TestCase):
    def test_only_explicit_offline(self):
        self.assertFalse(_room_info(room(4), "123").is_live)
        for value in (None, 0, 1, 3, "4"):
            with self.subTest(value=value), self.assertRaises(ProbeError):
                _room_info(room(value), "123")

    def test_malformed_blocked_or_empty_not_offline(self):
        for data in ({}, {"data": {"data": []}}, {"status_code": 300001}, {"data": {"prompts": "captcha"}}):
            with self.subTest(data=data), self.assertRaises(ProbeError):
                _room_info(data, "123")


class ResolverTests(unittest.IsolatedAsyncioTestCase):
    async def test_profile_offline_is_positive_signal(self):
        resolver = _Resolver()
        resolver._profile = AsyncMock(return_value=({"sec_uid": SEC, "nickname": "测试主播", "live_status": 0}, SEC))
        info = await resolver.probe("https://www.platform.example.invalid/user/" + SEC)
        self.assertFalse(info.is_live)
        self.assertEqual(info.anchor_name, "测试主播")

    async def test_exact_user_profile_with_from_tab_query_is_accepted(self):
        sec_uid = "EXAMPLE_PROFILE_01"
        link = "https://www.platform.example.invalid/user/" + sec_uid + "?from_tab_name=main"
        resolver = _Resolver()
        resolver._profile = AsyncMock(return_value=({"sec_uid": sec_uid, "nickname": "离线测试", "live_status": 0}, sec_uid))
        self.assertFalse((await resolver.probe(link)).is_live)
        resolver._profile.assert_awaited_once_with(link, sec_uid, "")

    async def test_public_profile_alias_rechecks_fresh_room_and_account_identity(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver(profile_aliases={SEC: "example_channel_01"})
        resolver._fetch = AsyncMock(side_effect=AssertionError("do not retry unparseable HTML when public alias known"))
        calls = []
        async def fetch(live, url, process_data=True):
            calls.append(url)
            return room(4)
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", fetch):
            info = await resolver.probe("https://www.platform.example.invalid/user/" + SEC + "?from_tab_name=main")
            self.assertFalse(info.is_live)
            info = await resolver.probe("https://www.platform.example.invalid/user/" + SEC + "?from_tab_name=main")
        self.assertEqual(calls, ["https://live.platform.example.invalid/example_channel_01"] * 2)
        self.assertEqual(info.anchor_name, "测试主播")
        resolver._fetch.assert_not_awaited()

    async def test_public_alias_cannot_report_offline_without_verified_identity(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver(profile_aliases={SEC: "example_channel_01"})
        raw = room(4)
        raw["data"]["user"] = {"nickname": "无身份信息"}
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", AsyncMock(return_value=raw)):
            with self.assertRaisesRegex(ProbeError, "PROFILE_IDENTITY"):
                await resolver.probe("https://www.platform.example.invalid/user/" + SEC)

    async def test_public_alias_cannot_record_different_account(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver(profile_aliases={SEC: "example_channel_01"})
        raw = room()
        raw["data"]["user"]["sec_uid"] = "another_account"
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", AsyncMock(return_value=raw)):
            with self.assertRaisesRegex(ProbeError, "账号与监控主页不一致"):
                await resolver.probe("https://www.platform.example.invalid/user/" + SEC)

    async def test_public_alias_never_applies_to_unlisted_account(self):
        import streamget.platforms.douyin.live_stream as upstream
        target = "EXAMPLE_PROFILE_01"
        resolver = _Resolver(profile_aliases={target: "example_channel_01"})
        resolver._fetch = AsyncMock(return_value=("https://www.platform.example.invalid/user/" + SEC, ""))
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", AsyncMock()) as fetch:
            with self.assertRaises(ProbeError):
                await resolver.probe("https://www.platform.example.invalid/user/" + SEC)
        fetch.assert_not_awaited()

    async def test_generic_public_profile_resolves_unlisted_account_without_seed(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver(profile_aliases={})
        body = json.dumps({"status_code": 0, "user_info": {"sec_uid": SEC, "unique_id": "fresh_public_alias", "nickname": "测试"}})
        resolver._fetch = AsyncMock(return_value=("https://www.profile.example.invalid/web/api/v2/user/info/", body))
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", AsyncMock(return_value=room(4))) as fetch:
            self.assertFalse((await resolver.probe("https://www.platform.example.invalid/user/" + SEC)).is_live)
        fetch.assert_awaited_once_with("https://live.platform.example.invalid/fresh_public_alias", process_data=False)
        resolver._fetch.assert_awaited_once()

    async def test_generic_public_profile_uses_only_nonzero_short_id_fallback(self):
        resolver = _Resolver(profile_aliases={})
        body = {"status_code": 0, "user_info": {"sec_uid": SEC, "unique_id": "", "short_id": "000002"}}
        resolver._fetch = AsyncMock(return_value=("https://www.profile.example.invalid/", json.dumps(body)))
        self.assertEqual((await resolver._public_profile(SEC))["unique_id"], "000002")
        body["user_info"]["short_id"] = "0"
        resolver._fetch.return_value = ("https://www.profile.example.invalid/", json.dumps(body))
        self.assertIsNone(await resolver._public_profile(SEC))

    async def test_generic_public_profile_rejects_missing_or_different_identity(self):
        resolver = _Resolver(profile_aliases={})
        for identity in (None, "another_account"):
            body = {"status_code": 0, "user_info": {"unique_id": "wrong_alias"}}
            if identity:
                body["user_info"]["sec_uid"] = identity
            resolver._fetch = AsyncMock(return_value=("https://www.profile.example.invalid/", json.dumps(body)))
            self.assertIsNone(await resolver._public_profile(SEC))

    async def test_profile_resolved_again_each_poll(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver()
        resolver._profile = AsyncMock(side_effect=[({"nickname": "测试", "web_rid": "111", "live_status": 1}, SEC),
                                                  ({"nickname": "测试", "web_rid": "222", "live_status": 1}, SEC)])
        calls = []
        async def fetch(live, url, process_data=True):
            calls.append(url)
            self.assertFalse(process_data)
            return room()
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", fetch):
            await resolver.probe("https://www.platform.example.invalid/user/" + SEC)
            await resolver.probe("https://www.platform.example.invalid/user/" + SEC)
        self.assertEqual(calls, ["https://live.platform.example.invalid/111", "https://live.platform.example.invalid/222"])

    async def test_profile_cannot_silently_record_other_account(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver()
        resolver._profile = AsyncMock(return_value=({"nickname": "测试", "web_rid": "111", "live_status": 1}, SEC))
        raw = room()
        raw["data"]["user"]["sec_uid"] = "another_account"
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", AsyncMock(return_value=raw)):
            with self.assertRaises(ProbeError):
                await resolver.probe("https://www.platform.example.invalid/user/" + SEC)

    async def test_room_owner_checked_when_data_user_has_no_identity(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver()
        resolver._profile = AsyncMock(return_value=({"nickname": "测试", "web_rid": "111", "live_status": 1}, SEC))
        raw = room()
        raw["data"]["user"] = {"nickname": "测试"}
        raw["data"]["data"][0]["owner"] = {"sec_uid": "another_account"}
        with patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", AsyncMock(return_value=raw)):
            with self.assertRaises(ProbeError):
                await resolver.probe("https://www.platform.example.invalid/user/" + SEC)

    async def test_challenge_is_error_not_offline(self):
        resolver = _Resolver()
        resolver._profile = AsyncMock(side_effect=ProbeError("需要登录验证"))
        with self.assertRaises(ProbeError):
            await resolver.probe("https://www.platform.example.invalid/user/" + SEC)

    async def test_share_resolves_to_profile_then_current_room(self):
        resolver = _Resolver()
        resolver._fetch = AsyncMock(return_value=("https://www.platform.example.invalid/user/" + SEC, "html"))
        resolver._profile = AsyncMock(return_value=({"sec_uid": SEC, "live_status": 0}, SEC))
        self.assertFalse((await resolver.probe("https://v.platform.example.invalid/abc/")).is_live)
        resolver._profile.assert_awaited_once()

    async def test_native_live_share_uses_reflow_room_instead_of_profile(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver()
        shared = "https://webcast.share.example.invalid/douyin/webcast/reflow/000001?sec_user_id=" + SEC
        resolver._fetch = AsyncMock(return_value=(shared, "share page"))
        resolver._profile = AsyncMock(side_effect=AssertionError("must not request profile for native live share"))
        raw = room()
        raw = {"status_code": 0, "data": {"room": {**raw["data"]["data"][0], "owner": raw["data"]["user"]}}}
        original = upstream.DouyinUtils.get_sec_user_id
        async def fetch(live, url, process_data=True):
            self.assertFalse(process_data)
            self.assertEqual(await upstream.DouyinUtils.get_sec_user_id(url), ("000001", SEC))
            return raw
        with patch.object(upstream.DouyinLiveStream, "fetch_app_stream_data", fetch), patch.object(upstream.DouyinLiveStream, "fetch_web_stream_data", AsyncMock(side_effect=AssertionError("wrong web route"))):
            info = await resolver.probe("https://v.platform.example.invalid/sample_share/")
        self.assertTrue(info.is_live)
        self.assertEqual(info.anchor_name, "测试主播")
        self.assertEqual(info.room_id, "000001")
        resolver._profile.assert_not_awaited()
        self.assertIs(upstream.DouyinUtils.get_sec_user_id, original)

    async def test_native_reflow_explicit_ended_room_is_offline(self):
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver()
        raw = {"status_code": 0, "data": {"room": {"status": 4, "owner": {"nickname": "测试", "sec_uid": SEC}}}}
        with patch.object(upstream.DouyinLiveStream, "fetch_app_stream_data", AsyncMock(return_value=raw)):
            self.assertFalse((await resolver.probe("https://webcast.share.example.invalid/webcast/reflow/000002/?sec_user_id=" + SEC)).is_live)

    async def test_redirect_outside_platform_rejected_before_following(self):
        import httpx
        requests = []
        def handler(request):
            requests.append(str(request.url))
            return httpx.Response(302, headers={"location": "https://evil.example/steal"})
        real_client = httpx.AsyncClient
        with patch("httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            with self.assertRaises(ProbeError):
                await _Resolver("sessionid=EXAMPLE_COOKIE")._fetch("https://v.platform.example.invalid/abc/")
        self.assertEqual(requests, ["https://v.platform.example.invalid/abc/"])

    async def test_no_cookie_forwarded_to_http_downgrade(self):
        import httpx
        requests = []
        def handler(request):
            requests.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://www.platform.example.invalid/user/" + SEC})
        real_client = httpx.AsyncClient
        with patch("httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            with self.assertRaises(ProbeError):
                await _Resolver("sessionid=EXAMPLE_COOKIE")._fetch("https://v.platform.example.invalid/abc/")
        self.assertEqual(requests, ["https://v.platform.example.invalid/abc/"])

    async def test_cross_domain_cookie_not_forwarded(self):
        import httpx
        cookies = []
        def handler(request):
            cookies.append(request.headers.get("cookie", ""))
            if request.url.host == "v.platform.example.invalid":
                return httpx.Response(302, headers={"location": "https://www.profile.example.invalid/share/user/" + SEC})
            return httpx.Response(200, text="ok")
        real_client = httpx.AsyncClient
        with patch("httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            await _Resolver("sessionid=EXAMPLE_COOKIE")._fetch("https://v.platform.example.invalid/abc/")
        self.assertEqual(cookies, ["sessionid=EXAMPLE_COOKIE", ""])

    async def test_user_cookie_honoured_without_ttwid(self):
        import httpx
        seen = []
        def handler(request):
            seen.append(request.headers.get("cookie", ""))
            return httpx.Response(200, text="ok")
        real_client = httpx.AsyncClient
        with patch("httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            await _Resolver("sessionid=EXAMPLE_LOCAL_COOKIE")._fetch("https://live.platform.example.invalid/123", {"cookie": "EXAMPLE_GUEST_COOKIE"})
        self.assertEqual(seen, ["sessionid=EXAMPLE_LOCAL_COOKIE"])

    async def test_network_error_not_offline(self):
        import httpx
        import streamget.platforms.douyin.live_stream as upstream
        resolver = _Resolver()
        resolver._fetch = AsyncMock(side_effect=httpx.ConnectError("private signed url must never reach UI"))
        with self.assertRaises(httpx.ConnectError):
            await resolver.probe("https://live.platform.example.invalid/12345")

    async def test_http_failure_reports_safe_stage_only(self):
        import httpx
        real_client = httpx.AsyncClient
        def handler(request):
            return httpx.Response(403, text="private server content")
        with patch("httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            with self.assertRaisesRegex(ProbeError, "HTTP 403") as caught:
                await _Resolver()._fetch("https://webcast.share.example.invalid/webcast/room/reflow/info/?signed=private_example")
        self.assertNotIn("private", str(caught.exception))
        self.assertIn("直播分享状态查询", str(caught.exception))

    async def test_diagnostics_are_bounded_shape_only_no_tokens_or_body(self):
        resolver = _Resolver("private_example_cookie")
        for _ in range(15):
            resolver._record_response("https://webcast.share.example.invalid/webcast/room/reflow/info/?signature=private_example", 200,
                                      b'{"data":{"secret":"private_body"},"status_code":0}')
        self.assertEqual(len(resolver.diagnostics), 12)
        self.assertEqual(resolver.diagnostics[-1]["json_keys"], ["data", "status_code"])
        self.assertNotIn("private", json.dumps(resolver.diagnostics))


class WorkerTests(unittest.TestCase):
    def test_error_diagnostics_keep_only_safe_allowlisted_shapes_and_pickle(self):
        import pickle
        rows = [{"host": "live.platform.example.invalid", "path_category": "直播间状态查询", "http_status": 200,
                 "content_kind": "json", "bytes": 100, "json_keys": ["data", "status_code"],
                 "url": "https://live.platform.example.invalid/?private_token=EXAMPLE", "cookie": "private_example_cookie"}]
        error = pickle.loads(pickle.dumps(ProbeError("安全错误", rows)))
        self.assertEqual(error.diagnostics[0]["json_keys"], ["data", "status_code"])
        self.assertNotIn("private", json.dumps(error.diagnostics))
        self.assertEqual(ProbeError(error).diagnostics, error.diagnostics)

    def test_timeout_terminates_child_and_raises_instead_of_offline(self):
        parent, child, process, ctx = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        parent.poll.return_value = False
        process.pid = 123
        process.is_alive.return_value = True
        ctx.Pipe.return_value = (parent, child)
        ctx.Process.return_value = process
        with patch("recorder_app.platforms.multiprocessing.get_context", return_value=ctx):
            with self.assertRaisesRegex(ProbeError, "超时"):
                DouyinProvider("EXAMPLE_COOKIE").probe("https://live.platform.example.invalid/12345")
        process.terminate.assert_called_once()
        parent.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
