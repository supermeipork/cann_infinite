#!/usr/bin/env python3
"""给其他 AI / 程序调用的执行 API。

端点（全部要求 Authorization: Bearer <token>）：
  GET  /health                  → {"ok": true, "user": "...", "cwd": "..."}
  POST /exec    {cmd, cwd?, timeout?}      → {rc, stdout, stderr}
  POST /write   {path, content_b64, mode?} → {ok, path, bytes}
  GET  /read?path=...&max_bytes=...        → {ok, path, bytes, content_b64}
  GET  /list?path=...                      → {ok, entries:[{name,type,size,mtime}]}

设计取舍：
- 只做四件事（执行/读/写/列目录），够 AI 干活，攻击面小；
- 用 Bearer token，token 存在 ~/.dshweb/api-token；
- 命令走 /bin/bash -lc，带超时与输出截断，避免把内存打爆；
- 不暴露端口到公网，只经 Cloudflare 命名隧道。
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from pathlib import Path

import tornado.ioloop
import tornado.web

TOKEN_FILE = Path.home() / ".dshweb" / "api-token"
MAX_OUT = 200_000          # 单次返回的最大字节数
DEFAULT_TIMEOUT = 120


def token() -> str:
    try:
        return TOKEN_FILE.read_text().strip()
    except Exception:  # noqa: BLE001
        return ""


class Base(tornado.web.RequestHandler):
    def check_auth(self) -> bool:
        want = token()
        got = (self.request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if want and got == want:
            return True
        self.set_status(401)
        self.finish({"ok": False, "error": "unauthorized"})
        return False

    def body_json(self) -> dict:
        try:
            return json.loads(self.request.body or b"{}")
        except Exception:  # noqa: BLE001
            return {}


class Health(Base):
    def get(self):
        if not self.check_auth():
            return
        self.finish({"ok": True, "user": os.getenv("USER", "?"), "cwd": str(Path.home()),
                     "time": int(time.time())})


class Exec(Base):
    def post(self):
        if not self.check_auth():
            return
        d = self.body_json()
        cmd = d.get("cmd") or ""
        if not cmd:
            self.set_status(400)
            self.finish({"ok": False, "error": "cmd required"})
            return
        cwd = d.get("cwd") or str(Path.home())
        timeout = int(d.get("timeout") or DEFAULT_TIMEOUT)
        t0 = time.time()
        try:
            p = subprocess.run(["/bin/bash", "-lc", cmd], cwd=cwd, capture_output=True,
                               timeout=timeout)
            out, err, rc = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired:
            out, err, rc = b"", f"timeout after {timeout}s".encode(), 124
        except Exception as e:  # noqa: BLE001
            out, err, rc = b"", str(e).encode(), 1
        self.finish({
            "ok": rc == 0, "rc": rc,
            "stdout": out[:MAX_OUT].decode("utf-8", "replace"),
            "stderr": err[:MAX_OUT].decode("utf-8", "replace"),
            "truncated": len(out) > MAX_OUT or len(err) > MAX_OUT,
            "ms": int((time.time() - t0) * 1000),
        })


class Write(Base):
    def post(self):
        if not self.check_auth():
            return
        d = self.body_json()
        path = d.get("path") or ""
        if not path:
            self.set_status(400)
            self.finish({"ok": False, "error": "path required"})
            return
        try:
            raw = base64.b64decode(d.get("content_b64") or "")
        except Exception:  # noqa: BLE001
            self.set_status(400)
            self.finish({"ok": False, "error": "bad base64"})
            return
        p = Path(os.path.expanduser(path))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        if d.get("mode"):
            os.chmod(p, int(str(d["mode"]), 8))
        self.finish({"ok": True, "path": str(p), "bytes": len(raw)})


class Read(Base):
    def get(self):
        if not self.check_auth():
            return
        path = self.get_query_argument("path", "")
        max_bytes = int(self.get_query_argument("max_bytes", "200000"))
        p = Path(os.path.expanduser(path))
        if not p.is_file():
            self.set_status(404)
            self.finish({"ok": False, "error": "not found"})
            return
        data = p.read_bytes()[:max_bytes]
        self.finish({"ok": True, "path": str(p), "bytes": p.stat().st_size,
                     "content_b64": base64.b64encode(data).decode()})


class List(Base):
    def get(self):
        if not self.check_auth():
            return
        path = self.get_query_argument("path", str(Path.home()))
        p = Path(os.path.expanduser(path))
        if not p.is_dir():
            self.set_status(404)
            self.finish({"ok": False, "error": "not a directory"})
            return
        ents = []
        for e in sorted(p.iterdir())[:500]:
            try:
                st = e.stat()
                ents.append({"name": e.name, "type": "dir" if e.is_dir() else "file",
                             "size": st.st_size, "mtime": int(st.st_mtime)})
            except Exception:  # noqa: BLE001
                pass
        self.finish({"ok": True, "path": str(p), "entries": ents})


def main():
    port = int(os.environ.get("AGENT_API_PORT", "7788"))
    app = tornado.web.Application([
        (r"/health", Health), (r"/exec", Exec), (r"/write", Write),
        (r"/read", Read), (r"/list", List),
    ])
    app.listen(port, address="0.0.0.0")
    print(f"[agent-api] listening 0.0.0.0:{port}", flush=True)
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()
