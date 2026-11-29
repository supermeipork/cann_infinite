#!/usr/bin/env python3
"""容器内自动存档 agent。

在两个小时的硬 TTL 到来之前，把改动推到远端，磁盘被清也无所谓。
  * git 提交 + push        —— 代码/脚本/小文件
  * rclone 同步            —— data / ckpt / models 大文件
  * SIGTERM 兜底           —— pod 被停前通常有 TERM，抢最后一次推送
  * 心跳文件               —— 外部 supervisor 可以据此判断实例是否活着

用法：
    python agent.py --repo /workspace/repo --interval 120
    RCLONE_REMOTE=oss:bucket/labstate python agent.py --repo /workspace/repo --sync-ckpt
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("agent")

STOP = False


def _install_signal_handlers() -> None:
    def handler(signum, _frame):
        global STOP
        log.warning("收到信号 %s，开始最后一次存档", signum)
        STOP = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, handler)
        except Exception:  # noqa: BLE001
            pass


def run(cmd: list[str], cwd: str | None = None, timeout: int = 300) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except FileNotFoundError:
        return 127, f"not found: {cmd[0]}"


class Agent:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.repo = Path(args.repo)
        self.state = Path(args.workspace) / ".agent_state.json"
        self.hb = Path(args.workspace) / ".agent_heartbeat"
        self.last_push = 0.0
        self.pushes = 0
        self.failures = 0

    # ---------- git ----------
    def git(self, *args: str, timeout: int = 300) -> tuple[int, str]:
        return run(["git", *args], cwd=str(self.repo))

    def push(self) -> bool:
        if not (self.repo / ".git").exists():
            log.warning("%s 不是 git 仓库", self.repo)
            return False
        self.git("add", "-A")
        rc, _ = self.git("commit", "-m", f"autosave {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}")
        if rc not in (0, 1):  # 1 = 没东西可提交
            log.debug("commit rc=%s", rc)
        for attempt in range(3):
            rc, out = self.git("push", "origin", self.args.branch, timeout=600)
            if rc == 0:
                self.pushes += 1
                self.last_push = time.time()
                self.save_state("ok")
                log.info("push ok (#%s)", self.pushes)
                return True
            log.warning("push 失败 (%s/3): %s", attempt + 1, out[-300:])
            if "rejected" in out or "fetch first" in out:
                self.git("pull", "--rebase", "--autostash", "origin", self.args.branch, timeout=600)
            time.sleep(5 * (attempt + 1))
        self.failures += 1
        self.save_state("fail")
        return False

    # ---------- rclone ----------
    def sync(self) -> None:
        remote = self.args.rclone_remote or os.environ.get("RCLONE_REMOTE")
        if not remote or not shutil.which("rclone"):
            return
        for sub in self.args.sync_dirs:
            src = Path(self.args.workspace) / sub
            if not src.exists():
                continue
            rc, out = run(
                [
                    "rclone", "copy", str(src), f"{remote}/{sub}",
                    "--transfers", "16", "--checkers", "32",
                    "--max-age", "72h", "--quiet",
                ],
                timeout=1800,
            )
            log.info("rclone %s rc=%s %s", sub, rc, out[-200:] if rc else "")

    # ---------- 状态 ----------
    def save_state(self, status: str) -> None:
        data = {
            "ts": time.time(),
            "iso": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "pushes": self.pushes,
            "failures": self.failures,
            "pid": os.getpid(),
        }
        try:
            self.state.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            self.hb.write_text(str(int(time.time())), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.debug("写状态失败: %s", e)

    def loop(self) -> None:
        log.info("agent 启动 repo=%s interval=%ss", self.repo, self.args.interval)
        last_sync = 0.0
        while not STOP:
            try:
                self.push()
            except Exception as e:  # noqa: BLE001
                log.exception("push 异常: %s", e)
            if self.args.sync_ckpt and time.time() - last_sync > self.args.sync_interval:
                try:
                    self.sync()
                except Exception as e:  # noqa: BLE001
                    log.exception("sync 异常: %s", e)
                last_sync = time.time()
            self.save_state("idle")
            for _ in range(int(self.args.interval)):
                if STOP:
                    break
                time.sleep(1)
        # 收尾
        try:
            self.push()
            if self.args.sync_ckpt:
                self.sync()
        except Exception:  # noqa: BLE001
            log.exception("收尾失败")
        self.save_state("stopped")
        log.info("agent 退出")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", default="/workspace")
    ap.add_argument("--repo", default="/workspace/repo")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--interval", type=int, default=120)
    ap.add_argument("--sync-ckpt", action="store_true")
    ap.add_argument("--sync-dirs", nargs="*", default=["data", "ckpt"])
    ap.add_argument("--sync-interval", type=int, default=600)
    ap.add_argument("--rclone-remote", default=None)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    _install_signal_handlers()
    agent = Agent(args)
    if args.once:
        agent.push()
        if args.sync_ckpt:
            agent.sync()
        agent.save_state("once")
        return 0
    agent.loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
