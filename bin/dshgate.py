#!/usr/bin/env python3
"""dsh 网关：固定入口，自动注入当前 token。

问题：dsh web 每次启动都会随机生成 token，浏览器标签页一旦 token 失效就 401 → 一直重连。
做法：本网关监听 3090，把请求原样转给 127.0.0.1:3081，并自动补上 `?token=<当前>`。
      对外只暴露 /proxy/3090/（Jupyter 自带反代，带登录态），所以入口固定、无需 token。

用法：
    python3 dshgate.py --listen 3090 --upstream 3081 --token-file ~/.dshweb/token
"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

import tornado.httpclient as httpclient
import tornado.ioloop
import tornado.web
import tornado.websocket

TOKEN_FILE = Path.home() / ".dshweb" / "token"


def current_token() -> str:
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""


def with_token(uri: str, token: str) -> str:
    if not token:
        return uri
    parts = urlsplit(uri)
    query = parts.query
    if "token=" in query:
        return uri
    query = f"{query}&token={token}" if query else f"token={token}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


class ProxyHandler(tornado.web.RequestHandler):
    async def _proxy(self, method: str):
        token = current_token()
        target = f"http://127.0.0.1:{self.application.settings['upstream']}{with_token(self.request.uri, token)}"
        headers = {
            k: v
            for k, v in self.request.headers.items()
            if k.lower() in ("cookie", "accept", "user-agent", "content-type", "accept-language", "origin")
        }
        client = httpclient.AsyncHTTPClient()
        body = self.request.body or None
        try:
            resp = await client.fetch(target, method=method, headers=headers, body=body,
                                      follow_redirects=False, raise_error=False, request_timeout=120)
            # dsh 会先 303 + Set-Cookie 再给页面；网关自己把这一跳走完，
            # 否则 Location 在 /proxy/ 前缀下会解析成同一个地址，浏览器无限循环。
            if resp.code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or "/"
                cookies = [c.split(";")[0] for c in (resp.headers.get_all("Set-Cookie") or [])]
                if cookies:
                    jar = "; ".join(cookies)
                    headers["cookie"] = (headers.get("cookie", "") + "; " + jar).strip("; ")
                from urllib.parse import urljoin
                target2 = urljoin(target, loc)
                resp2 = await client.fetch(target2, method="GET", headers=headers,
                                           follow_redirects=False, raise_error=False, request_timeout=120)
                resp = resp2
        except Exception as e:  # noqa: BLE001
            self.set_status(502)
            self.finish(f"gateway error: {e}")
            return
        self.set_status(resp.code)
        for k, v in resp.headers.items():
            if k.lower() in ("content-type", "cache-control", "content-encoding", "content-length", "set-cookie"):
                self.set_header(k, v)
        loc = resp.headers.get("Location")
        if loc:
            self.set_header("Location", loc)
        self.finish(resp.body)

    async def get(self):
        await self._proxy("GET")

    async def post(self):
        await self._proxy("POST")

    async def put(self):
        await self._proxy("PUT")

    async def delete(self):
        await self._proxy("DELETE")


class WSHandler(tornado.websocket.WebSocketHandler):
    def check_origin(self, origin):
        return True

    async def open(self):
        token = current_token()
        proto = self.request.headers.get("Sec-WebSocket-Protocol")
        url = f"ws://127.0.0.1:{self.application.settings['upstream']}{with_token(self.request.uri, token)}"
        headers = {}
        if proto:
            headers["Sec-WebSocket-Protocol"] = proto
        try:
            self.up = await tornado.websocket.websocket_connect(url, headers=headers, max_message_size=64 * 1024 * 1024)
        except Exception as e:  # noqa: BLE001
            print(f"[gateway] upstream ws failed: {e}", flush=True)
            self.close(1011, "upstream unavailable")
            return
        asyncio.create_task(self._pump())

    async def _pump(self):
        try:
            while True:
                msg = await self.up.read_message()
                if msg is None:
                    break
                self.write_message(msg, binary=isinstance(msg, bytes))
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


def make_app(upstream: int):
    return tornado.web.Application(
        [(r"/ws", WSHandler), (r"/.*", ProxyHandler)],
        upstream=upstream,
        websocket_ping_interval=20,
        websocket_ping_timeout=30,
    )


def main():
    global TOKEN_FILE
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=3090)
    ap.add_argument("--upstream", type=int, default=3081)
    ap.add_argument("--token-file", default=str(TOKEN_FILE))
    args = ap.parse_args()
    TOKEN_FILE = Path(os.path.expanduser(args.token_file))
    app = make_app(args.upstream)
    app.listen(args.listen, address="127.0.0.1")
    print(f"[gateway] 127.0.0.1:{args.listen} -> 127.0.0.1:{args.upstream} (token={TOKEN_FILE})", flush=True)
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()
