#!/usr/bin/env python3
"""固定入口的重定向器：/proxy/3091/ → /proxy/3081/?token=<当前>

为什么不做反向代理：dsh 有 browser-trust fence（校验 Origin/Host）和会话 cookie，
两跳代理会让 Host 和 cookie 对不上，表现为 401/403、页面一直 reconnecting。
所以这里只做一次 302，让浏览器直连 dsh 自己的端口，fence 和 WS 都是原生行为。
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import tornado.ioloop
import tornado.web

TOKEN_FILE = Path.home() / ".dshweb" / "token"


class Redirect(tornado.web.RequestHandler):
    def initialize(self, port: int, public_prefix: str):
        self.upstream_port = port
        self.prefix = public_prefix

    def get(self):
        try:
            tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001
            tok = ""
        target = f"{self.prefix}{self.upstream_port}/"
        if tok:
            target += f"?token={tok}"
        self.redirect(target, permanent=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=3091)
    ap.add_argument("--upstream", type=int, default=3081)
    ap.add_argument("--prefix", default="")
    args = ap.parse_args()
    app = tornado.web.Application(
        [(r"/.*", Redirect, {"port": args.upstream, "public_prefix": args.prefix})]
    )
    app.listen(args.listen, address="127.0.0.1")
    print(f"[redirect] 127.0.0.1:{args.listen} -> :{args.upstream}", flush=True)
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()
