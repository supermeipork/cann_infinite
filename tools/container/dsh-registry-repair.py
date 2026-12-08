#!/usr/bin/env python3
"""重建 dsh 的 workspace.json 注册表。

问题：会话文件（sessions/<proj>/session-*/session.v4.jsonl.zstd）在，但
storages/workspace.json 里的 sessionIds 可能为空或不全（例如快照恢复不完整、
或空状态被覆盖过），导致 Web UI 里看不到历史会话。

做法：扫描磁盘上的会话目录与 projcache，重写 workspace.json，把全部会话登记到
唯一的工作区（默认 /opt/atomgit）。幂等，可每次启动前跑一遍。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

HOME = Path(os.environ.get("HOME", "/opt/atomgit"))
DSH = HOME / ".dsh"
SESSIONS = DSH / "sessions"
STORAGES = DSH / "storages"
WS_FILE = STORAGES / "workspace.json"
CACHE = STORAGES / "session_projcache" / "sessions"


def scan_sessions() -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    if not SESSIONS.is_dir():
        return out
    for proj in SESSIONS.iterdir():
        if not proj.is_dir():
            continue
        for s in proj.iterdir():
            if s.is_dir() and s.name.startswith("session-"):
                f = s / "session.v4.jsonl.zstd"
                mtime = f.stat().st_mtime if f.exists() else s.stat().st_mtime
                out.append((s.name, mtime))
    out.sort(key=lambda x: -x[1])
    return out


KNOWN_SPECS = {
    "@keenable/dsh-keenable": "github:keenableai/dsh-keenable",
}


def repair_profile() -> None:
    """node_modules 里有插件但 package.json 没登记 → 补登记（否则插件不会被加载）。"""
    prof = DSH / "profiles" / "web"
    pkg_file = prof / "package.json"
    nm = prof / "node_modules"
    if not pkg_file.exists() or not nm.is_dir():
        return
    extra: list[str] = []
    for scope in nm.iterdir():
        if not scope.is_dir() or not scope.name.startswith("@"):
            continue
        for pkg in scope.iterdir():
            name = f"{scope.name}/{pkg.name}"
            # 只处理"第三方"插件，官方 bundle 由 dsh-base/web-app 自带
            if scope.name == "@deepseek-ai":
                continue
            if (pkg / "package.json").exists():
                extra.append(name)
    if not extra:
        return
    try:
        doc = json.loads(pkg_file.read_text())
    except Exception:  # noqa: BLE001
        return
    deps = doc.setdefault("dependencies", {})
    bundles = doc.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
    changed = False
    for name in extra:
        if name not in deps:
            deps[name] = KNOWN_SPECS.get(name, "*")
            changed = True
        if name not in bundles:
            bundles.append(name)
            changed = True
    if changed:
        pkg_file.write_text(json.dumps(doc, ensure_ascii=False, indent=2))
        print(f"[profile] 补登记插件: {', '.join(extra)}")


def main() -> None:
    repair_profile()
    sessions = scan_sessions()
    if not sessions:
        print("[registry] 没有会话文件，跳过")
        return

    ws_id = None
    global_ids: list[str] = []
    if WS_FILE.exists():
        try:
            old = json.loads(WS_FILE.read_text())
            global_ids = list(old.get("global", {}).get("workspaceIds") or [])
            for wid in global_ids:
                if wid in old.get("tables", {}).get("workspaces", {}):
                    ws_id = wid
                    break
        except Exception:  # noqa: BLE001
            pass
    if not ws_id:
        ws_id = global_ids[0] if global_ids else "538e9713-be67-419f-b3c1-12ca6d072973"

    # 保留原有的 createdAt/updatedAt（缺了会让 dsh 的 session controller 报 schema 错误）
    created = updated = None
    if WS_FILE.exists():
        try:
            old_doc = json.loads(WS_FILE.read_text())
            ws = old_doc.get("tables", {}).get("workspaces", {}).get(ws_id) or {}
            created = ws.get("createdAt")
            updated = ws.get("updatedAt")
        except Exception:  # noqa: BLE001
            pass
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    created = created or now_iso
    updated = updated or now_iso

    ids = [sid for sid, _ in sessions]
    doc = {
        "unit": {"name": "workspace", "version": 2},
        "global": {
            "initialized": True,
            "workspaceIds": [ws_id],
            "archivedSessionIds": [],
            "pinnedSessionIds": [],
        },
        "tables": {
            "workspaces": {
                ws_id: {
                    "path": str(HOME),
                    "title": HOME.name or "workspace",
                    "sessionIds": ids,
                    "createdAt": created,
                    "updatedAt": updated,
                }
            }
        },
    }
    STORAGES.mkdir(parents=True, exist_ok=True)
    tmp = WS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2))
    tmp.replace(WS_FILE)
    print(f"[registry] 已登记 {len(ids)} 个会话（workspace {ws_id}）")


if __name__ == "__main__":
    main()
