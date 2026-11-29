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

import requests
import tornado.ioloop
import tornado.web

TOKEN_FILE = Path.home() / ".dshweb" / "token"


class Redirect(tornado.web.RequestHandler):
    def initialize(self, port: int, public_prefix: str):
        self.upstream_port = port
        self.prefix = public_prefix

    def get(self):
        # 带 token 的根请求：直接透传给 dsh，返回页面（否则会 302 循环）
        if self.get_query_argument("token", None):
            try:
                hdrs = {"Host": "dsh.zhongmengdong.tech",
                        "Cookie": self.request.headers.get("Cookie", "")}
                r = requests.get(f"http://127.0.0.1:{self.upstream_port}{self.request.uri}",
                                 headers=hdrs, allow_redirects=False, timeout=30)
                # dsh 用 303 + Set-Cookie 建立会话，这里把这一跳跟完，别把空 303 甩给浏览器
                if r.status_code in (301, 302, 303, 307, 308):
                    sc = r.headers.get("Set-Cookie", "")
                    if sc:
                        hdrs["Cookie"] = (hdrs["Cookie"] + "; " + sc.split(";")[0]).strip("; ")
                    loc = r.headers.get("Location", "/") or "/"
                    if loc.startswith("http"):
                        loc = "/" + loc.split("/", 3)[-1]
                    r = requests.get(f"http://127.0.0.1:{self.upstream_port}{loc}",
                                     headers=hdrs, allow_redirects=False, timeout=30)
                self.set_status(r.status_code)
                for k, v in r.headers.items():
                    if k.lower() in ("content-type", "cache-control", "set-cookie"):
                        self.set_header(k, v)
                self.finish(r.content)
            except Exception as e:  # noqa: BLE001
                self.set_status(502)
                self.finish(f"redirect-proxy: {e}")
            return
        try:
            tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001
            tok = ""
        if self.prefix:
            target = self.prefix.rstrip("/") + "/"
        else:
            target = f"/?self_port={self.upstream_port}"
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
