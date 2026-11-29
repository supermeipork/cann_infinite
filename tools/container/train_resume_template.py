#!/usr/bin/env python3
"""断点续训模板：2 小时一刀切，靠这个把损失压到分钟级。

要点：
  * 每 N step 原子落盘（先写 .tmp 再 rename，防止被杀时写坏）；
  * 只保留最近 K 个完整 checkpoint，省磁盘也省同步时间；
  * 启动时自动找最新 checkpoint 续上；
  * 目录 /workspace/ckpt 由 agent.py 定时 rclone 到对象存储，
    新实例 bootstrap 时再拉回来。
"""
from __future__ import annotations

import glob
import os
import re
import time

import torch

CKPT_DIR = os.environ.get("CKPT_DIR", "/workspace/ckpt")
KEEP = int(os.environ.get("KEEP_CKPTS", "3"))
SAVE_EVERY = int(os.environ.get("SAVE_EVERY", "200"))


def _atomic_save(obj, path: str) -> None:
    tmp = path + ".tmp"
    torch.save(obj, tmp)
    os.replace(tmp, path)


def save(state: dict, step: int) -> str:
    os.makedirs(CKPT_DIR, exist_ok=True)
    path = os.path.join(CKPT_DIR, f"step_{step:08d}.pt")
    _atomic_save(state, path)
    _atomic_save({"step": step, "path": path}, os.path.join(CKPT_DIR, "latest.pt"))
    _rotate()
    return path


def _rotate() -> None:
    files = sorted(glob.glob(os.path.join(CKPT_DIR, "step_*.pt")))
    for f in files[:-KEEP]:
        try:
            os.remove(f)
        except OSError:
            pass


def latest_step() -> int:
    best = -1
    for f in glob.glob(os.path.join(CKPT_DIR, "step_*.pt")):
        m = re.search(r"step_(\d+)\.pt$", f)
        if m:
            best = max(best, int(m.group(1)))
    return best


def resume(model, opt=None, sched=None):
    """返回起始 step；没有 checkpoint 就从 0 开始。"""
    step = latest_step()
    if step < 0:
        print("[resume] 无 checkpoint，从头开始")
        return 0
    path = os.path.join(CKPT_DIR, f"step_{step:08d}.pt")
    ckpt = torch.load(path, map_location="cpu")
    model.load_state_dict(ckpt["model"])
    if opt is not None and "opt" in ckpt:
        opt.load_state_dict(ckpt["opt"])
    if sched is not None and "sched" in ckpt:
        sched.load_state_dict(ckpt["sched"])
    print(f"[resume] 从 {path} 续训，step={step}")
    return step + 1


def train_loop(model, opt, sched, start_step: int, total_steps: int, batch_fn, loss_fn):
    step = start_step
    t0 = time.time()
    while step < total_steps:
        batch = batch_fn(step)
        loss = loss_fn(model, batch)
        opt.zero_grad()
        loss.backward()
        opt.step()
        if sched is not None:
            sched.step()
        if step % 20 == 0:
            print(f"step {step}/{total_steps} loss={loss.item():.4f} "
                  f"{(step - start_step) / max(time.time() - t0, 1e-6):.2f} it/s", flush=True)
        if step and step % SAVE_EVERY == 0:
            save({"model": model.state_dict(), "opt": opt.state_dict(),
                  "sched": sched.state_dict() if sched else None}, step)
        step += 1
    save({"model": model.state_dict(), "opt": opt.state_dict(),
          "sched": sched.state_dict() if sched else None}, step)
    print("[done] 训练完成")
