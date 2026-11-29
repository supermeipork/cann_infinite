#!/usr/bin/env python3
"""dsh 固定入口网关。

问题：dsh web 每次启动随机生成 token，浏览器标签页的 token 一失效就 401 → 无限重连。
做法：网关自己先拿 token 登录 dsh（换到 cookie），之后所有浏览器请求都用这个 cookie 转发。
      对外只暴露 /proxy/3090/（Jupyter 自带反代，带平台登录态），所以入口固定、无 token。

启动：python3 dshgate.py --listen 3090 --upstream 3081
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
import time
from pathlib import Path

import requests
import tornado.httpclient
import tornado.ioloop
import tornado.web
import tornado.websocket

TOKEN_FILE = Path.home() / ".dshweb" / "token"
TRUSTED_HOST = os.environ.get("DSH_TRUSTED_HOST", "aihub-run.gitcode.com")
# jupyter-server-proxy 会拦截 /proxy/<port>/api/* （403 forbidden），
# 所以在本地多挂一层前缀 /d：浏览器请求 /proxy/3090/d/api/... → 网关剥掉 /d → dsh 看到 /api/...
PREFIX = os.environ.get("DSH_GATE_PREFIX", "/d")
UPSTREAM = 3081
_COOKIE: str | None = None
_COOKIE_TS = 0.0
_COOKIE_MTIME = 0.0
_LOCK = threading.Lock()


def _token() -> str:
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""


def _token_mtime() -> float:
    try:
        return TOKEN_FILE.stat().st_mtime
    except Exception:  # noqa: BLE001
        return 0.0


def _login(force: bool = False) -> str:
    """用 token 换 cookie；只在 token 文件变化或首次时登录，避免会话被反复重建。"""
    global _COOKIE, _COOKIE_TS, _COOKIE_MTIME
    with _LOCK:
        mtime = _token_mtime()
        if _COOKIE and not force and mtime == _COOKIE_MTIME:
            return _COOKIE
        tok = _token()
        try:
            r = requests.get(f"http://127.0.0.1:{UPSTREAM}/?token={tok}",
                             allow_redirects=False, timeout=5)
            sc = r.headers.get("Set-Cookie", "")
            if sc:
                _COOKIE = sc.split(";")[0]
                _COOKIE_TS = time.time()
                _COOKIE_MTIME = _token_mtime()
        except Exception:  # noqa: BLE001
            pass
        return _COOKIE or ""


class Both(tornado.websocket.WebSocketHandler):
    async def _go(self, method: str):
        cookie = _login()
        uri = self.request.uri
        if PREFIX and (uri == PREFIX or uri.startswith(PREFIX + "/") or uri.startswith(PREFIX + "?")):
            uri = uri[len(PREFIX):] or "/"
        url = f"http://127.0.0.1:{UPSTREAM}{uri}"
        # 全量透传请求头（dsh 的 API 可能依赖自定义头），只剔除 hop-by-hop 和 Host
        hop = {"host", "connection", "content-length", "transfer-encoding",
               "accept-encoding", "upgrade", "keep-alive", "proxy-connection"}
        headers = {k: v for k, v in self.request.headers.items() if k.lower() not in hop}
        # header 名大小写不敏感：浏览器发的是 Origin/Referer
        for k in list(headers):
            if k.lower() in ("origin", "referer"):
                headers[k] = f"http://127.0.0.1:{UPSTREAM}"
        if cookie:
            headers["Cookie"] = cookie
        loop = asyncio.get_running_loop()
        try:
            resp = await loop.run_in_executor(
                None,
                lambda: requests.request(method, url, headers=headers,
                                         data=self.request.body or None,
                                         allow_redirects=False, timeout=120),
            )
        except Exception as e:  # noqa: BLE001
            self.set_status(502)
            self.finish(f"gateway: {e}")
            return
        if resp.status_code in (401, 403):
            # 只重登一次；仍失败就原样返回，避免会话抖动
            cookie = _login(force=True)
            headers["Cookie"] = cookie
            try:
                resp = await loop.run_in_executor(
                    None,
                    lambda: requests.request(method, url, headers=headers,
                                             data=self.request.body or None,
                                             allow_redirects=False, timeout=120),
                )
            except Exception:  # noqa: BLE001
                pass
        self.set_status(resp.status_code)
        for k, v in resp.headers.items():
            if k.lower() in ("content-type", "cache-control", "set-cookie"):   # gzip 已被 requests 解压，别再转发编码头
                self.set_header(k, v)
        self.finish(resp.content)

    async def get(self):
        # WebSocketHandler 的握手逻辑就在 get() 里，覆盖后必须显式交还给它
        if self.request.headers.get("Upgrade", "").lower() == "websocket":
            await super().get()
            return
        await self._go("GET")

    async def post(self):
        await self._go("POST")

    async def put(self):
        await self._go("PUT")

    async def delete(self):
        await self._go("DELETE")


    def check_origin(self, origin):
        return True

    async def open(self):
        cookie = _login()
        tok = _token()
        sep = "&" if "?" in self.request.uri else "?"
        url = f"ws://127.0.0.1:{UPSTREAM}{self.request.uri}{sep}token={tok}" if tok else f"ws://127.0.0.1:{UPSTREAM}{self.request.uri}"
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        origin = self.request.headers.get("Origin")
        if origin:
            for k in [k for k in headers if k.lower() == "origin"]:
                headers.pop(k, None)
            headers["Origin"] = f"http://127.0.0.1:{UPSTREAM}"
        proto = self.request.headers.get("Sec-WebSocket-Protocol")
        if proto:
            headers["Sec-WebSocket-Protocol"] = proto
        try:
            req = tornado.httpclient.HTTPRequest(url, headers=headers, connect_timeout=20,
                                                 request_timeout=0)
            self.up = await tornado.websocket.websocket_connect(req, max_message_size=64 * 1024 * 1024)
        except Exception as e:  # noqa: BLE001
            print(f"[gateway] ws upstream failed: {e}", flush=True)
            self.close(1011, "upstream")
            return
        asyncio.create_task(self._pump())

    async def _pump(self):
        try:
            while True:
                m = await self.up.read_message()
                if m is None:
                    break
                self.write_message(m, binary=isinstance(m, bytes))
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.close()
            except Exception:  # noqa: BLE001
                pass

    def on_message(self, message):
        try:
            self.up.write_message(message, binary=isinstance(message, bytes))
        except Exception:  # noqa: BLE001
            self.close()

    def on_close(self):
        try:
            self.up.close()
        except Exception:  # noqa: BLE001
            pass




def main():
    global UPSTREAM
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=3090)
    ap.add_argument("--upstream", type=int, default=3081)
    args = ap.parse_args()
    UPSTREAM = args.upstream
    app = tornado.web.Application([(r"/.*", Both)],
                                  websocket_ping_interval=20, websocket_ping_timeout=30)
    app.listen(args.listen, address="127.0.0.1")
    print(f"[gateway] 127.0.0.1:{args.listen} -> 127.0.0.1:{UPSTREAM}", flush=True)
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()
