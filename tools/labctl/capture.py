"""抓一次浏览器的真实操作，把"激活 Notebook"请求和登录态落盘。

用法（有图形界面）：
    python -m labctl.cli capture --url https://gitcode.com/user/meipork/notebook/lab

浏览器会打开，你手动登录 + 点一次"激活 Notebook"，脚本会把：
    state/cookies.json        登录态
    state/start_request.json  原始激活请求（含 body / headers）
    state/lab_endpoint.json   实例的 Jupyter 地址（带 token）
全部存下来，之后 supervisor 就能无人值守重放。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger("labctl.capture")

START_PATHS = ("/aihub/api/v1/notebook",)


class Capture:
    def __init__(self, root: Path, headless: bool = False):
        self.root = root
        self.state = root / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.headless = headless
        self.saved_start = False

    # ---------- 落盘 ----------
    def _save_cookies(self, ctx) -> None:
        path = self.state / "cookies.json"
        ctx.storage_state(path=str(path))
        try:
            js = json.loads(path.read_text(encoding="utf-8"))
            flat = {c["name"]: c["value"] for c in js.get("cookies", [])}
            (self.state / "cookies.json").write_text(
                json.dumps(flat, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:  # noqa: BLE001
            log.warning("cookie 落盘失败: %s", e)

    def _on_request(self, req) -> None:
        try:
            if req.method != "POST":
                return
            if not any(p in req.url for p in START_PATHS):
                return
            if req.url.rstrip("/").endswith("/pause"):
                return
            body = req.post_data
            rec = {"url": req.url, "method": req.method, "headers": dict(req.headers), "body": body}
            (self.state / "start_request.json").write_text(
                json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            try:
                payload = json.loads(body) if body else {}
                (self.state / "start_payload.json").write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except json.JSONDecodeError:
                pass
            self.saved_start = True
            log.info("已捕获激活请求: %s", req.url)
            log.debug("body=%s", body)
        except Exception as e:  # noqa: BLE001
            log.debug("捕获异常: %s", e)

    def _scan_frames(self, ctx) -> None:
        """找一个带 token 的 lab/jupyter 地址存下来。"""
        for page in ctx.pages:
            for fr in page.frames:
                u = fr.url or ""
                if "token=" in u and ("lab" in u or "tree" in u or "jupyter" in u):
                    self._save_endpoint(u)
        for page in ctx.pages:
            u = page.url or ""
            if "token=" in u and ("lab" in u or "tree" in u):
                self._save_endpoint(u)

    def _save_endpoint(self, url: str) -> None:
        path = self.state / "lab_endpoint.json"
        token = url.split("token=", 1)[1].split("&")[0] if "token=" in url else None
        base = url.split("?")[0]
        old = {}
        if path.exists():
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                old = {}
        if old.get("base_url") == base and old.get("token") == token:
            return
        path.write_text(
            json.dumps({"base_url": base, "token": token}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        log.info("已记录 Jupyter 地址: %s", base)

    # ---------- 主流程 ----------
    def run(self, url: str, timeout: int = 900, auto_activate: str | None = None) -> int:
        from playwright.sync_api import sync_playwright

        profile = self.state / "browser-profile"
        profile.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                headless=self.headless,
                viewport={"width": 1440, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.on("request", self._on_request)
            page.goto(url, wait_until="domcontentloaded", timeout=60000)

            if auto_activate:
                try:
                    page.get_by_text(auto_activate, exact=False).first.click(timeout=20000)
                    log.info("已点击「%s」", auto_activate)
                except Exception as e:  # noqa: BLE001
                    log.warning("自动点击失败，请手动点: %s", e)

            t0 = time.time()
            last_cookie = 0.0
            while time.time() - t0 < timeout:
                try:
                    self._scan_frames(ctx)
                    if time.time() - last_cookie > 15:
                        self._save_cookies(ctx)
                        last_cookie = time.time()
                    if self.saved_start and (self.state / "lab_endpoint.json").exists():
                        # 抓到就多等 30s，确保 token 地址稳定
                        if time.time() - t0 > 30 and not self.headless:
                            pass
                except Exception as e:  # noqa: BLE001
                    log.debug("循环异常: %s", e)
                time.sleep(2)

            self._save_cookies(ctx)
            ctx.close()
        log.info(
            "抓取结束: start_request=%s endpoint=%s",
            self.saved_start,
            (self.state / "lab_endpoint.json").exists(),
        )
        return 0


def main(cfg: dict, root: Path, url: str | None, headless: bool, timeout: int) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    target = url or cfg.get("notebook", {}).get(
        "lab_url", "https://gitcode.com/user/meipork/notebook/lab"
    )
    return Capture(root, headless=headless).run(target, timeout=timeout)
