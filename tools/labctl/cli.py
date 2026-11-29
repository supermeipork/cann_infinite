"""labctl 命令行入口。

    python -m labctl.cli status
    python -m labctl.cli capture --url https://gitcode.com/user/meipork/notebook/lab
    python -m labctl.cli supervise            # 常驻，自动拉起
    python -m labctl.cli supervise --once     # 给 cron / GitHub Actions 用
    python -m labctl.cli start | stop
    python -m labctl.cli stats
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from . import capture as capture_mod
from .client import STATUS_LABEL, AiHubClient, load_cookies, load_session
from .supervisor import Supervisor, load_config

log = logging.getLogger("labctl.cli")


def _client(cfg: dict, root: Path) -> AiHubClient:
    api = cfg.get("api", {})
    session_path = root / "state" / "session.json"
    cookies_path = root / cfg.get("auth", {}).get("cookies", "state/cookies.json")
    token = None
    if session_path.exists():
        cookies, token = load_session(session_path)
    elif cookies_path.exists():
        cookies = load_cookies(cookies_path)
    else:
        raise SystemExit(f"缺少登录态：先跑 `python3 -m labctl.cli login`")
    return AiHubClient(
        base=api.get("base", "https://ai.gitcode.com"),
        origin=api.get("origin", "https://gitcode.com"),
        cookies=cookies,
        timeout=int(api.get("timeout", 30)),
        user_agent=api.get("user_agent"),
        access_token=token,
    )


def cmd_status(args, cfg, root) -> int:
    c = _client(cfg, root)
    raw = c.detail()
    st = raw.get("status", -1)
    try:
        st = int(st)
    except (TypeError, ValueError):
        pass
    raw["_status_label"] = STATUS_LABEL.get(st, str(st))
    print(json.dumps(raw, ensure_ascii=False, indent=2))
    return 0


def cmd_start(args, cfg, root) -> int:
    c = _client(cfg, root)
    rf = root / cfg.get("notebook", {}).get("start_request", "state/start_request.json")
    if rf.exists():
        print(json.dumps(c.replay(json.loads(rf.read_text(encoding="utf-8"))), ensure_ascii=False))
        return 0
    pf = root / cfg.get("notebook", {}).get("payload", "state/start_payload.json")
    if not pf.exists():
        raise SystemExit("没有 start_request.json / start_payload.json，先 capture")
    print(json.dumps(c.start(json.loads(pf.read_text(encoding="utf-8"))), ensure_ascii=False))
    return 0


def cmd_stop(args, cfg, root) -> int:
    c = _client(cfg, root)
    raw = c.detail()
    print(json.dumps(c.pause(raw.get("notebook_id")), ensure_ascii=False))
    return 0


def cmd_stats(args, cfg, root) -> int:
    state_dir = root / cfg.get("state", {}).get("dir", "state")
    ev = state_dir / "events.jsonl"
    if not ev.exists():
        print("暂无事件")
        return 0
    rows = [json.loads(line) for line in ev.read_text(encoding="utf-8").splitlines() if line.strip()]
    opens = [r["ts"] for r in rows if r.get("action") == "status" and r.get("to") == "open"]
    closes = [r["ts"] for r in rows if r.get("action") == "status" and r.get("to") == "closed"]
    gaps = []
    for i in range(1, len(opens)):
        gaps.append(opens[i] - opens[i - 1])
    total = (opens[-1] - opens[0]) if len(opens) > 1 else 0
    uptime = sum(min(g, 7200) for g in gaps) if gaps else 0
    print(f"实例启动次数: {len(opens)}")
    print(f"观察窗口:   {total/3600:.2f} h")
    if gaps:
        print(f"平均会话时长: {sum(gaps)/len(gaps)/60:.1f} min")
        print(f"最长会话:    {max(gaps)/60:.1f} min")
        print(f"可用率(按2h上限): {uptime/total*100:.1f}%" if total else "")
    print(f"最近事件: {len(rows)} 条")
    for r in rows[-8:]:
        print("  ", r.get("t"), r.get("action"), r.get("from_", ""), r.get("to", ""), r.get("gen", ""))
    return 0


def cmd_supervise(args, cfg, root) -> int:
    sup = Supervisor(cfg, root)
    sup.run(once=args.once, max_loops=args.loops)
    return 0


def _resolve_tunnel(args, root) -> dict:
    import subprocess

    if args.repo:
        d = root / "state" / "tunnel-repo"
        d.parent.mkdir(parents=True, exist_ok=True)
        if not (d / ".git").exists():
            subprocess.run(["git", "clone", "--depth", "1", args.repo, str(d)],
                           check=True, capture_output=True)
        else:
            subprocess.run(["git", "-C", str(d), "pull", "--rebase", "--quiet"],
                           check=False, capture_output=True)
        f = d / ".tunnel"
    else:
        f = root / args.file
    if not f.exists():
        raise SystemExit(f"没找到 {f}；容器里先跑 remote_access.sh")
    return json.loads(f.read_text(encoding="utf-8"))


def _write_ssh_block(path, host, hostname, port, user) -> None:
    begin, end = "# >>> gitcode-lab >>>", "# <<< gitcode-lab <<<"
    block = (
        f"{begin}\n"
        f"Host {host}\n"
        f"  HostName {hostname}\n"
        f"  Port {port}\n"
        f"  User {user}\n"
        f"  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile /dev/null\n"
        f"  ServerAliveInterval 30\n"
        f"  ServerAliveCountMax 6\n"
        f"{end}"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if begin in old and end in old:
        pre = old.split(begin)[0]
        post = old.split(end, 1)[1]
        new = pre + block + post
    else:
        new = (old.rstrip() + "\n\n" if old.strip() else "") + block + "\n"
    path.write_text(new, encoding="utf-8")


def cmd_exec(args, cfg, root) -> int:
    """在远端 Notebook 里跑一条 shell 命令。"""
    from .kernel import KernelExec

    c = _client(cfg, root)
    raw = c.detail()
    cookies, _ = load_session(root / "state" / "session.json")
    k = KernelExec(raw["access_url"], cookies)
    parts = [x for x in args.argv_cmd if x != "--"]
    cmd = " ".join(parts).strip()
    if not cmd:
        raise SystemExit("用法: labctl exec -- <命令>")
    rc, out = k.shell(cmd, timeout=args.timeout)
    print(out)
    print(f"[rc={rc}]")
    return rc


def cmd_login(args, cfg, root) -> int:
    from . import login as login_mod

    url = args.url or cfg.get("notebook", {}).get("lab_url")
    return login_mod.main(root, url, args.headless, args.minutes)


def cmd_ssh(args, cfg, root) -> int:
    """把隧道地址写成 ~/.ssh/config 里的 Host，然后 ssh 过去。"""
    import os
    import subprocess
    import time

    if args.watch:
        while True:
            try:
                js = _resolve_tunnel(args, root)
                if js.get("kind") == "ssh":
                    parts = js["addr"].split()
                    port = parts[parts.index("-p") + 1] if "-p" in parts else "22"
                    user, host = parts[-1].split("@", 1)
                    _write_ssh_block(Path(os.path.expanduser(args.config_out)),
                                     args.host, host, port, user)
                    print(f"[{time.strftime('%H:%M:%S')}] {args.host} -> {host}:{port}")
            except Exception as e:  # noqa: BLE001
                print("refresh 失败:", e)
            time.sleep(args.watch)

    js = _resolve_tunnel(args, root)
    if js.get("kind") != "ssh":
        print("当前隧道不是 ssh 类型：", js.get("addr"))
        return 1
    parts = js["addr"].split()
    port = parts[parts.index("-p") + 1] if "-p" in parts else "22"
    user, host = parts[-1].split("@", 1)
    cfg_path = Path(os.path.expanduser(args.config_out))
    _write_ssh_block(cfg_path, args.host, host, port, user)
    print(f"[ok] {cfg_path}: Host {args.host} -> {host}:{port}")
    print(f"     下一步: ssh {args.host} 'npu-smi info'   或 VS Code Remote-SSH 选 {args.host}")
    if args.remote_cmd:
        return subprocess.call(["ssh", args.host, *args.remote_cmd])
    return 0


def cmd_images(args, cfg, root) -> int:
    """列出平台当前可选的 Notebook 镜像（找 cann9.1.0 的 tag 用）。"""
    c = _client(cfg, root)
    data = c.image_list()
    print(json.dumps(data, ensure_ascii=False, indent=2)[:8000])
    return 0


def cmd_tunnel(args, cfg, root) -> int:
    """把容器 push 上来的 .tunnel 读出来，直接生成 SSH / VS Code 配置。"""
    import subprocess

    if args.repo:
        d = root / "state" / "tunnel-repo"
        d.parent.mkdir(parents=True, exist_ok=True)
        if not (d / ".git").exists():
            subprocess.run(["git", "clone", "--depth", "1", args.repo, str(d)], check=True)
        else:
            subprocess.run(["git", "-C", str(d), "pull", "--rebase", "--quiet"], check=False)
        f = d / ".tunnel"
    else:
        f = root / args.file
    if not f.exists():
        print(f"没找到 {f}；先在容器里跑 remote_access.sh，等 agent push 上来")
        return 1
    js = json.loads(f.read_text(encoding="utf-8"))
    addr = js.get("addr", "")
    print(f"mode={js.get('kind')}  host={js.get('host')}  ts={js.get('ts')}")
    print(f"连接串: {addr}")
    if js.get("kind") == "ssh":
        parts = addr.split()
        port = parts[parts.index("-p") + 1] if "-p" in parts else "22"
        target = parts[-1]
        user, host = target.split("@", 1)
        print("\n~/.ssh/config:")
        print(f"""Host gitcode-lab
  HostName {host}
  Port {port}
  User {user}
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
  ServerAliveInterval 30
  ServerAliveCountMax 6""")
        print("\nVS Code: Remote-SSH -> gitcode-lab（或直接 ssh -p %s %s）" % (port, target))
    else:
        print("\n浏览器直接打开上面的地址即可（code-server）")
    return 0


def cmd_probe(args, cfg, root) -> int:
    """只观察不干预：摸清真实关机规律（硬 TTL 还是空闲回收）。"""
    import time

    c = _client(cfg, root)
    out = root / cfg.get("state", {}).get("dir", "state") / "probe.jsonl"
    t_end = time.time() + args.duration
    prev = None
    t_open = None
    print(f"采样间隔 {args.interval}s，写入 {out}")
    while time.time() < t_end:
        try:
            raw = c.detail()
            st = int(raw.get("status", -1))
        except Exception as e:  # noqa: BLE001
            print("采样失败:", e)
            time.sleep(args.interval)
            continue
        row = {"ts": time.time(), "iso": time.strftime("%F %T"), "status": st,
               "notebook_id": raw.get("notebook_id"), "start_time": raw.get("start_time")}
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        if st != prev:
            extra = ""
            if st == 1:
                t_open = time.time()
            elif prev == 1 and t_open:
                extra = f"  会话时长 {(time.time()-t_open)/60:.1f} min"
            print(f"{row['iso']}  status {prev} -> {st}{extra}")
            prev = st
        time.sleep(args.interval)
    return 0


def cmd_capture(args, cfg, root) -> int:
    return capture_mod.main(cfg, root, args.url, args.headless, args.timeout)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="labctl")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("start")
    sub.add_parser("stop")
    sub.add_parser("stats")

    s = sub.add_parser("supervise")
    s.add_argument("--once", action="store_true")
    s.add_argument("--loops", type=int, default=None)

    p = sub.add_parser("probe")
    p.add_argument("--interval", type=int, default=30)
    p.add_argument("--duration", type=int, default=3 * 3600)

    sub.add_parser("images")

    ex = sub.add_parser("exec")
    ex.add_argument("--timeout", type=int, default=180)
    ex.add_argument("argv_cmd", nargs=argparse.REMAINDER, metavar="cmd")

    lg = sub.add_parser("login")
    lg.add_argument("--url", default=None)
    lg.add_argument("--headless", action="store_true")
    lg.add_argument("--minutes", type=int, default=40)

    ss = sub.add_parser("ssh")
    ss.add_argument("--repo", default=None, help="存放 .tunnel 的 Git 仓库地址")
    ss.add_argument("--file", default="state/tunnel-repo/.tunnel")
    ss.add_argument("--host", default="gitcode-lab", help="写进 ssh config 的别名")
    ss.add_argument("--config-out", default="~/.ssh/config")
    ss.add_argument("--watch", type=int, default=0, help="每 N 秒刷新一次端口")
    ss.add_argument("remote_cmd", nargs="*", metavar="cmd", help="连上后执行的命令")

    t = sub.add_parser("tunnel")
    t.add_argument("--repo", default=None, help="存放 .tunnel 的 Git 仓库地址")
    t.add_argument("--file", default="state/tunnel-repo/.tunnel")

    c = sub.add_parser("capture")
    c.add_argument("--url", default=None)
    c.add_argument("--headless", action="store_true")
    c.add_argument("--timeout", type=int, default=900)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg, root = load_config(args.config)
    handler = {
        "status": cmd_status,
        "start": cmd_start,
        "stop": cmd_stop,
        "stats": cmd_stats,
        "supervise": cmd_supervise,
        "capture": cmd_capture,
        "probe": cmd_probe,
        "tunnel": cmd_tunnel,
        "images": cmd_images,
        "ssh": cmd_ssh,
        "login": cmd_login,
        "exec": cmd_exec,
    }[args.cmd]
    return handler(args, cfg, root)


if __name__ == "__main__":
    sys.exit(main())
