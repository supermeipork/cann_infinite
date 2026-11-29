"""Jupyter 侧执行通道：实例起来以后，把 restore 命令塞进去。

为什么要绕 Jupyter？因为容器每次重启都是全新磁盘，唯一能"下命令"的入口就是
实例起来之后暴露的 Jupyter Server REST / WebSocket API。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from urllib.parse import quote, urlparse, urlunparse

import requests
from websocket import create_connection  # websocket-client

log = logging.getLogger("labctl.jupyter")


def normalize_base(url: str) -> str:
    """https://host/user/u/xxx/lab/tree/a.ipynb -> https://host/user/u/xxx"""
    p = urlparse(url)
    path = p.path or "/"
    for marker in ("/lab", "/tree", "/notebooks", "/voila"):
        idx = path.find(marker)
        if idx >= 0:
            path = path[:idx]
            break
    if not path.endswith("/"):
        path += "/"
    return urlunparse((p.scheme, p.netloc, path, "", "", "")).rstrip("/")


class Jupyter:
    def __init__(self, base_url: str, token: str | None = None, timeout: int = 20):
        self.base = normalize_base(base_url)
        self.token = token
        self.timeout = timeout
        self.s = requests.Session()
        if token:
            self.s.headers["Authorization"] = f"token {token}"

    # ---------- 基础 ----------
    def _url(self, path: str) -> str:
        url = f"{self.base}/{path.lstrip('/')}"
        if self.token:
            url += ("&" if "?" in url else "?") + "token=" + quote(self.token)
        return url

    def status(self) -> dict:
        r = self.s.get(self._url("/api/status"), timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def ready(self) -> bool:
        try:
            js = self.status()
            return bool(js.get("started", True))
        except Exception as e:  # noqa: BLE001
            log.debug("jupyter 未就绪: %s", e)
            return False

    def list_terminals(self) -> list[dict]:
        r = self.s.get(self._url("/api/terminals"), timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def new_terminal(self) -> str:
        r = self.s.post(self._url("/api/terminals"), json={}, timeout=self.timeout)
        r.raise_for_status()
        return r.json()["name"]

    # ---------- 读文件（用于确认 bootstrap 是否已在本代实例跑过） ----------
    def read_text(self, path: str) -> str | None:
        try:
            r = self.s.get(
                self._url(f"/api/contents/{quote(path)}"),
                params={"content": 1, "type": "file", "format": "text"},
                timeout=self.timeout,
            )
            if r.status_code == 404:
                return None
            r.raise_for_status()
            js = r.json()
            content = js.get("content")
            if js.get("format") == "base64" and content:
                import base64

                return base64.b64decode(content).decode("utf-8", "replace")
            return content
        except Exception as e:  # noqa: BLE001
            log.debug("读取 %s 失败: %s", path, e)
            return None

    # ---------- 执行命令 ----------
    def _ws_url(self, name: str) -> str:
        p = urlparse(self.base)
        scheme = "wss" if p.scheme == "https" else "ws"
        path = p.path.rstrip("/") + f"/terminals/websocket/{name}"
        url = urlunparse((scheme, p.netloc, path, "", "", ""))
        if self.token:
            url += "?token=" + quote(self.token)
        return url

    def run(self, command: str, timeout: int = 60, wait_done: bool = True) -> str:
        """在新终端里执行命令，返回输出。wait_done=False 时提交后立即返回。"""
        name = self.new_terminal()
        ws = create_connection(
            self._ws_url(name),
            timeout=timeout,
            header=[f"Authorization: token {self.token}"] if self.token else None,
            origin=self.base,
        )
        sentinel = f"__LABCTL_DONE_{uuid.uuid4().hex[:8]}__"
        payload = command if not wait_done else f"{command}; echo {sentinel}"
        try:
            ws.send(json.dumps(["set_size", 200, 50]))
            time.sleep(0.3)
            ws.send(json.dumps(["stdin", payload + "\r"]))
            if not wait_done:
                return ""
            buf: list[str] = []
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    msg = ws.recv()
                except Exception:  # noqa: BLE001
                    break
                try:
                    kind, data = json.loads(msg)[:2]
                except Exception:  # noqa: BLE001
                    continue
                if kind == "stdout":
                    buf.append(data)
                    if sentinel in "".join(buf):
                        break
            return "".join(buf)
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.s.delete(self._url(f"/api/terminals/{name}"), timeout=5)
            except Exception:  # noqa: BLE001
                pass
