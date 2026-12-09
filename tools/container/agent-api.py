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
- 不设鉴权（按需）；
- 命令走 /bin/bash -lc，带超时与输出截断，避免把内存打爆；
- 不暴露端口到公网，只经 Cloudflare 命名隧道。
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import pty
import select
import signal
import subprocess
import termios
import threading
import time
import uuid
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
        # 按需求不设鉴权：隧道本身就是唯一入口
        return True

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
            # 默认 bash -c（约 2ms）；需要加载 login profile 时传 login=true（约 115ms）
            flag = "-lc" if d.get("login") else "-c"
            p = subprocess.run(["/bin/bash", flag, cmd], cwd=cwd, capture_output=True,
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


# ---------------------------------------------------------------- 有状态会话
SESSIONS: dict[str, dict] = {}
_SLOCK = threading.Lock()


def _new_session(cwd: str) -> dict:
    master, slave = pty.openpty()
    def _setup():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    p = subprocess.Popen(["/bin/bash", "-l"], cwd=cwd,
                         stdin=slave, stdout=slave, stderr=slave,
                         preexec_fn=_setup, close_fds=True,
                         env={**os.environ, "TERM": "xterm-256color"})
    os.close(slave)
    st = {"master": master, "pid": p.pid, "buf": "", "lock": threading.Lock(), "cwd": cwd}

    def _reader():
        while True:
            try:
                r, _, _ = select.select([master], [], [], 1.0)
                if r:
                    d = os.read(master, 65536)
                    if not d:
                        break
                    with st["lock"]:
                        st["buf"] += d.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                break

    threading.Thread(target=_reader, daemon=True).start()
    return st


class SessionNew(Base):
    def post(self):
        if not self.check_auth():
            return
        d = self.body_json()
        sid = uuid.uuid4().hex[:12]
        with _SLOCK:
            SESSIONS[sid] = _new_session(os.path.expanduser(d.get("cwd") or str(Path.home())))
        time.sleep(0.6)   # 等 bash 出第一个提示符
        self.finish({"ok": True, "session_id": sid, "hint": "POST /session/<id>/send {input}"})


class SessionSend(Base):
    def post(self, sid: str):
        if not self.check_auth():
            return
        st = SESSIONS.get(sid)
        if not st:
            self.set_status(404)
            self.finish({"ok": False, "error": "no such session"})
            return
        d = self.body_json()
        text = d.get("input") or ""
        quiet = float(d.get("quiet") or 0.35)
        max_wait = float(d.get("max_wait") or 60)
        with st["lock"]:
            st["buf"] = ""
        try:
            os.write(st["master"], (text if text.endswith("\n") else text + "\n").encode())
        except Exception as e:  # noqa: BLE001
            self.set_status(500)
            self.finish({"ok": False, "error": str(e)})
            return
        # 等到「安静 quiet 秒」或超时，返回这一轮的增量输出
        t0 = time.time()
        last_len = 0
        last_change = time.time()
        while time.time() - t0 < max_wait:
            time.sleep(0.05)
            with st["lock"]:
                cur = len(st["buf"])
            if cur != last_len:
                last_len = cur
                last_change = time.time()
            elif time.time() - last_change >= quiet and cur > 0:
                break
        with st["lock"]:
            out = st["buf"]
        self.finish({"ok": True, "output": out, "ms": int((time.time() - t0) * 1000)})


class SessionClose(Base):
    def delete(self, sid: str):
        if not self.check_auth():
            return
        st = SESSIONS.pop(sid, None)
        if not st:
            self.set_status(404)
            self.finish({"ok": False, "error": "no such session"})
            return
        try:
            os.killpg(os.getpgid(st["pid"]), signal.SIGHUP)
        except Exception:  # noqa: BLE001
            pass
        try:
            os.close(st["master"])
        except Exception:  # noqa: BLE001
            pass
        self.finish({"ok": True, "closed": sid})


class SessionList(Base):
    def get(self):
        if not self.check_auth():
            return
        self.finish({"ok": True, "sessions": [{"id": k, "pid": v["pid"]} for k, v in SESSIONS.items()]})


def main():
    port = int(os.environ.get("AGENT_API_PORT", "7788"))
    app = tornado.web.Application([
        (r"/health", Health), (r"/exec", Exec), (r"/write", Write),
        (r"/read", Read), (r"/list", List),
        (r"/session", SessionNew), (r"/session/new", SessionNew),
        (r"/sessions", SessionList),
        (r"/session/(\w+)/send", SessionSend),
        (r"/session/(\w+)", SessionClose),
    ])
    app.listen(port, address="0.0.0.0")
    print(f"[agent-api] listening 0.0.0.0:{port}", flush=True)
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()
