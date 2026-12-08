"""GitCode AIHub Notebook 接口客户端。

只做三件事：
  1. 用浏览器导出的 Cookie 复用登录态；
  2. 读 notebook 详情（含 status / notebook_id / start_time 等）；
  3. 回放"激活 Notebook"的请求，把已经关机的实例重新拉起来。

登录态来自 gitcode.com 的 Cookie（Domain=.gitcode.com，ai.gitcode.com 共享）。
接口本身是内部接口，没有公开文档，所以这里故意写得"宽容"：
字段名可能变，读不到就当没有，不抛异常。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("labctl.client")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 0=starting 1=open 2=closed 3=error -1=未创建/默认
STATUS_LABEL = {-1: "default", 0: "starting", 1: "open", 2: "closed", 3: "error"}


class AuthExpired(RuntimeError):
    """Cookie 失效 / 未登录 / 被 WAF 拦走。"""


class ApiError(RuntimeError):
    """接口返回业务错误。"""


def load_cookies(path: str | Path) -> dict[str, str]:
    """兼容三种格式：playwright storage_state、cookies 列表、扁平 dict。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return {c["name"]: c["value"] for c in raw if c.get("name")}
    if isinstance(raw, dict) and isinstance(raw.get("cookies"), list):
        return {c["name"]: c["value"] for c in raw["cookies"] if c.get("name")}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int))}
    raise ValueError(f"无法识别的 cookie 文件格式: {path}")


def load_session(path: str | Path) -> tuple[dict[str, str], str | None]:
    """读 state/session.json：返回 (cookies, access_token)。"""
    js = json.loads(Path(path).read_text(encoding="utf-8"))
    cookies = js.get("cookies") or {}
    if isinstance(cookies, list):
        cookies = {c["name"]: c["value"] for c in cookies if c.get("name")}
    return cookies, js.get("access_token")


def dump_cookies(cookies: dict[str, str], path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8"
    )


class AiHubClient:
    def __init__(
        self,
        base: str = "https://web-api.gitcode.com",
        origin: str = "https://gitcode.com",
        cookies: dict[str, str] | None = None,
        timeout: int = 30,
        user_agent: str | None = None,
        access_token: str | None = None,
        refresh_token: str | None = None,
    ) -> None:
        self.base = base.rstrip("/")
        self.origin = origin.rstrip("/")
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers.update(
            {
                "Origin": "https://gitcode.com",
                "Referer": "https://gitcode.com/user/meipork/notebook/lab",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "Sec-Fetch-Site": "same-site",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            }
        )
        self.s.headers.update(
            {
                "User-Agent": user_agent or DEFAULT_UA,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Origin": self.origin,
                "Referer": self.origin + "/",
            }
        )
        for k, v in (cookies or {}).items():
            self.s.cookies.set(k, v)
        self.access_token = access_token
        self.refresh_token = refresh_token
        if access_token:
            # 前端的拦截器就是给每个请求挂 Bearer，这里保持一致
            self.s.headers["Authorization"] = f"Bearer {access_token}"

    # ---------- 底层 ----------
    def _req(self, method: str, path: str, **kw) -> Any:
        url = path if path.startswith(("http://", "https://")) else self.base + path
        if "__s=aihub" not in url:
            url += ("&" if "?" in url else "?") + "__s=aihub"
        kw.setdefault("allow_redirects", False)
        r = self.s.request(method, url, timeout=self.timeout, **kw)

        if r.status_code in (301, 302, 303, 307, 308):
            raise AuthExpired(
                f"{method} {path} -> {r.status_code} {r.headers.get('Location')}（登录态失效）"
            )
        if r.status_code in (401, 403):
            raise AuthExpired(f"{method} {path} -> {r.status_code}（无权限/登录失效）")
        if r.status_code >= 400:
            # 平台对"token 失效"返回的是 400 + error_code 425，不是 401，得单独识别
            body = {}
            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                pass
            code = body.get("error_code") if isinstance(body, dict) else None
            name = str(body.get("error_code_name", "")) if isinstance(body, dict) else ""
            if r.status_code in (401, 403) or code in (401, 425) or "TOKEN_INVALID" in name:
                raise AuthExpired(f"{method} {path} -> {r.status_code} {name} {body.get('error_message','')}")
            raise ApiError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")

        ctype = r.headers.get("content-type", "")
        if "json" not in ctype:
            # 302 被 WAF/前端路由吃掉时也会走到这里，按登录态失效处理
            raise AuthExpired(
                f"{method} {path} 返回非 JSON（{ctype or 'no content-type'}）: {r.text[:160]}"
            )

        js = r.json()
        if isinstance(js, dict):
            code = js.get("code")
            if code not in (None, 0, 200, "0", "200", "success", "SUCCESS"):
                raise ApiError(
                    f"{method} {path} 业务错误 code={code} msg={js.get('message') or js.get('msg')}"
                )
        return js

    @staticmethod
    def _data(js: Any) -> dict:
        if isinstance(js, dict):
            data = js.get("data", js)
            if isinstance(data, dict):
                return data
        return {}

    # ---------- 业务 ----------
    def detail(self) -> dict:
        """GET /aihub/api/v1/notebook/detail —— 当前用户 Notebook 的状态。"""
        return self._data(self._req("GET", "/aihub/api/v1/notebook/detail"))

    def enable_operation(self) -> dict:
        """GET /aihub/api/v1/notebook/enable/operation —— 是否允许激活（配额/白名单）。"""
        return self._data(self._req("GET", "/aihub/api/v1/notebook/enable/operation"))

    def spaces(self) -> dict:
        return self._data(self._req("GET", "/aihub/api/v1/space"))

    def server_list(self, **params) -> dict:
        return self._data(self._req("GET", "/aihub/api/v1/space/server_list", params=params))

    def image_list(self, **params) -> dict:
        return self._data(self._req("GET", "/aihub/api/v1/space/image_list", params=params))

    def start(self, payload: dict, path: str = "/aihub/api/v1/notebook") -> dict:
        """POST /aihub/api/v1/notebook —— 等价于前端点"立即启动/激活"。"""
        return self._data(self._req("POST", path, json=payload))

    def replay(self, captured: dict) -> dict:
        """回放 capture.py 抓到的原始请求（method/url/headers/body）。"""
        method = (captured.get("method") or "POST").upper()
        url = captured.get("url") or ""
        from urllib.parse import urlparse

        u = urlparse(url)
        path = (u.path or "") + (("?" + u.query) if u.query else "")
        if not path.startswith("/"):
            path = "/aihub/api/v1/notebook"
        body = captured.get("body")
        headers = {
            k: v
            for k, v in (captured.get("headers") or {}).items()
            if k.lower()
            in (
                "content-type",
                "x-requested-with",
                "x-csrf-token",
                "x-xsrf-token",
                "xauth-token",
                "authorization",
                "referer",
                "origin",
            )
        }
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except json.JSONDecodeError:
                pass
        kwargs: dict[str, Any] = {"headers": headers}
        if isinstance(body, dict):
            kwargs["json"] = body
        elif body:
            kwargs["data"] = body
        return self._data(self._req(method, path, **kwargs))

    def pause(self, notebook_id: Any = None) -> dict:
        body = {"notebook_id": notebook_id} if notebook_id is not None else {}
        return self._data(self._req("PUT", "/aihub/api/v1/notebook/pause", json=body))

    def refresh(self) -> dict:
        """用 refresh_token 换新 token（接口要求 query 参数，不是 JSON body）。"""
        if not self.refresh_token:
            raise AuthExpired("没有 refresh_token，需要重新 login")
        r = self.s.post(
            f"{self.base}/uc/api/v1/user/token/refresh",
            params={"refresh_token": self.refresh_token, "__s": "aihub"},
            headers={"Authorization": f"Bearer {self.access_token}"} if self.access_token else {},
            timeout=self.timeout,
        )
        if r.status_code >= 400:
            raise AuthExpired(f"refresh 失败 {r.status_code}: {r.text[:200]}")
        js = r.json()
        self.access_token = js["access_token"]
        self.refresh_token = js.get("refresh_token") or self.refresh_token
        self.s.headers["Authorization"] = f"Bearer {self.access_token}"
        log.info("token 已刷新")
        return js

    def snapshot_cookies(self) -> dict[str, str]:
        return {c.name: c.value for c in self.s.cookies}


def wait_for(
    fn,
    predicate,
    timeout: float = 600,
    interval: float = 5,
    desc: str = "",
):
    """轮询直到 predicate(结果) 为真，返回 (结果, 耗时)；超时返回 (最后结果, 耗时)。"""
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = fn()
        if predicate(last):
            return last, time.time() - t0
        time.sleep(interval)
    return last, time.time() - t0
