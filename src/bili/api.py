"""轻量 B 站 HTTP API 客户端（支持限速、超时、指数退避重试与测试注入）。"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from bili.config import NetworkConfig
from bili.models import (
    ApiError,
    AuthRequiredError,
    FavoriteFolder,
    PermissionDeniedError,
    VideoDetail,
    VideoPageInfo,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


class BiliApiClient:
    """封装 B 站 Web API 请求。"""

    def __init__(
        self,
        network: NetworkConfig | None = None,
        *,
        cookies: dict[str, str] | None = None,
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.network = network or NetworkConfig()
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._last_request_ts = 0.0
        self._owns_client = client is None
        self.client = client or httpx.Client(
            timeout=self.network.timeout_sec,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Referer": "https://www.bilibili.com/",
            },
            follow_redirects=True,
        )
        if cookies:
            self.set_cookies(cookies)

    def set_cookies(self, cookies: dict[str, str]) -> None:
        self.client.cookies.clear()
        for key, value in cookies.items():
            self.client.cookies.set(key, value, domain=".bilibili.com")

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> BiliApiClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _throttle(self, min_interval: float | None = None) -> None:
        interval = self.network.min_interval_sec if min_interval is None else min_interval
        if interval <= 0:
            return
        now = self._clock()
        if self._last_request_ts > 0:
            elapsed = now - self._last_request_ts
            if elapsed < interval:
                self._sleep(interval - elapsed)
        self._last_request_ts = self._clock()

    def request_raw(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        min_interval: float | None = None,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self.network.max_retries + 1):
            self._throttle(min_interval)
            try:
                resp = self.client.request(method, url, params=params, data=data)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.network.max_retries:
                    self._sleep(min(2**attempt * 0.5, 8.0))
                    continue
                raise ApiError(f"网络请求失败：{exc}") from exc

            if resp.status_code in {429, 500, 502, 503, 504}:
                if attempt < self.network.max_retries:
                    self._sleep(min(2**attempt * 0.5, 8.0))
                    continue
                raise ApiError(f"B 站服务暂不可用（HTTP {resp.status_code}）：{url}")

            if resp.status_code >= 400:
                raise ApiError(f"HTTP 错误 {resp.status_code}：{url}")

            return resp

        raise ApiError(f"网络请求重试耗尽：{last_exc}")

    def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        allow_codes: set[int] | None = None,
        min_interval: float | None = None,
    ) -> dict[str, Any]:
        resp = self.request_raw(method, url, params=params, data=data, min_interval=min_interval)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ApiError(f"响应不是有效 JSON：{url}") from exc
        if not isinstance(payload, dict):
            raise ApiError(f"响应 JSON 结构异常：{url}")

        code = payload.get("code")
        if code == 0 or (allow_codes and code in allow_codes):
            return payload
        msg = str(payload.get("message") or payload.get("msg") or "未知错误")
        if code == -101:
            raise AuthRequiredError(f"登录态已失效，请重新执行 `bili auth login`（{msg}）")
        if code in {-403, 62004, 100003}:
            raise PermissionDeniedError(f"无权限访问该资源（code={code}）：{msg}")
        raise ApiError(f"B 站 API 错误（code={code}）：{msg}", code=code)

    # ---- 登录与账号 ----

    def generate_qrcode(self) -> tuple[str, str]:
        payload = self.request_json(
            "GET",
            "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
        )
        data = payload.get("data") or {}
        return str(data["url"]), str(data["qrcode_key"])

    def poll_qrcode(self, qrcode_key: str) -> tuple[int, str, str, dict[str, str]]:
        resp = self.request_raw(
            "GET",
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
            params={"qrcode_key": qrcode_key},
            min_interval=0.0,
        )
        payload = resp.json()
        data = payload.get("data") or {}
        code = int(data.get("code", -1))
        message = str(data.get("message", ""))
        refresh_token = str(data.get("refresh_token", ""))
        cookies = {k: v for k, v in resp.cookies.items()}
        return code, message, refresh_token, cookies

    def get_nav(self) -> dict[str, Any]:
        payload = self.request_json(
            "GET",
            "https://api.bilibili.com/x/web-interface/nav",
            allow_codes={-101},
        )
        return payload

    def check_cookie_info(self) -> dict[str, Any]:
        payload = self.request_json(
            "GET",
            "https://passport.bilibili.com/x/passport-login/web/cookie/info",
        )
        return payload.get("data") or {}

    def confirm_refresh(self, csrf: str, refresh_token: str) -> None:
        self.request_json(
            "POST",
            "https://passport.bilibili.com/x/passport-login/web/confirm/refresh",
            data={"csrf": csrf, "refresh_token": refresh_token},
        )

    def refresh_cookie(
        self, csrf: str, refresh_csrf: str, source: str, refresh_token: str
    ) -> tuple[str, dict[str, str]]:
        resp = self.request_raw(
            "POST",
            "https://passport.bilibili.com/x/passport-login/web/cookie/refresh",
            data={
                "csrf": csrf,
                "refresh_csrf": refresh_csrf,
                "source": source,
                "refresh_token": refresh_token,
            },
        )
        payload = resp.json()
        if payload.get("code") != 0:
            raise ApiError(
                f"刷新 Cookie 失败（code={payload.get('code')}）：{payload.get('message')}",
                code=payload.get("code"),
            )
        data = payload.get("data") or {}
        new_refresh = str(data.get("refresh_token", ""))
        cookies = {k: v for k, v in resp.cookies.items()}
        return new_refresh, cookies

    # ---- 收藏夹与视频详情 ----

    def list_favorites(self, mid: str) -> list[FavoriteFolder]:
        payload = self.request_json(
            "GET",
            "https://api.bilibili.com/x/v3/fav/folder/created/list-all",
            params={"up_mid": mid},
        )
        items = (payload.get("data") or {}).get("list") or []
        return [
            FavoriteFolder(
                media_id=str(item["id"]),
                title=str(item["title"]),
                media_count=int(item.get("media_count", 0)),
                attr=int(item.get("attr", 0)),
            )
            for item in items
        ]

    def get_favorite_medias(self, media_id: str, page_size: int = 20) -> list[dict[str, Any]]:
        medias: list[dict[str, Any]] = []
        page = 1
        while True:
            payload = self.request_json(
                "GET",
                "https://api.bilibili.com/x/v3/fav/resource/list",
                params={"media_id": media_id, "pn": page, "ps": page_size, "platform": "web"},
            )
            data = payload.get("data") or {}
            chunk = data.get("medias") or []
            if not chunk:
                break
            medias.extend(chunk)
            if not data.get("has_more"):
                break
            page += 1
        return medias

    def get_video_detail(self, bvid: str) -> VideoDetail:
        payload = self.request_json(
            "GET",
            "https://api.bilibili.com/x/web-interface/view",
            params={"bvid": bvid},
        )
        data = payload.get("data") or {}
        owner = data.get("owner") or {}
        raw_pages = data.get("pages") or []
        pages = [
            VideoPageInfo(
                page=int(p.get("page", idx + 1)),
                cid=int(p["cid"]),
                part_title=str(p.get("part", "")),
                duration_sec=int(p.get("duration", 0)),
            )
            for idx, p in enumerate(raw_pages)
        ]
        return VideoDetail(
            bvid=str(data.get("bvid", bvid)),
            title=str(data.get("title", "")),
            uploader=str(owner.get("name", "")),
            duration_sec=int(data.get("duration", 0)),
            cover_url=str(data.get("pic", "")),
            aid=int(data["aid"]) if "aid" in data else None,
            pages=pages,
        )

    def download_bytes(self, url: str) -> bytes:
        resp = self.request_raw("GET", url, min_interval=0.0)
        return resp.content

    # ---- 弹幕 Protobuf 分段接口 ----

    def fetch_current_danmaku_seg(self, cid: int, segment_index: int) -> bytes:
        resp = self.request_raw(
            "GET",
            "https://api.bilibili.com/x/v2/dm/web/seg.so",
            params={"type": 1, "oid": cid, "segment_index": segment_index},
        )
        if resp.headers.get("content-type", "").startswith("application/json"):
            payload = resp.json()
            raise ApiError(
                f"获取当前弹幕失败（code={payload.get('code')}）：{payload.get('message')}",
                code=payload.get("code"),
            )
        return resp.content

    def fetch_history_danmaku_index(self, cid: int, month: str) -> list[str]:
        payload = self.request_json(
            "GET",
            "https://api.bilibili.com/x/v2/dm/history/index",
            params={"type": 1, "oid": cid, "month": month},
        )
        data = payload.get("data")
        if not data:
            return []
        return [str(d) for d in data]

    def fetch_history_danmaku_seg(self, cid: int, dm_date: str, min_interval: float) -> bytes:
        resp = self.request_raw(
            "GET",
            "https://api.bilibili.com/x/v2/dm/web/history/seg.so",
            params={"type": 1, "oid": cid, "date": dm_date},
            min_interval=min_interval,
        )
        if resp.headers.get("content-type", "").startswith("application/json"):
            payload = resp.json()
            code = payload.get("code")
            msg = str(payload.get("message", ""))
            if code == -101:
                raise AuthRequiredError(f"历史弹幕需要登录或登录态已过期：{msg}")
            if code in {-403, 36003, 36004}:
                raise PermissionDeniedError(
                    f"历史弹幕受权限限制（可能需要大会员或已触发风控，code={code}）：{msg}"
                )
            raise ApiError(f"获取历史弹幕失败（code={code}）：{msg}", code=code)
        return resp.content
