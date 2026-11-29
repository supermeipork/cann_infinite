"""交互式登录 + 抓包：我只负责把浏览器打开，登录和点"激活"由你来。

跑起来以后它会一直挂着（默认 40 分钟），期间：
  * 每 3 秒扫一遍页面里所有 origin 的 localStorage，拿到 access_token 就落盘
  * 每 3 秒存一次 cookie（httpOnly 的也能拿到）
  * 抓到 POST /aihub/api/v1/notebook 就存 start_request.json
  * 看到带 token 的 lab/jupyter 地址就存 lab_endpoint.json
全部写进 state/session.json，labctl 后续直接复用。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger("labctl.login")

TOKEN_PATHS = ("/aihub/api/v1/notebook",)


class LoginCatcher:
    def __init__(self, root: Path, headless: bool = False):
        self.root = root
        self.state = root / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.headless = headless
        self.tokens: dict[str, str] = {}
        self.got_start = False
        self.got_endpoint = False

    # ---------- 落盘 ----------
    def save_session(self, ctx) -> None:
        cookies = {c["name"]: c["value"] for c in ctx.cookies()}
        data = {
            "cookies": cookies,
            "access_token": self.tokens.get("access_token"),
            "refresh_token": self.tokens.get("refresh_token"),
            "xauth_token": self.tokens.get("xauth_token"),
            "updated_at": time.time(),
        }
        (self.state / "session.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # 兼容旧路径
        (self.state / "cookies.json").write_text(
            json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save_start(self, req) -> None:
        body = req.post_data
        rec = {"url": req.url, "method": req.method, "headers": dict(req.headers), "body": body}
        (self.state / "start_request.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            (self.state / "start_payload.json").write_text(
                json.dumps(json.loads(body or "{}"), ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except json.JSONDecodeError:
            pass
        self.got_start = True
        log.info("捕获启动请求: %s", req.url)

    def save_endpoint(self, url: str) -> None:
        token = url.split("token=", 1)[1].split("&")[0] if "token=" in url else None
        base = url.split("?")[0]
        (self.state / "lab_endpoint.json").write_text(
            json.dumps({"base_url": base, "token": token}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.got_endpoint = True
        log.info("捕获 Jupyter 地址: %s", base)

    # ---------- 扫描 ----------
    def scan_tokens(self, ctx) -> None:
        for page in ctx.pages:
            for frame in page.frames:
                try:
                    v = frame.evaluate(
                        "() => { try { return {"
                        "access_token: localStorage.getItem('access_token'),"
                        "refresh_token: localStorage.getItem('refresh_token'),"
                        "xauth_token: localStorage.getItem('xauth_token')} } catch(e) { return null } }"
                    )
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(v, dict) and v.get("access_token"):
                    for k in ("access_token", "refresh_token", "xauth_token"):
                        if v.get(k):
                            self.tokens[k] = v[k]

    def scan_urls(self, ctx) -> None:
        for page in ctx.pages:
            for frame in page.frames:
                u = frame.url or ""
                if "token=" in u and any(k in u for k in ("/lab", "/tree", "jupyter", "/notebook")):
                    self.save_endpoint(u)

    # ---------- 主流程 ----------
    def run(self, url: str, minutes: int = 40) -> int:
        from playwright.sync_api import sync_playwright

        profile = self.state / "browser-profile"
        profile.mkdir(parents=True, exist_ok=True)
        end = time.time() + minutes * 60
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                headless=self.headless,
                executable_path="/usr/bin/chromium",
                viewport={"width": 1440, "height": 900},
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.on(
                "request",
                lambda r: (
                    self.save_start(r)
                    if r.method == "POST" and any(t in r.url for t in TOKEN_PATHS)
                    and not r.url.rstrip("/").endswith("/pause")
                    else None
                ),
            )
            page.goto(url, wait_until="domcontentloaded", timeout=120000)
            log.info("浏览器已打开，等待登录…")
            last = 0.0
            while time.time() < end:
                try:
                    self.scan_tokens(ctx)
                    self.scan_urls(ctx)
                    if self.tokens.get("access_token"):
                        if time.time() - last > 5:
                            self.save_session(ctx)
                            last = time.time()
                except Exception as e:  # noqa: BLE001
                    log.debug("循环异常: %s", e)
                time.sleep(3)
            self.save_session(ctx)
            ctx.close()
        return 0


def main(root: Path, url: str, headless: bool, minutes: int) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(root / "state" / "login.log", encoding="utf-8"),
        ],
    )
    return LoginCatcher(root, headless=headless).run(url, minutes)
