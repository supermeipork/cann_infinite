"""在 Notebook 里执行命令：走 Jupyter kernel 的 ZMQ-over-WebSocket 通道。

为什么不用终端 API：`/api/terminals` 的 pty 输出在平台代理下经常丢包/不刷新，
而 kernel channels 是标准五通道协议，`execute_request -> stream -> execute_reply`
链路稳定，还能拿到返回码。
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

import requests
from websocket import create_connection


class KernelError(RuntimeError):
    pass


class KernelExec:
    def __init__(self, base_url: str, cookies: dict[str, str], timeout: int = 60, fresh: bool = False):
        from .jupyter import normalize_base

        self.base = normalize_base(base_url)
        self.cookies = cookies
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "Mozilla/5.0 labctl"
        for k, v in cookies.items():
            self.s.cookies.set(k, v)
        self._cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items())
        self._kid: str | None = None
        self._fresh = fresh      # True: 每次新建内核，避免占用用户正在用的 python3 内核

    # ---------- kernel 生命周期 ----------
    def kernels(self) -> list[dict]:
        r = self.s.get(f"{self.base}/api/kernels", timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def ensure_kernel(self) -> str:
        if self._kid:
            return self._kid
        if not self._fresh:
            for k in self.kernels():
                if k.get("name") == "python3":
                    self._kid = k["id"]
                    return self._kid
        r = self.s.post(f"{self.base}/api/kernels", json={"name": "python3"}, timeout=self.timeout)
        r.raise_for_status()
        self._kid = r.json()["id"]
        return self._kid

    def close(self) -> None:
        if self._kid:
            try:
                self.s.delete(f"{self.base}/api/kernels/{self._kid}", timeout=10)
            except Exception:  # noqa: BLE001
                pass
            self._kid = None

    # ---------- 执行 ----------
    def exec(self, code: str, timeout: int = 120) -> dict[str, Any]:
        kid = self.ensure_kernel()
        sess = uuid.uuid4().hex
        ws_url = f"{self.base.replace('https://', 'wss://').replace('http://', 'ws://')}/api/kernels/{kid}/channels?session_id={sess}"
        ws = create_connection(
            ws_url, header=[f"Cookie: {self._cookie_hdr}"], origin=self.base, timeout=timeout
        )
        msg_id = uuid.uuid4().hex
        ws.send(
            json.dumps(
                {
                    "header": {
                        "msg_id": msg_id,
                        "username": "labctl",
                        "session": sess,
                        "msg_type": "execute_request",
                        "version": "5.3",
                    },
                    "parent_header": {},
                    "metadata": {},
                    "content": {
                        "code": code,
                        "silent": False,
                        "store_history": False,
                        "user_expressions": {},
                        "allow_stdin": False,
                        "stop_on_error": True,
                    },
                    "channel": "shell",
                    "buffers": [],
                }
            )
        )
        out: list[str] = []
        err: list[str] = []
        result = None
        deadline = time.time() + timeout
        try:
            while time.time() < deadline:
                try:
                    raw = ws.recv()
                except Exception as e:  # noqa: BLE001
                    raise KernelError(f"kernel 通道断开: {e}")
                m = json.loads(raw)
                t = m.get("msg_type") or m.get("header", {}).get("msg_type")
                c = m.get("content", {})
                if t == "stream":
                    (err if c.get("name") == "stderr" else out).append(c.get("text", ""))
                elif t in ("execute_result", "display_data"):
                    result = c.get("data", {}).get("text/plain", result)
                elif t == "error":
                    err.append("\n".join(c.get("traceback", [])[-6:]))
                elif t == "execute_reply" and m.get("parent_header", {}).get("msg_id") in (msg_id, None):
                    break
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        return {"stdout": "".join(out), "stderr": "".join(err), "result": result}

    def shell(self, cmd: str, timeout: int = 120, cwd: str | None = None) -> tuple[int, str]:
        """执行 shell 命令，返回 (rc, 合并输出)。"""
        py = (
            "import subprocess, sys\n"
            f"r = subprocess.run({cmd!r}, shell=True, capture_output=True, text=True, timeout={int(timeout)-5}"
            + (f", cwd={cwd!r}" if cwd else "")
            + ")\n"
            "sys.stdout.write(r.stdout)\n"
            "sys.stderr.write(r.stderr)\n"
            "print('__RC__=%d' % r.returncode)\n"
        )
        res = self.exec(py, timeout=timeout)
        text = res["stdout"] + (("\n[stderr]\n" + res["stderr"]) if res["stderr"].strip() else "")
        rc = -1
        if "__RC__=" in text:
            head, _, tail = text.rpartition("__RC__=")
            rc = int(tail.strip().splitlines()[0]) if tail.strip() else -1
            text = head
        return rc, text.rstrip()


def from_detail(detail: dict, cookies: dict[str, str]) -> KernelExec:
    url = detail.get("access_url") or ""
    if not url:
        raise KernelError("detail 里没有 access_url")
    return KernelExec(url, cookies)
