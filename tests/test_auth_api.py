"""认证管理、0600 权限、兜底模式与 B 站 API 限速重试测试。"""

from __future__ import annotations

import stat
from pathlib import Path

import httpx
import pytest

from bili.api import BiliApiClient
from bili.auth import AuthManager, format_netscape_cookies, parse_netscape_cookies
from bili.config import AppConfig, NetworkConfig
from bili.models import ApiError, AuthRequiredError


def test_api_throttle_and_retry() -> None:
    calls = {"count": 0}
    sleeps: list[float] = []
    now = {"t": 10.0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"code": 0, "data": {"ok": True}})

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now["t"] += sec

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = BiliApiClient(
        NetworkConfig(min_interval_sec=0.5, max_retries=2),
        client=client,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now["t"],
    )
    payload = api.request_json("GET", "https://api.bilibili.com/test")
    assert payload["data"]["ok"] is True
    assert calls["count"] == 2
    assert any(s >= 0.5 for s in sleeps)


def test_api_auth_error_mapping() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": -101, "message": "账号未登录"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = BiliApiClient(NetworkConfig(min_interval_sec=0), client=client)
    with pytest.raises(AuthRequiredError):
        api.request_json("GET", "https://api.bilibili.com/x/v3/fav/folder/created/list-all")


def test_api_retry_exhausted() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="err")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = BiliApiClient(
        NetworkConfig(min_interval_sec=0, max_retries=1),
        client=client,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(ApiError):
        api.request_json("GET", "https://api.bilibili.com/fail")


def test_qr_login_saves_private_files_and_status(app_config: AppConfig) -> None:
    poll_step = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/qrcode/generate"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"url": "https://passport.bilibili.com/scan", "qrcode_key": "k1"},
                },
            )
        if path.endswith("/qrcode/poll"):
            poll_step["n"] += 1
            if poll_step["n"] == 1:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"code": 86101, "message": "未扫码"}},
                )
            resp = httpx.Response(
                200,
                json={"code": 0, "data": {"code": 0, "message": "", "refresh_token": "rt_123"}},
                headers=[
                    ("Set-Cookie", "SESSDATA=sess_abc; Domain=.bilibili.com; Path=/"),
                    ("Set-Cookie", "bili_jct=csrf_xyz; Domain=.bilibili.com; Path=/"),
                    ("Set-Cookie", "DedeUserID=123456; Domain=.bilibili.com; Path=/"),
                ],
            )
            return resp
        if path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "isLogin": True,
                        "mid": 123456,
                        "uname": "大王",
                        "vipType": 2,
                        "vip_label": {"text": "年度大会员"},
                    },
                },
            )
        if path.endswith("/cookie/info"):
            return httpx.Response(200, json={"code": 0, "data": {"refresh": False}})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = BiliApiClient(NetworkConfig(min_interval_sec=0), client=client)
    mgr = AuthManager(app_config, api, sleep_fn=lambda _: None)

    rendered: list[str] = []
    creds = mgr.login_qrcode(on_qrcode=lambda url, art: rendered.append(art), poll_interval_sec=0)
    assert creds.sessdata == "sess_abc"
    assert creds.refresh_token == "rt_123"
    assert rendered and len(rendered[0]) > 20

    # 验证 0600 权限
    creds_mode = stat.S_IMODE(app_config.credentials_path.stat().st_mode)
    cookie_mode = stat.S_IMODE(app_config.derived_cookies_path.stat().st_mode)
    assert creds_mode == 0o600
    assert cookie_mode == 0o600

    # 验证 status 与 yt-dlp cookie 复用
    st = mgr.status()
    assert st.logged_in is True
    assert st.username == "大王"
    assert st.vip_label == "年度大会员"
    assert mgr.get_ytdlp_cookie_options() == {"cookiefile": str(app_config.derived_cookies_path)}

    # 无需刷新时 refresh 直接返回
    refreshed = mgr.refresh()
    assert refreshed.refresh_token == "rt_123"


def test_auth_refresh_flow(app_config: AppConfig) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/qrcode/generate"):
            return httpx.Response(200, json={"code": 0, "data": {"url": "u", "qrcode_key": "k"}})
        if path.endswith("/qrcode/poll"):
            return httpx.Response(
                200,
                json={"code": 0, "data": {"code": 0, "message": "", "refresh_token": "rt_old"}},
                headers=[
                    ("Set-Cookie", "SESSDATA=old_sess; Domain=.bilibili.com; Path=/"),
                    ("Set-Cookie", "bili_jct=old_csrf; Domain=.bilibili.com; Path=/"),
                ],
            )
        if path.endswith("/cookie/info"):
            return httpx.Response(200, json={"code": 0, "data": {"refresh": True}})
        if path.endswith("/cookie/refresh"):
            return httpx.Response(
                200,
                json={"code": 0, "data": {"refresh_token": "rt_new"}},
                headers=[("Set-Cookie", "SESSDATA=new_sess; Domain=.bilibili.com; Path=/")],
            )
        if path.endswith("/confirm/refresh"):
            return httpx.Response(200, json={"code": 0, "data": {}})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = BiliApiClient(NetworkConfig(min_interval_sec=0), client=client)
    mgr = AuthManager(app_config, api, sleep_fn=lambda _: None)
    mgr.login_qrcode(poll_interval_sec=0)

    with pytest.raises(AuthRequiredError):
        mgr.refresh()

    updated = mgr.refresh(refresh_csrf="rc_123")
    assert updated.refresh_token == "rt_new"
    assert updated.sessdata == "new_sess"


def test_browser_and_cookie_file_fallback(tmp_path: Path, app_config: AppConfig) -> None:
    app_config.auth.mode = "browser"
    app_config.auth.browser = "chrome"
    api = BiliApiClient(NetworkConfig(min_interval_sec=0))
    mgr = AuthManager(app_config, api)
    assert mgr.get_ytdlp_cookie_options() == {"cookiesfrombrowser": ("chrome",)}
    assert mgr.status().logged_in is False

    cookie_txt = tmp_path / "my_cookies.txt"
    cookie_txt.write_text(
        format_netscape_cookies({"SESSDATA": "s1", "bili_jct": "c1"}),
        encoding="utf-8",
    )
    parsed = parse_netscape_cookies(cookie_txt)
    assert parsed == {"SESSDATA": "s1", "bili_jct": "c1"}

    app_config.auth.mode = "cookie_file"
    app_config.auth.cookie_file = str(cookie_txt)
    mgr2 = AuthManager(app_config, api)
    assert mgr2.get_ytdlp_cookie_options() == {"cookiefile": str(cookie_txt)}
