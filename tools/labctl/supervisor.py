"""守护进程：盯着 Notebook 状态，一关就重新拉起，起来就注入恢复脚本。

状态机（服务端只给这几种）：
    -1 default(未创建) / 0 starting / 1 open / 2 closed / 3 error
    2/-1/3  ->  POST /aihub/api/v1/notebook  (回放"激活")
    0        ->  等
    1        ->  检查 .boot_id，不等于本代 gen 就跑 bootstrap
"""
from __future__ import annotations

import json
import logging
import re
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from .client import (STATUS_LABEL, AiHubClient, ApiError, AuthExpired,
                     dump_cookies, load_cookies, load_session)
from .jupyter import Jupyter
from .kernel import KernelExec

log = logging.getLogger("labctl.supervisor")

GEN_KEYS = (
    "notebook_id",
    "instance_id",
    "pod_name",
    "pod_id",
    "session_id",
    "start_time",
    "started_at",
    "start_at",
)


def _now() -> float:
    return time.time()


def _fmt(ts: float | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))


def _walk_urls(obj: Any, acc: list[str]) -> None:
    if isinstance(obj, dict):
        for v in obj.values():
            _walk_urls(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _walk_urls(v, acc)
    elif isinstance(obj, str):
        s = obj.strip()
        if s.startswith(("http://", "https://")) and any(
            k in s for k in ("jupyter", "/lab", "/tree", "notebook", "token=")
        ):
            acc.append(s)


class Supervisor:
    def __init__(self, cfg: dict, root: Path):
        self.cfg = cfg
        self.root = root
        self.state_dir = (root / cfg.get("state", {}).get("dir", "state")).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.state_dir / "state.json"
        self.events_file = self.state_dir / "events.jsonl"
        self.state: dict = self._load_state()

        api = cfg.get("api", {})
        cookie_path = root / cfg.get("auth", {}).get("cookies", "state/cookies.json")
        session_path = root / "state" / "session.json"
        token = None
        refresh_token = None
        if session_path.exists():
            _sess = json.loads(session_path.read_text(encoding="utf-8"))
            cookies = _sess.get("cookies") or {}
            token = _sess.get("access_token")
            refresh_token = _sess.get("refresh_token")
        elif Path(cookie_path).exists():
            cookies = load_cookies(cookie_path)
        else:
            cookies = {}
        if not cookies:
            raise SystemExit(f"缺少登录态: {cookie_path}，先跑 `labctl login`")
        self.cookies = cookies
        self.cookie_path = Path(cookie_path)
        self.client = AiHubClient(
            base=api.get("base", "https://gitcode.com"),
            origin=api.get("origin", "https://gitcode.com"),
            cookies=cookies,
            timeout=int(api.get("timeout", 30)),
            user_agent=api.get("user_agent"),
            access_token=token,
            refresh_token=refresh_token,
        )
        self.session_path = session_path

        nb = cfg.get("notebook", {})
        self.poll = float(nb.get("poll_interval", 20))
        self.start_timeout = float(nb.get("start_timeout", 600))
        self.cooldown_base = float(nb.get("cooldown", 90))
        self.replay_file = root / nb.get("start_request", "state/start_request.json")
        self.payload_file = root / nb.get("payload", "state/start_payload.json")
        self.auto_start = bool(nb.get("auto_start", True))

        bs = cfg.get("bootstrap", {})
        self.boot_mode = bs.get("mode", "auto")
        self.boot_cmd_tpl = bs.get(
            "command", "BOOT_GEN='{gen}' bash /opt/atomgit/restore/bootstrap.sh"
        )
        self.marker_path = bs.get("marker", ".boot_id")
        self.boot_timeout = float(bs.get("timeout", 900))
        self.local_script = bs.get("local_script")
        sy = cfg.get("sync", {})
        self.sync_enabled = bool(sy.get("enabled", True))
        self.sync_interval = float(sy.get("interval", 180))
        self.sync_dir = (root / sy.get("dir", "state/userdata"))
        self.sync_dir.mkdir(parents=True, exist_ok=True)
        self.sync_use_artifact = bool(sy.get("use_artifact", False))
        self.use_parts = bool(sy.get("use_parts", False))
        # SSH_ONLY：只恢复 sshd 所需的最小集合，跳过 dsh/cloudflared/agent-api
        self.ssh_only = bool((cfg.get("bootstrap", {}) or {}).get("env", {}).get("SSH_ONLY") == "1")   # 离线兜底才回传 177MB 分片
        self._last_sync = 0.0
        self._restored_at = 0.0
        self._last_stack_check = 0.0
        self._stack_busy = False
        self.lab_base_override = bs.get("lab_base_url")
        self.token_override = bs.get("token")
        self._last_auth_warn = 0.0
        # bootstrap 放后台线程，避免"注入脚本"阻塞状态轮询（否则会漏掉关机事件）
        self._boot_thread: threading.Thread | None = None
        self._boot_gen: str | None = None
        self._current_gen: str | None = None

    # ---------------- 状态持久化 ----------------
    def _load_state(self) -> dict:
        if self.state_file.exists():
            try:
                return json.loads(self.state_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                log.warning("state.json 损坏，重建")
        return {"epoch": 0, "booted_gen": None, "last_status": None, "opens": [], "starts": 0}

    def _save_state(self) -> None:
        self.state_file.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _event(self, **kw) -> None:
        kw["ts"] = _now()
        kw["t"] = _fmt(kw["ts"])
        with self.events_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(kw, ensure_ascii=False) + "\n")

    # ---------------- 状态归一 ----------------
    @staticmethod
    def _status_of(raw: dict) -> int:
        s = raw.get("status", -1)
        try:
            return int(s)
        except (TypeError, ValueError):
            return {"running": 1, "open": 1, "stopped": 2, "closed": 2}.get(str(s).lower(), -1)

    def _gen(self, raw: dict) -> str:
        parts = [f"{k}={raw[k]}" for k in GEN_KEYS if raw.get(k) not in (None, "", 0)]
        return "|".join(parts) if parts else "gen-unknown"

    # ---------------- 启动 ----------------
    def _start_payload(self) -> dict | None:
        for p in (self.payload_file, self.replay_file):
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                if p is self.payload_file:
                    return data.get("body", data)
                body = data.get("body")
                if isinstance(body, str):
                    try:
                        return json.loads(body)
                    except json.JSONDecodeError:
                        return None
                return body
        return None

    @staticmethod
    def _build_payload(raw: dict) -> dict | None:
        ds = raw.get("default_setting") or {}
        p = {
            "flavor_id": ds.get("flavor_id") or raw.get("flavor_id"),
            "image_id": ds.get("image_id") or raw.get("image_id"),
            "calculation_type": ds.get("calculation_type") or raw.get("calculation_type") or 1,
            "is_default": 1,
        }
        return p if p["flavor_id"] and p["image_id"] else None

    def _do_start(self, raw: dict) -> bool:
        try:
            op = self.client.enable_operation()
            if op.get("enable") is False or op.get("enabled") is False:
                reason = op.get("message") or op.get("reason") or "平台拒绝激活"
                log.error("平台不允许激活: %s", reason)
                self.state["blocked_until"] = _now() + 1800
                self._save_state()
                self._event(action="start_blocked", reason=str(reason)[:200])
                return False
        except AuthExpired:
            raise
        except Exception as e:  # noqa: BLE001
            log.debug("enable_operation 不可用: %s", e)

        try:
            if self.replay_file.exists():
                captured = json.loads(self.replay_file.read_text(encoding="utf-8"))
                self.client.replay(captured)
                log.info("已回放激活请求 (capture)")
            else:
                payload = self._start_payload() or self._build_payload(raw)
                if payload is None:
                    log.error("没有启动参数，且 detail 里也拼不出（缺 flavor_id/image_id）")
                    return False
                self.client.start(payload)
                log.info("已发送启动请求 (payload)")
        except ApiError as e:
            log.error("启动失败: %s", e)
            self._event(action="start_failed", error=str(e)[:300])
            self.state["fail_streak"] = int(self.state.get("fail_streak", 0)) + 1
            backoff = min(self.cooldown_base * (2 ** (self.state["fail_streak"] - 1)), 1800)
            self.state["blocked_until"] = _now() + backoff
            self._save_state()
            return False

        self.state["starts"] = int(self.state.get("starts", 0)) + 1
        self.state["fail_streak"] = 0
        self.state["last_start_ts"] = _now()
        self._save_state()
        self._event(action="start_sent", notebook_id=raw.get("notebook_id"))
        return True

    # ---------------- bootstrap ----------------
    def _discover_lab(self, raw: dict) -> tuple[str | None, str | None]:
        if self.lab_base_override:
            return self.lab_base_override, self.token_override
        cache = self.state_dir / "lab_endpoint.json"
        if cache.exists():
            try:
                js = json.loads(cache.read_text(encoding="utf-8"))
                if js.get("base_url"):
                    return js["base_url"], js.get("token") or self.token_override
            except Exception:  # noqa: BLE001
                pass
        urls: list[str] = []
        _walk_urls(raw, urls)
        for u in urls:
            token = None
            if "token=" in u:
                token = u.split("token=", 1)[1].split("&")[0]
            return u, token or self.token_override
        return None, self.token_override

    def _bootstrap(self, raw: dict, gen: str) -> bool:
        if self.boot_mode == "off":
            self.state["booted_gen"] = gen
            self._save_state()
            return True

        base, token = self._discover_lab(raw)
        if not base:
            log.warning("拿不到 Jupyter 地址：检查 detail.access_url 或配 bootstrap.lab_base_url")
            self._event(action="bootstrap_no_endpoint")
            return False

        jp = Jupyter(base, token)
        deadline = _now() + self.boot_timeout
        while _now() < deadline:
            if self._current_gen != gen:
                log.info("实例已换代，放弃本代 bootstrap (%s)", gen)
                return False
            if jp.ready():
                break
            time.sleep(5)
        else:
            log.warning("等待 Jupyter 就绪超时")
            self._event(action="bootstrap_timeout")
            return False

        # 本代是否已执行过（marker 在容器里，盘被清就自然没了）
        marker = ""
        try:
            from .kernel import KernelExec

            marker = KernelExec(base, self.cookies).shell(
                "cat /opt/atomgit/.labctl/boot_id 2>/dev/null"
            )[1].strip()
        except Exception as e:  # noqa: BLE001
            log.debug("读 marker 失败: %s", e)
        if marker == gen:
            log.info("本代已 bootstrap 过 (%s)", gen)
            self.state["booted_gen"] = gen
            self._save_state()
            return True

        ok = False
        for attempt in range(1, 4):
            try:
                ok, out = self._run_bootstrap(base, token, gen)
            except Exception as e:  # noqa: BLE001
                log.warning("bootstrap 第 %s 次异常: %s", attempt, e)
                ok = False
            if ok:
                self.state["boot_fail"] = 0
                break
            log.warning("bootstrap 第 %s 次失败，30s 后重试", attempt)
            time.sleep(30)
        if ok and self.sync_enabled:
            try:
                self._sync_restore(base)
            except Exception as e:  # noqa: BLE001
                log.warning("状态恢复失败: %s", e)
        if ok:
            self.state["booted_gen"] = gen
            self.state["last_boot_ts"] = _now()
            self._save_state()
            self._event(action="bootstrap", gen=gen)
        else:
            # 连续失败就退避，别每 20 秒重灌一次
            fails = int(self.state.get("boot_fail", 0)) + 1
            self.state["boot_fail"] = fails
            self.state["boot_blocked_until"] = _now() + min(60 * (2 ** (fails - 1)), 900)
            self._save_state()
            self._event(action="bootstrap_failed", gen=gen, fails=fails)
        return ok

    def _run_bootstrap(self, base: str, token: str | None, gen: str) -> tuple[bool, str]:
        """本地脚本优先（不依赖容器里有没有文件），否则用配置里的命令。"""
        if self.local_script:
            import base64

            boot = (self.root / self.local_script).resolve()
            sync = (self.root / "container" / "state_sync.sh").resolve()
            boot_b64 = base64.b64encode(boot.read_bytes()).decode()
            sync_b64 = base64.b64encode(sync.read_bytes()).decode() if sync.exists() else ""
            cmds = [
                "mkdir -p /opt/atomgit/.labctl /opt/atomgit/labstate",
                f"python3 -c \"import base64,pathlib;pathlib.Path('/opt/atomgit/.labctl/boot.sh')"
                f".write_bytes(base64.b64decode('{boot_b64}'))\"",
                "bash -n /opt/atomgit/.labctl/boot.sh",
            ]
            if sync_b64:
                cmds.insert(2, f"python3 -c \"import base64,pathlib;pathlib.Path('/opt/atomgit/labstate/state_sync.sh')"
                               f".write_bytes(base64.b64decode('{sync_b64}'))\"")
            cmds += [
                f"BOOT_GEN='{gen}' {self._boot_env()} bash /opt/atomgit/.labctl/boot.sh",
                f"printf '%s' '{gen}' > /opt/atomgit/.labctl/boot_id",
            ]
            log.info("上传并执行本地脚本: %s", boot.name)
            return self._run_remote(base, token, " && ".join(cmds))
        cmd = self.boot_cmd_tpl.format(gen=gen)
        log.info("注入 bootstrap: %s", cmd)
        return self._run_remote(base, token, cmd)

    def _boot_env(self) -> str:
        """把 config.bootstrap.env 拼成 VAR=VAL 前缀。"""
        env = (self.cfg.get("bootstrap", {}) or {}).get("env") or {}
        if not isinstance(env, dict):
            return ""
        import shlex
        return " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items())

    def _run_remote(self, base: str, token: str | None, cmd: str) -> tuple[bool, str]:
        """优先 kernel 通道（稳定），失败退回终端 WebSocket。"""
        try:
            from .kernel import KernelExec

            k = KernelExec(base, self.cookies, fresh=True)   # 专用内核，不阻塞用户的 cell
            try:
                rc, out = k.shell(cmd, timeout=min(self.boot_timeout, 1200))
            finally:
                k.close()
            return rc == 0, out
        except Exception as e:  # noqa: BLE001
            log.debug("kernel 通道不可用（%s），退回终端", e)
        jp = Jupyter(base, token)
        return True, jp.run(cmd, timeout=min(self.boot_timeout, 600))

    # ---------------- 用户态同步 ----------------
    def _container_request(self, method: str, base: str, path: str, **kw):
        import requests

        from .jupyter import normalize_base

        sess = requests.Session()
        sess.headers["User-Agent"] = "Mozilla/5.0 labctl"
        for k, v in self.cookies.items():
            sess.cookies.set(k, v)
        root_url = normalize_base(base)          # access_url 带 /lab，不剥掉会拿到 JupyterLab 的 HTML
        return sess.request(method, f"{root_url}/api/contents/{path}", timeout=120, **kw)

    def _push_files_parallel(self, base: str, items, workers: int = 6) -> None:
        """并发 PUT（每个线程独立 Session）。实测 188MB/10 片：串行 ~200s → 并发 38s。"""
        import base64 as b64mod
        from concurrent.futures import ThreadPoolExecutor

        def one(item):
            local, remote = item
            try:
                data = b64mod.b64encode(local.read_bytes()).decode()
                r = self._container_request("PUT", base, remote,
                                            json={"type": "file", "format": "base64", "content": data})
                if r.status_code >= 400:
                    log.warning("并发 PUT %s -> %s", remote, r.status_code)
                return r.status_code
            except Exception as e:  # noqa: BLE001
                log.warning("并发 PUT %s 异常: %s", remote, e)
                return 0

        t0 = _now()
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(one, items))
        log.info("并发上传 %s 个文件，耗时 %.1fs", len(items), _now() - t0)

    def _push_file(self, base: str, local, remote: str, k) -> bool:
        """PUT 到 /api/contents；被 WAF 413 时退回到内核写文件。"""
        import base64 as b64mod
        import time as _t

        data = local.read_bytes()
        payload = b64mod.b64encode(data).decode()
        for attempt in range(3):
            try:
                r = self._container_request("PUT", base, remote,
                                            json={"type": "file", "format": "base64", "content": payload})
                if r.status_code < 400:
                    return True
                log.warning("PUT %s -> %s（第 %s 次）", remote, r.status_code, attempt + 1)
            except Exception as e:  # noqa: BLE001
                log.warning("PUT %s 异常: %s", remote, e)
            _t.sleep(10 * (attempt + 1))
        # 兜底：内核里分块写（单条 WS 消息有大小限制，切 30KB）
        try:
            dest = f"/opt/atomgit/{remote}"
            k.exec(f"import pathlib; p=pathlib.Path({dest!r}); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b'')",
                   timeout=60)
            for i in range(0, len(data), 30000):
                part = b64mod.b64encode(data[i:i + 30000]).decode()
                k.exec(f"import base64,pathlib; pathlib.Path({dest!r}).open('ab').write(base64.b64decode({part!r}))",
                       timeout=60)
            log.info("已用内核通道分块写入 %s（%s 字节）", remote, len(data))
            return True
        except Exception as e:  # noqa: BLE001
            log.error("写入 %s 失败: %s", remote, e)
            return False

    def _sync_restore(self, base: str) -> None:
        """把本地快照推回容器并解包、补装 pip 包。"""
        import base64 as b64mod

        tar = self.sync_dir / "userdata.tar.gz"
        pipf = self.sync_dir / "pip.txt"
        if not tar.exists():
            log.info("本地没有快照，跳过恢复")
            return
        basef = self.sync_dir / "baseline.txt"
        deltaf = self.sync_dir / "delta.txt"
        try:
            deltaf.write_text(self._pip_delta(pipf, basef), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("计算 pip 增量失败: %s", e)
        k = KernelExec(base, self.cookies, fresh=True)
        try:
            try:
                self._container_request("PUT", base, "labstate", json={"type": "directory"})
            except Exception:  # noqa: BLE001
                pass
            dsh_home = self.sync_dir / "dsh-home.tgz"
            keyf = self.sync_dir / "api-key"
            # 小文件优先（dsh-home 里就有插件、会话、凭据），大包最后且失败不致命
            pairs = []
            if dsh_home.exists():
                pairs.append((dsh_home, "labstate/dsh-home.tgz"))
            if keyf.exists():
                pairs.append((keyf, "labstate/api-key"))
            for name in ("ssh-pass", "ssh-user", "api-token", "ttyd-pass", "ssh_host_rsa_key"):
                f = self.sync_dir / name
                if f.exists():
                    pairs.append((f, f"labstate/{name}"))
            ws = self.sync_dir / "workspace.tgz"
            if ws.exists():
                pairs.append((ws, "labstate/workspace.tgz"))
            ttyd_bin = self.sync_dir / "ttyd.bin"
            ttyd_pw = self.sync_dir / "ttyd-pass"
            if ttyd_bin.exists():
                pairs.append((ttyd_bin, "labstate/ttyd.bin"))
            if ttyd_pw.exists():
                pairs.append((ttyd_pw, "labstate/ttyd-pass"))
            pairs += [(pipf, "labstate/pip.txt"), (basef, "labstate/baseline.txt"),
                      (deltaf, "labstate/delta.txt")]   # userdata.tar.gz 必 413，不再尝试
            for local, remote in pairs:
                if local.exists():
                    try:
                        self._push_file(base, local, remote, k)
                    except Exception as e:  # noqa: BLE001
                        log.warning("推送 %s 失败（继续恢复其余部分）: %s", remote, e)

            parts = sorted(self.sync_dir.glob("opt-dsh.part-*")) if self.sync_use_artifact else []
            if parts:
                log.info("上传 dsh 分片 %s 个（共 %.0fMB）", len(parts),
                         sum(p.stat().st_size for p in parts) / 1048576)
                self._push_files_parallel(base, [(p, f"labstate/{p.name}") for p in parts], workers=6)
                k.shell("cat /opt/atomgit/labstate/opt-dsh.part-* > /tmp/opt-dsh.tar.gz && "
                        "tar -C / -xzpf /tmp/opt-dsh.tar.gz && rm -f /tmp/opt-dsh.tar.gz; "
                        "sudo -n ln -sf /usr/local/node-v20.18.0/bin/node /usr/local/bin/node; "
                        "sudo -n ln -sf /usr/local/node-v20.18.0/bin/npm /usr/local/bin/npm; "
                        "sudo -n ln -sf /usr/local/node-v20.18.0/bin/dsh /usr/local/bin/dsh", timeout=600)

            rc, out = k.shell("bash /opt/atomgit/labstate/state_sync.sh restore", timeout=600)
            log.info("恢复完成 rc=%s %s", rc, (out or "")[-200:].replace("\n", " "))
            rc2, n2 = k.shell("find $HOME/.dsh/sessions -name '*.zstd' 2>/dev/null | wc -l", timeout=40)
            n_sess = int((n2 or "0").strip() or 0)
            expect = self._host_sessions
            if n_sess < expect:
                log.warning("恢复校验失败：sessions=%s < 期望 %s，本次不算恢复成功", n_sess, expect)
                return
            log.info("恢复校验通过：sessions=%s", n_sess)
            self._restored_at = _now()
        finally:
            k.close()

    @staticmethod
    def _pip_delta(pipf, basef) -> str:
        """按包名比较，忽略 @ file:// 这种本地直装条目。"""
        def names(path):
            out = set()
            if not path.exists():
                return out
            for line in path.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or " @ " in s:
                    continue
                for sep in ("==", ">=", "<=", "~=", "!="):
                    if sep in s:
                        s = s.split(sep)[0]
                        break
                out.add(s.lower())
            return out

        base = names(basef)
        lines = []
        if pipf.exists():
            for line in pipf.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or " @ " in s:
                    continue
                n = s
                for sep in ("==", ">=", "<=", "~=", "!="):
                    if sep in n:
                        n = n.split(sep)[0]
                        break
                if n.lower() not in base and re.match(r"^[A-Za-z0-9_.\-]+==\d", s):
                    lines.append(s)
        return "\n".join(lines) + ("\n" if lines else "")

    @property
    def _host_sessions(self) -> int:
        """本地快照里有多少个会话文件（用 tar 列表统计，1.4MB 包，秒级）。"""
        p = self.sync_dir / "dsh-home.tgz"
        if not p.exists():
            return 0
        try:
            import subprocess
            out = subprocess.run(["tar", "-tzf", str(p)], capture_output=True, text=True, timeout=20).stdout
            return sum(1 for line in out.splitlines() if line.endswith(".zstd"))
        except Exception:  # noqa: BLE001
            return 0

    def _sync_pull(self, base: str) -> None:
        """容器内打快照 -> 拉到本地 state/userdata。"""
        import base64 as b64mod

        k = KernelExec(base, self.cookies, fresh=True)
        try:
            k.shell("bash /opt/atomgit/labstate/state_sync.sh collect", timeout=600)
        finally:
            k.close()
        for remote, name in (("labstate/opt-dsh.tar.gz", "opt-dsh.tar.gz"),
                             ("labstate/dsh-home.tgz", "dsh-home.tgz"),
                             ("labstate/workspace.tgz", "workspace.tgz"),
                             ("labstate/pip.txt", "pip.txt"),
                             ("labstate/baseline.txt", "baseline.txt"),
                             ("labstate/meta.json", "meta.json")):
            meta = self._container_request("GET", base, remote, params={"content": 0})
            if meta.status_code == 200:
                try:
                    m = meta.json()
                    dst0 = self.sync_dir / name
                    if dst0.exists() and m.get("size") == dst0.stat().st_size:
                        continue          # 大小一致就跳过下载
                except Exception:  # noqa: BLE001
                    pass
            r = self._container_request("GET", base, remote, params={"content": 1, "format": "base64"})
            if r.status_code != 200:
                log.debug("拉取 %s 失败 %s", remote, r.status_code)
                continue
            content = r.json().get("content") or ""
            data = b64mod.b64decode(content)
            dst = self.sync_dir / name
            # 关键保护：新实例刚起来时 ~/.dsh 是空的，绝不能拿空包覆盖本地好快照
            if dst.exists() and dst.stat().st_size > len(data) * 1.2 and len(data) > 0:
                log.warning("跳过覆盖 %s（本地 %d B > 远端 %d B，疑似空快照）",
                            name, dst.stat().st_size, len(data))
                continue
            if dst.exists() and dst.stat().st_size > 0:
                dst.with_suffix(dst.suffix + ".bak").write_bytes(dst.read_bytes())
            dst.write_bytes(data)
        # 大文件按分片拉
        try:
            r = self._container_request("GET", base, "labstate", params={"content": 1})
            if r.status_code == 200:
                names = [e["name"] for e in (r.json().get("content") or []) if e["name"].startswith("opt-dsh.part-")]
                for name in sorted(names):
                    rr = self._container_request("GET", base, f"labstate/{name}", params={"content": 1, "format": "base64"})
                    if rr.status_code == 200:
                        (self.sync_dir / name).write_bytes(b64mod.b64decode(rr.json().get("content") or ""))
                if names:
                    log.info("已拉取 dsh 分片 %s 个", len(names))
        except Exception as e:  # noqa: BLE001
            log.warning("拉取 dsh 分片失败: %s", e)

        self._last_sync = _now()
        tar = self.sync_dir / "userdata.tar.gz"
        log.info("已同步用户态快照 %s MB", round(tar.stat().st_size / 1048576, 2) if tar.exists() else 0)

    def _ensure_ssh_only_health(self, base: str) -> None:
        """SSH_ONLY 三层健康检查：进程 → LISTEN(0A) → SSH banner 握手。"""
        k = KernelExec(base, self.cookies, fresh=True)
        try:
            rc, out = k.shell(
                "P=$(pgrep -c -f '[s]shd-paramiko' 2>/dev/null || echo 0); "
                "L=$(awk 'NR>1 && $2 ~ /:08AE$/ && $4==\"0A\"' /proc/net/tcp | wc -l); "
                "B=$(timeout 5 bash -c 'exec 3<>/dev/tcp/127.0.0.1/2222; head -c 20 <&3' 2>/dev/null | grep -c SSH-); "
                "echo \"proc=$P listen=$L banner=$B\"", timeout=40)
            log.info("SSH_ONLY 健康: %s", (out or "").strip())
            if "listen=0" in (out or "") or "banner=0" in (out or ""):
                log.warning("SSH_ONLY: sshd 不健康（listen/banner 失败），强制重启")
                k.shell(
                    "if [ -f $HOME/.dshweb/sshd.pid ]; then kill -9 $(cat $HOME/.dshweb/sshd.pid) 2>/dev/null || true; rm -f $HOME/.dshweb/sshd.pid; fi; sleep 1; "
                    "setsid -f /opt/venv/bin/python $HOME/cann_infinite/bin/sshd-paramiko.py "
                    "> $HOME/.dshweb/sshd.log 2>&1; sleep 3; "
                    "(exec 3<>/dev/tcp/127.0.0.1/2222) 2>/dev/null && echo restart_ok || echo restart_fail",
                    timeout=60)
        finally:
            k.close()

    def _ensure_stack(self, raw: dict) -> None:
        """保证 dsh web + 网关在跑：仓库不在就上传瘦身包，wrapper 坏了就重建。"""
        base, _tok = self._discover_lab(raw)
        if not base:
            log.warning("自愈：拿不到 access_url，跳过本轮")
            return
        import threading

        if self._stack_busy:
            self._stack_busy = False  # 线程没收尾也要能重来

        def work():
            try:
                self._upload_repo(base)      # 内部按内容 hash 去重
                if self.ssh_only:
                    # 快路径：最小集合 —— slim 包 + dsh-home(ssh-pass) + paramiko + sshd
                    # 跳过：187MB dsh 依赖、cloudflared 分片、cf 凭据、CANN
                    t0 = _now()
                    # 0) 先做健康检查：三层全过就跳过本次自愈（不无条件重启！）
                    try:
                        k0 = KernelExec(base, self.cookies, fresh=True)
                        try:
                            _rc, _out = k0.shell(
                                "P=$(pgrep -c -f '[s]shd -f' 2>/dev/null || echo 0); "
                                "L=$(awk 'NR>1 && $2 ~ /:08AE$/ && $4==\"0A\"' /proc/net/tcp 2>/dev/null | wc -l); "
                                "B=$(/opt/venv/bin/python -c \"import socket,sys;s=socket.socket();s.settimeout(4);\n"
                                "ok=s.connect_ex(('127.0.0.1',2222))==0\n"
                                "d=s.recv(64) if ok else b''\n"
                                "print(1 if d.startswith(b'SSH-') else 0)\" 2>/dev/null || echo 0); "
                                "T=$(pgrep -c -f '[t]unnel --config' 2>/dev/null || echo 0); "
                                "echo \"proc=$P listen=$L banner=$B tunnel=$T\"",
                                timeout=40)
                            line = (_out or "").strip()
                            log.info("SSH_ONLY 健康: %s", line)
                            # 版本是否落后（落后就必须部署，不能因为健康就跳过）
                            _rc2, _vout = k0.shell(
                                "echo \"have=$(cat /opt/atomgit/cann_infinite/VERSION 2>/dev/null)\"; "
                                "echo \"want=$(tar -xzOf /opt/atomgit/cann_infinite_slim.tgz ./VERSION 2>/dev/null | head -1)\"",
                                timeout=40)
                            have = want = ""
                            for ln in (_vout or "").splitlines():
                                if ln.startswith("have="): have = ln[5:].strip()
                                elif ln.startswith("want="): want = ln[5:].strip()
                            if want and have != want:
                                log.info("SSH_ONLY 版本落后 (%s -> %s)，强制部署", have or "空", want)
                            elif "listen=0" not in line and "banner=0" not in line and "tunnel=0" not in line:
                                log.info("SSH_ONLY 全部健康且版本一致(%s)，跳过自愈", have)
                                if self._restored_at == 0:
                                    self._restored_at = _now()
                                return
                            log.warning("SSH_ONLY 不健康，执行修复: %s", line)
                        finally:
                            k0.close()
                    except Exception as e:  # noqa: BLE001
                        # kernel 未就绪（502/超时）是启动初期的常态，等下一轮再试
                        msg = str(e)
                        if "502" in msg or "Bad Gateway" in msg or "timeout" in msg.lower():
                            log.info("SSH_ONLY kernel 尚未就绪，等待下一轮: %s", msg[:60])
                            if self._restored_at == 0:
                                self._restored_at = _now()
                            return
                        log.warning("SSH_ONLY 健康检查异常: %s", e)

                    # ── 流水线：小文件先走（sshd 最早可用），cloudflared 压缩包并行 ──
                    try:
                        import threading as _th
                        k = KernelExec(base, self.cookies, fresh=True)
                        try:
                            slim = self.sync_dir / "cann_infinite_slim.tgz"
                            if not slim.exists():
                                import subprocess
                                repo = self.root.parent / "cann_infinite_repo"
                                if (repo / "bin").exists():
                                    subprocess.run(["tar", "-C", str(repo), "-czf", str(slim),
                                                    "--exclude=assets/dsh-parts", "--exclude=assets/cf",
                                                    "--exclude=docs", "--exclude=.git", "."],
                                                   capture_output=True)

                            # ── A 组：sshd 依赖（约 10.5MB，5 并发）──
                            a_items = []
                            if slim.exists():
                                a_items.append((slim, "cann_infinite_slim.tgz"))
                            rt = self.sync_dir / "sshd_rt.tgz"
                            if rt.exists():
                                a_items.append((rt, "labstate/sshd_rt.tgz"))
                            home = self.sync_dir / "dsh-home.tgz"
                            if home.exists():
                                a_items.append((home, "labstate/dsh-home.tgz"))
                            for name in ("ssh-pass", "ssh-user", "ssh_host_ed25519_key",
                                         "cert.pem", "cf-config.yml",
                                         "d20a87aa-4dc6-4b00-bb90-66ad0369425a.json"):
                                f = self.sync_dir / name
                                if f.exists():
                                    dest = f"cfstate/{name}" if name in (
                                        "cert.pem", "cf-config.yml",
                                        "d20a87aa-4dc6-4b00-bb90-66ad0369425a.json") else f"labstate/{name}"
                                    a_items.append((f, dest))
                                elif name in ("cf-config.yml",):
                                    log.warning("SSH_ONLY: 本地缺 %s（隧道会起不来）", name)

                            # ── B 组：cloudflared 压缩包（18MB，5 并发）在后台线程推 ──
                            cfg_parts = sorted(self.sync_dir.glob("cfg.part-*"))
                            cf_done = _th.Event()

                            def _push_cf():
                                try:
                                    if cfg_parts:
                                        self._push_files_parallel(
                                            base, [(p_, f"labstate/{p_.name}") for p_ in cfg_parts],
                                            workers=5)
                                        log.info("SSH_ONLY: cloudflared 压缩包已推 %.1fMB",
                                                 sum(p_.stat().st_size for p_ in cfg_parts) / 1048576)
                                except Exception as e:  # noqa: BLE001
                                    log.warning("cloudflared 推送失败: %s", e)
                                finally:
                                    cf_done.set()

                            _th.Thread(target=_push_cf, daemon=True).start()

                            # cfstate 目录先建好（并发 PUT 到不存在的目录会失败）
                            cf_items = [(f_, d_) for f_, d_ in a_items if d_.startswith("cfstate/")]
                            a_items = [(f_, d_) for f_, d_ in a_items if not d_.startswith("cfstate/")]
                            try:
                                k.exec("import pathlib; pathlib.Path('/opt/atomgit/cfstate').mkdir(parents=True, exist_ok=True)",
                                       timeout=30)
                                k.exec("import pathlib; pathlib.Path('/opt/atomgit/labstate').mkdir(parents=True, exist_ok=True)",
                                       timeout=30)
                            except Exception:  # noqa: BLE001
                                pass

                            # A 组并发推
                            if a_items:
                                self._push_files_parallel(base, a_items, workers=5)
                                log.info("SSH_ONLY: 关键文件已推 %.1fMB",
                                         sum(f_.stat().st_size for f_, _ in a_items) / 1048576)
                            # 凭据串行推（3 个小文件，不占时间）
                            for f_, d_ in cf_items:
                                ok_p = self._push_file(base, f_, d_, k)
                                log.info("SSH_ONLY: 凭据 %s -> %s", d_, "OK" if ok_p else "失败")

                            # ── A 组推完就立刻起 sshd（不等 cloudflared）──
                            rc, out = k.shell(
                                "mkdir -p $HOME/cann_infinite\n"
                                "bash $HOME/cann_infinite/bin/dshstack.sh ensure_repo 2>/dev/null || "
                                "{ rm -rf $HOME/cann_infinite; mkdir -p $HOME/cann_infinite; "
                                "  tar xzf $HOME/cann_infinite_slim.tgz -C $HOME/cann_infinite 2>/dev/null; }\n"
                                "chmod +x $HOME/cann_infinite/bin/*.sh $HOME/cann_infinite/bin/*.py 2>/dev/null || true\n"
                                "bash $HOME/cann_infinite/bin/dshstack.sh start_sshd 2>&1 | tail -3\n"
                                "for i in 1 2 3 4 5 6 7 8; do sleep 1; "
                                "(exec 3<>/dev/tcp/127.0.0.1/2222) 2>/dev/null && { echo sshd_up; break; }; done\n",
                                timeout=120)
                            log.info("SSH_ONLY sshd rc=%s | %s", rc,
                                     (out or "").replace("\n", " ")[-120:])

                            # ── 等 cloudflared 推完 → 解压 → 起隧道 ──
                            if not cf_done.wait(180):
                                log.warning("SSH_ONLY: cloudflared 推送超时")
                            if cfg_parts:
                                rc2, out2 = k.shell(
                                    "mkdir -p $HOME/tunnel $HOME/cfstate\n"
                                    "[ -s $HOME/tunnel/cloudflared ] || { "
                                    "  cat $HOME/labstate/cfg.part-* | gunzip > $HOME/tunnel/cloudflared.new 2>/dev/null && "
                                    "  chmod +x $HOME/tunnel/cloudflared.new && mv -f $HOME/tunnel/cloudflared.new $HOME/tunnel/cloudflared; }\n"
                                    "chmod +x $HOME/tunnel/cloudflared 2>/dev/null\n"
                                    "echo cf_size=$(stat -c%s $HOME/tunnel/cloudflared 2>/dev/null || echo 0)\n"
                                    # 杀掉所有残留隧道进程（多进程会抢注册、互相踢下线）
                                    "for _t in $(pgrep -f 'tunnel --config' 2>/dev/null); do "
                                    "  [ \"$_t\" = \"$$\" ] && continue; [ \"$_t\" = \"$PPID\" ] && continue; "
                                    "  kill -9 \"$_t\" 2>/dev/null; done; sleep 1\n"
                                    "rm -f $HOME/.dshweb/tunnel.pid\n"
                                    "setsid -f $HOME/tunnel/cloudflared tunnel --config $HOME/cfstate/cf-config.yml run "
                                    "> $HOME/.dshweb/cf.log 2>&1\n"
                                    "for i in $(seq 1 20); do sleep 1; "
                                    "  grep -q 'Registered tunnel connection' $HOME/.dshweb/cf.log 2>/dev/null && break; done\n"
                                    "echo registered=$(grep -c 'Registered tunnel connection' $HOME/.dshweb/cf.log 2>/dev/null || echo 0)\n"
                                    "echo tunnels=$(pgrep -c -f 'tunnel --config' 2>/dev/null || echo 0)\n"
                                    "for _t in $(pgrep -f 'tunnel --config'); do echo $_t > $HOME/.dshweb/tunnel.pid; break; done\n",
                                    timeout=120)
                                log.info("SSH_ONLY 隧道: %s",
                                         (out2 or "").replace("\n", " ")[-120:])
                            log.info("SSH_ONLY 推送完成 %.1fs", _now() - t0)

                            # 2) 解压仓库 + 交给 dshstack 起真 sshd（内部会处理运行时/密码/hostkey）
                            rc, out = k.shell(
                                "mkdir -p $HOME/cann_infinite\n"
                                # 交给 dshstack 的 ensure_repo（含 VERSION 比对，不一致才重解）
                                "bash $HOME/cann_infinite/bin/dshstack.sh ensure_repo 2>/dev/null || "
                                "{ rm -rf $HOME/cann_infinite; mkdir -p $HOME/cann_infinite; tar xzf $HOME/cann_infinite_slim.tgz -C $HOME/cann_infinite 2>/dev/null; }\n"
                                "chmod +x $HOME/cann_infinite/bin/*.sh $HOME/cann_infinite/bin/*.py 2>/dev/null || true\n"
                                "bash $HOME/cann_infinite/bin/dshstack.sh start_sshd 2>&1 | tail -3\n"
                                "for i in 1 2 3 4 5 6 7 8 9 10; do sleep 1; "
                                "(exec 3<>/dev/tcp/127.0.0.1/2222) 2>/dev/null && { echo sshd_up; break; }; done\n",
                                timeout=170)
                            log.info("SSH_ONLY rc=%s 总耗时 %.1fs | %s",
                                     rc, _now() - t0, (out or "").replace("\n", " ")[-160:])
                        finally:
                            k.close()
                    except Exception as e:  # noqa: BLE001
                        log.warning("SSH_ONLY 快路径失败: %s", e)
                    # SSH_ONLY 也要采集工作区（sync 分支在 tick 里，这里只标记允许采集）
                    if self._restored_at == 0:
                        self._restored_at = _now()
                    # 关键：SSH 走隧道，隧道必须活着
                    try:
                        self._ensure_cloudflared(base)
                        k2 = KernelExec(base, self.cookies, fresh=True)
                        try:
                            rc2, out2 = k2.shell(
                                "mkdir -p $HOME/tunnel; "
                                "pgrep -f 'tunnel --config' >/dev/null && echo tunnel_alive || "
                                "{ [ -f $HOME/.dshweb/tunnel.pid ] && kill -9 $(cat $HOME/.dshweb/tunnel.pid) 2>/dev/null; sleep 1; "
                                "  setsid -f $HOME/tunnel/cloudflared tunnel --config $HOME/cfstate/cf-config.yml run "
                                "   > $HOME/.dshweb/cf.log 2>&1; sleep 2; "
                                "  for _t in $(pgrep -f 'tunnel --config'); do [ \"$_t\" = \"$$\" ] && continue; echo $_t > $HOME/.dshweb/tunnel.pid; break; done; "
                                "  sleep 10; echo tunnel_started; }",
                                timeout=120)
                            log.info("SSH_ONLY 隧道: %s", (out2 or "").strip()[-60:])
                        finally:
                            k2.close()
                    except Exception as e:  # noqa: BLE001
                        log.warning("SSH_ONLY 隧道自愈失败: %s", e)
                    return
                try:
                    self._ensure_cloudflared(base)
                except Exception as e:  # noqa: BLE001
                    log.warning("cloudflared 兜底失败: %s", e)
                self._upload_cloudflare(base)
                # 用户态缺失（新 Pod 或服务重启跳过 bootstrap）→ 无论如何恢复一次
                if self._dsh_present(base) and self._restored_at == 0:
                    # 服务重启后 _restored_at 归零，但状态其实已就绪：标记一下，否则永远不采集
                    self._restored_at = _now()
                    log.info("~/.dsh 已存在，标记恢复完成（允许快照采集）")
                k0 = KernelExec(base, self.cookies, fresh=True)
                try:
                    rc0, out0 = k0.shell(
                        "n=$(find $HOME/.dsh/sessions -name '*.zstd' 2>/dev/null | wc -l); "
                        "[ -d $HOME/.dsh/profiles ] && echo \"ok:$n\" || echo missing", timeout=40)
                finally:
                    k0.close()
                probe = (out0 or "").strip().splitlines()[-1] if out0 else "missing"
                if probe.startswith("ok") and self._restored_at == 0:
                    self._restored_at = _now()   # 状态已在，允许采集
                if probe == "missing":
                    log.info("检测到 ~/.dsh 缺失，执行状态恢复")
                    try:
                        self._sync_restore(base)
                        self._restored_at = _now()
                    except Exception as e:  # noqa: BLE001
                        log.warning("状态恢复失败: %s", e)
                k = KernelExec(base, self.cookies, fresh=True)
                try:
                    self._ensure_dsh(base, k)
                except Exception as e:  # noqa: BLE001
                    log.warning("dsh 兜底安装失败: %s", e)
                try:
                    cmd = (
                        'D=$HOME/cann_infinite; '
                        'mkdir -p $D && tar xzf $HOME/cann_infinite_slim.tgz -C $D 2>/dev/null; '
                        'bash $D/bin/dshstack.sh start >/dev/null 2>&1; '
                        'bash $D/bin/dshstack.sh status | tail -3'
                    )
                    rc, out = k.shell(cmd, timeout=180)
                    log.info("stack 自愈 rc=%s %s", rc, (out or "").replace("\n", " ")[-160:])
                finally:
                    k.close()
            except Exception as e:  # noqa: BLE001
                log.warning("stack 自愈失败: %s", e)
            finally:
                self._stack_busy = False

        threading.Thread(target=work, daemon=True).start()

    def _ensure_dsh(self, base: str, k) -> None:
        """dsh 不在就装：优先用本地分片（约 1 分钟），再试 npm（2–5 分钟）。"""
        import base64 as b64mod

        def has_dsh() -> bool:
            rc, out = k.shell("command -v dsh >/dev/null && dsh --version 2>&1 | head -1", timeout=30)
            return "0.2.2" in (out or "")

        if has_dsh():
            k.shell(
                "command -v pnpm >/dev/null || { sudo -n env PATH=/usr/local/node-v24.19.0/bin:/usr/bin:/bin "
                "npm install -g --no-audit --no-fund pnpm 2>&1 | tail -1; "
                "sudo -n ln -sf /usr/local/node-v24.19.0/bin/pnpm /usr/local/bin/pnpm; }",
                timeout=180,
            )
            return

        if self.use_parts:
            parts = sorted(self.sync_dir.glob("opt-dsh.part-*"))
            if parts:
                log.info("用本地分片还原 dsh（%s 片 / %.0fMB）", len(parts),
                         sum(p.stat().st_size for p in parts) / 1048576)
                for p in parts:
                    data = b64mod.b64encode(p.read_bytes()).decode()
                    self._container_request("PUT", base, f"labstate/{p.name}",
                                            json={"type": "file", "format": "base64", "content": data})
                k.shell(
                    "cat /opt/atomgit/labstate/opt-dsh.part-* > /tmp/dsh.tgz && "
                    "sudo -n tar -C / -xzpf /tmp/dsh.tgz && rm -f /tmp/dsh.tgz; "
                    "for b in node npm npx; do sudo -n ln -sf /usr/local/node-v24.19.0/bin/$b /usr/local/bin/$b; done; "
                    "sudo -n chmod 755 /usr/local/bin/dsh 2>/dev/null; dsh --version 2>&1 | head -1",
                    timeout=300,
                )
                if has_dsh():
                    return

        log.info("分片不可用，npm 安装中（最长 7 分钟）")
        install = r"""
set -u
sudo -n env PATH=/usr/local/node-v24.19.0/bin:/usr/bin:/bin timeout 420   npm install -g --no-audit --no-fund @deepseek-ai/dsh@0.2.2-rc.1 @deepseek-ai/dsh-web 2>&1 | tail -2
B=/usr/local/node-v24.19.0/lib/node_modules/@deepseek-ai/dsh/lib/bin.js
if [ -f "$B" ]; then
  { echo '#!/bin/sh'; echo "exec /usr/local/node-v24.19.0/bin/node $B \$@"; } | sudo -n tee /usr/local/bin/dsh >/dev/null
  sudo -n chmod 755 /usr/local/bin/dsh
fi
dsh --version 2>&1 | head -1
""".strip()
        k.shell(install, timeout=480)

    def _upload_cloudflare(self, base: str) -> None:
        """把本地 ~/.cloudflared 凭据与 ingress 配置推进容器（小文件）。"""
        import base64 as b64mod
        from pathlib import Path as _P

        # 目录不存在时 contents API 的 PUT 会 500，先建目录
        try:
            self._container_request("PUT", base, "cfstate",
                                    json={"type": "directory"})
        except Exception:  # noqa: BLE001
            pass
        cf = _P.home() / ".cloudflared"
        files = [cf / "cert.pem", cf / "d20a87aa-4dc6-4b00-bb90-66ad0369425a.json",
                 self.root.parent / "cann_infinite_repo" / "bin" / "cf-config.yml"]
        for f in files:
            if not f.exists():
                continue
            name = "cf-config.yml" if f.name == "cf-config.yml" else f.name
            if not self._need_upload("cf-" + f.name, f, base=base, remote=f"cfstate/{name}"):
                continue
            data = b64mod.b64encode(f.read_bytes()).decode()
            r = self._container_request("PUT", base, f"cfstate/{name}",
                                        json={"type": "file", "format": "base64", "content": data})
            log.info("上传 Cloudflare 凭据 %s -> %s", name, r.status_code)

    def _ensure_cloudflared(self, base: str) -> None:
        """容器里没有可用的 cloudflared 时，用本地分片上传并拼装（不依赖 ghfast）。"""
        import base64 as b64mod

        parts = sorted(self.sync_dir.glob("cf.part-*"))
        if not parts:
            return
        # 容器里的二进制是否够大（37MB 左右）
        try:
            rc, out = self._container_shell_probe(base)
        except Exception:  # noqa: BLE001
            return
        try:
            size = int((out or "0").strip().splitlines()[-1] or 0)
        except Exception:  # noqa: BLE001
            size = 0
        if size >= 20_000_000:
            return
        log.info("cloudflared 缺失/不完整（%s 字节），上传 %s 个分片", size, len(parts))
        self._push_files_parallel(base, [(p, f"labstate/{p.name}") for p in parts], workers=2)
        k = KernelExec(base, self.cookies, fresh=True)
        try:
            k.shell(
                "mkdir -p $HOME/tunnel && cat $HOME/labstate/cf.part-* > $HOME/tunnel/cloudflared.new && "
                "chmod +x $HOME/tunnel/cloudflared.new && mv -f $HOME/tunnel/cloudflared.new $HOME/tunnel/cloudflared && "
                "rm -f $HOME/labstate/cf.part-*; "
                "$HOME/tunnel/cloudflared --version 2>&1 | head -1",
                timeout=120,
            )
        finally:
            k.close()

    def _container_shell_probe(self, base: str) -> tuple[int, str]:
        k = KernelExec(base, self.cookies, fresh=True)
        try:
            return k.shell("stat -c%s $HOME/tunnel/cloudflared 2>/dev/null || echo 0", timeout=40)
        finally:
            k.close()

    def _dsh_present(self, base: str) -> bool:
        try:
            r = self._container_request("GET", base, ".dsh/profiles/web/cordis.yml",
                                        params={"content": 0})
            return r.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    def _repo_present(self, base: str) -> bool:
        try:
            r = self._container_request("GET", base, "cann_infinite/bin/dshstack.sh",
                                        params={"content": 0})
            return r.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    def _local_hash(self, p) -> str:
        import hashlib
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def _tree_hash(self, root) -> str:
        """对仓库文件内容做哈希（与 mtime 无关），用于判断是否需要重传。"""
        import hashlib
        h = hashlib.sha256()
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(root).as_posix()
            if rel.startswith(".git/") or rel.startswith("assets/dsh-parts/") or rel.startswith("assets/cf/"):
                continue
            h.update(rel.encode())
            h.update(b"\0")
            try:
                h.update(f.read_bytes())
            except Exception:  # noqa: BLE001
                pass
        return h.hexdigest()

    def _remote_present(self, base: str, remote: str, size: int) -> bool:
        try:
            r = self._container_request("GET", base, remote, params={"content": 0})
            return r.status_code == 200 and int(r.json().get("size") or 0) == size
        except Exception:  # noqa: BLE001
            return False

    def _need_upload(self, key: str, p, tree_hash: str | None = None, base: str | None = None,
                     remote: str | None = None) -> bool:
        """同一个文件内容没变就不重复上传（省带宽）。"""
        marker = self.sync_dir / f".{key}.sha256"
        try:
            cur = tree_hash or self._local_hash(p)
        except Exception:  # noqa: BLE001
            return True
        if marker.exists() and marker.read_text().strip() == cur:
            # 本地没变，但容器里必须确实存在同样大小的文件，否则仍要传（新 Pod 什么都没有）
            try:
                size = p.stat().st_size
            except Exception:  # noqa: BLE001
                return True
            if base and remote and self._remote_present(base, remote, size):
                return False
            return True
        marker.write_text(cur)
        return True

    def _upload_repo(self, base: str) -> None:
        """把本地仓库打成瘦身包（不含 177MB 分片）传到容器，避免开机依赖 GitHub。"""
        import base64 as b64mod
        import subprocess
        import tempfile

        repo = (self.root.parent / "cann_infinite_repo")
        if not (repo / "bin" / "dshstack.sh").exists():
            log.warning("本地没有 cann_infinite_repo，跳过上传")
            return
        tar = self.sync_dir / "cann_infinite_slim.tgz"
        subprocess.run(["tar", "-C", str(repo), "-czf", str(tar),
                        "--exclude=assets/dsh-parts", "--exclude=assets/cf", "--exclude=docs", "--exclude=.git", "."],
                       check=False, capture_output=True)
        if not tar.exists():
            return
        if not self._need_upload("slim", tar, tree_hash=self._tree_hash(repo),
                                 base=base, remote="cann_infinite_slim.tgz"):
            log.debug("瘦身包无变化，跳过上传")
            return
        data = b64mod.b64encode(tar.read_bytes()).decode()
        r = self._container_request("PUT", base, "cann_infinite_slim.tgz",
                                    json={"type": "file", "format": "base64", "content": data})
        log.info("上传瘦身仓库 %.1fMB -> %s", tar.stat().st_size / 1048576, r.status_code)

    def _persist_session(self, js: dict) -> None:
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8")) if self.session_path.exists() else {}
            data["access_token"] = js["access_token"]
            data["refresh_token"] = js.get("refresh_token", data.get("refresh_token"))
            ck = {c.name: c.value for c in self.client.s.cookies}
            ck["GITCODE_ACCESS_TOKEN"] = js["access_token"]
            if js.get("refresh_token"):
                ck["GITCODE_REFRESH_TOKEN"] = js["refresh_token"]
            data["cookies"] = ck
            data["updated_at"] = _now()
            tmp = self.session_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.session_path)
        except Exception as e:  # noqa: BLE001
            log.warning("session 落盘失败: %s", e)

    def _boot_worker(self, raw: dict, gen: str) -> None:
        try:
            self._bootstrap(raw, gen)
        except Exception as e:  # noqa: BLE001
            log.exception("bootstrap 线程异常: %s", e)
        finally:
            self._boot_gen = None

    # ---------------- 主循环 ----------------
    @staticmethod
    def _token_ttl(token: str | None) -> float:
        """返回 access_token 剩余秒数；解析失败返回 -1。"""
        import base64 as _b64

        try:
            payload = (token or "").split(".")[1]
            payload += "=" * (-len(payload) % 4)
            exp = json.loads(_b64.urlsafe_b64decode(payload)).get("exp", 0)
            return exp - _now()
        except Exception:  # noqa: BLE001
            return -1

    def _maybe_refresh(self) -> None:
        """必须在 token 过期前刷新：刷新接口要求带有效的 Authorization。"""
        ttl = self._token_ttl(self.client.access_token)
        if ttl < 0 or ttl > 7200:
            return
        try:
            js = self.client.refresh()
            self._persist_session(js)
            log.info("token 临近过期（剩 %.1fh），已提前刷新", ttl / 3600)
        except Exception as e:  # noqa: BLE001
            log.error("提前刷新失败，需要重新 login：%s", e)

    def tick(self) -> dict:
        self._maybe_refresh()
        try:
            raw = self.client.detail()
        except AuthExpired as e:
            try:
                js = self.client.refresh()
                self._persist_session(js)
                raw = self.client.detail()
            except Exception as e2:  # noqa: BLE001
                log.warning("刷新失败: %s", e2)
                if _now() - self._last_auth_warn > 300:
                    self._last_auth_warn = _now()
                    log.error("登录态失效，需要重新 login: %s", e)
                    self._event(action="auth_expired", error=str(e)[:200])
                return {"status": "auth_expired"}

        st = self._status_of(raw)
        gen = self._gen(raw)
        self._current_gen = gen if st == 1 else None
        label = STATUS_LABEL.get(st, str(st))
        prev = self.state.get("last_status")

        if prev != st:
            log.info("状态 %s -> %s (gen=%s)", prev, label, gen)
            self._event(action="status", from_=prev, to=label, gen=gen)
            if st == 1:
                self.state["epoch"] = int(self.state.get("epoch", 0)) + 1
                self.state["opens"] = (self.state.get("opens", []) + [_now()])[-50:]
            self.state["last_status"] = st
            self._save_state()

        # 没起来的：去拉起
        if st in (-1, 2, 3) and self.auto_start:
            if _now() < float(self.state.get("blocked_until", 0)):
                return {"status": label, "action": "cooling"}
            self._do_start(raw)
            return {"status": label, "action": "start"}

        # 外网可达性检查（每 2 分钟）：SSH 443 端口可达
        if st == 1 and not self.ssh_only and _now() - getattr(self, "_last_url_check", 0) > 120:
            self._last_url_check = _now()
            try:
                import socket as _socket
                # SSH-only: 直接探测 ssh banner，不再依赖 dsh.zhongmengdong.tech
                try:
                    _s = _socket.create_connection(("ssh.zhongmengdong.tech", 443), timeout=15)
                    _s.close()
                    _banner_ok = True
                except Exception:
                    _banner_ok = False
                if not _banner_ok:
                    # 区分：隧道挂了 vs 服务没起
                    detail = ""
                    try:
                        base2, _t2 = self._discover_lab(raw)
                        if base2:
                            k2 = KernelExec(base2, self.cookies, fresh=True)
                            try:
                                _rc, ports = k2.shell(
                                    "for p in 2222 3081 3090 7681 7788; do "
                                    "(exec 3<>/dev/tcp/127.0.0.1/$p) 2>/dev/null && echo -n \"$p:up \"; done",
                                    timeout=30)
                                detail = f" 容器端口: {ports or '全部不通'}"
                            finally:
                                k2.close()
                    except Exception:  # noqa: BLE001
                        detail = " 容器不可达"
                    log.warning("固定入口 %s 不可用，重启 stack%s", r.status_code, detail)
                    self._stack_busy = False
                    self._last_stack_check = 0
            except Exception as e:  # noqa: BLE001
                log.warning("固定入口探测失败: %s", e)
                self._stack_busy = False
                self._last_stack_check = 0

        # 新实例（gen 变了）或刚从 closed 恢复：立刻自愈，不等心跳周期
        if st == 1 and self.state.get("last_status") == 0:
            self._last_stack_check = 0
            self._restored_at = 0
            log.info("实例刚从 closed 恢复，立即自愈")

        # 已就绪：确保 dsh 全家桶在跑（自愈，幂等）
        # 健康时 5 分钟一次心跳即可；入口不通时上面已把 _last_stack_check 归零
        # 自愈：SSH_ONLY 用 120s 心跳，完整模式用 300s
        self._stack_interval = 120 if self.ssh_only else 300
        if st == 1 and _now() - self._last_stack_check > self._stack_interval:
            self._last_stack_check = _now()
            log.info("自愈：%s", "SSH_ONLY 快路径" if self.ssh_only else "启动 dsh 全家桶")
            try:
                self._ensure_stack(raw)     # 内部有 ssh_only 分支
            except Exception as e:  # noqa: BLE001
                log.warning("ensure_stack 失败: %s", e)

        # 已就绪：确保恢复脚本跑过（后台线程，不阻塞轮询）
        if st == 1:
            self._current_gen = gen
            if self.state.get("booted_gen") != gen:
                if _now() < float(self.state.get("boot_blocked_until", 0)):
                    return {"status": label, "action": "boot_cooling"}
                alive = self._boot_thread is not None and self._boot_thread.is_alive()
                if not (alive and self._boot_gen == gen):
                    self._boot_gen = gen
                    self._boot_thread = threading.Thread(
                        target=self._boot_worker, args=(raw, gen), daemon=True
                    )
                    self._boot_thread.start()
                return {"status": label, "action": "bootstrap", "gen": gen}
            return {"status": label, "action": "idle"}

        return {"status": label, "action": "wait"}

    def run(self, once: bool = False, max_loops: int | None = None) -> None:
        loops = 0
        while True:
            loops += 1
            try:
                res = self.tick()
                log.debug("tick -> %s", res)
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("tick 异常: %s", e)
            # 服务端可能轮换 cookie，落盘保留
            try:
                dump_cookies(self.client.snapshot_cookies(), self.cookie_path)
            except Exception:  # noqa: BLE001
                pass
            ready_for_sync = (
                self.state.get("last_status") == 1
                and self._restored_at > 0              # 恢复都没跑过就绝不回采（否则空状态会覆盖好快照）
                and _now() - self._restored_at > 60   # 恢复后 3 分钟内不回采（有空包保护兜底）
            )
            if (self.sync_enabled and ready_for_sync
                    and _now() - self._last_sync > self.sync_interval):
                try:
                    raw2 = self.client.detail()
                    base2, _tok = self._discover_lab(raw2)
                    if base2:
                        self._sync_pull(base2)
                except Exception as e:  # noqa: BLE001
                    log.warning("同步失败: %s", e)
            if once or (max_loops and loops >= max_loops):
                # --once 场景要等后台 bootstrap 完成，否则线程随进程一起没了
                t = self._boot_thread
                if t is not None and t.is_alive():
                    t.join(timeout=self.boot_timeout + 120)
                return
            time.sleep(self.poll)


def load_config(path: str | Path) -> tuple[dict, Path]:
    p = Path(path).resolve()
    cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return cfg, p.parent


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="labctl-supervise")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loops", type=int, default=None)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg, root = load_config(args.config)
    sup = Supervisor(cfg, root)
    sup.run(once=args.once, max_loops=args.loops)
    return 0


if __name__ == "__main__":
    sys.exit(main())
