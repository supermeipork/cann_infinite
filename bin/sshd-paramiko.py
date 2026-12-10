#!/usr/bin/env python3
"""极简 SSH 服务器（paramiko 实现），给这个容器一个"原生 ssh"入口。

为什么不用 openssh-server：容器镜像的 apt 源里没有该包
（`E: Package 'openssh-server' has no installation candidate`），
Alpine 的 dropbear 走 musl 动态链接，还要拖 zlib/utmps 一整串依赖。
paramiko 是纯 Python，装进现有 venv 即可，无系统依赖。

能力：
  - 密码认证（用户名/密码来自 ~/.dshweb/ssh-user、ssh-pass）
  - exec 通道：ssh atom@host 'cmd'        → 直接跑命令并返回输出与退出码
  - shell 通道：交互式 PTY（vim/top 可用）
  - 端口转发不做（够用且更安全）

公网暴露：Cloudflare 命名隧道 ingress 用 tcp://127.0.0.1:2222，
客户端需一次 `cloudflared access tcp`（见 docs/notebook-dsh/10-remote-shell.md）。
"""
from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
import threading
from pathlib import Path

import paramiko

PORT = int(os.environ.get("SSHD_PORT", "2222"))
HOME = Path.home()
USER_FILE = HOME / ".dshweb" / "ssh-user"
PASS_FILE = HOME / ".dshweb" / "ssh-pass"
HOSTKEY = HOME / ".dshweb" / "ssh_host_ed25519_key"


def _read(p: Path, default: str = "") -> str:
    try:
        return p.read_text().strip() or default
    except Exception:  # noqa: BLE001
        return default


class _PreloadedSocket:
    """把已读出的 banner 字节放回 socket 流里，供 paramiko 重新读取。"""

    def __init__(self, sock, preloaded: bytes):
        self._sock = sock
        self._buf = preloaded

    def __getattr__(self, name):
        return getattr(self._sock, name)

    def recv(self, n):
        if self._buf:
            data, self._buf = self._buf[:n], self._buf[n:]
            return data
        return self._sock.recv(n)

    def recv_into(self, buffer, nbytes=0):
        n = nbytes or len(buffer)
        data = self.recv(n)
        buffer[:len(data)] = data
        return len(data)

    def send(self, data):
        return self._sock.send(data)

    def sendall(self, data):
        return self._sock.sendall(data)

    def close(self):
        try:
            return self._sock.close()
        except Exception:  # noqa: BLE001
            return None

    def fileno(self):
        return self._sock.fileno()


class Server(paramiko.ServerInterface):
    def __init__(self, user: str, password: str):
        self.user = user
        self.password = password
        self.event = threading.Event()
        self.channels: dict[int, dict] = {}   # chanid -> {command, pty, event}

    def check_auth_none(self, username):
        # 只有服务端没设密码时才放行 none 认证
        if username == self.user and not self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_password(self, username, password):
        if username == self.user and (not self.password or password == self.password):
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "none,password"

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            self.channels[chanid] = {"command": None, "pty": False,
                                     "event": threading.Event()}
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, channel, term, width, height, pixelwidth,
                                  pixelheight, modes):
        st = self.channels.get(channel.get_id())
        if st is not None:
            st["pty"] = True
        return True

    def check_channel_shell_request(self, channel):
        st = self.channels.get(channel.get_id())
        if st is not None:
            st["event"].set()
        return True

    def check_channel_exec_request(self, channel, command):
        st = self.channels.get(channel.get_id())
        if st is not None:
            st["command"] = command.decode("utf-8", "replace")
            st["event"].set()
        return True


def _pump_shell(chan: paramiko.Channel):
    master, slave = pty.openpty()
    def _child_setup():
        os.setsid()
        # 把 slave 设成控制终端，否则 `tty`/`vim`/`top` 会报 "not a tty"
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    p = subprocess.Popen(
        ["/bin/bash", "-l"],
        stdin=slave, stdout=slave, stderr=slave,
        preexec_fn=_child_setup, close_fds=True,
    )
    os.close(slave)
    try:
        while True:
            r, _, _ = select.select([master, chan], [], [], 1.0)
            if master in r:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    break
                if not data:
                    break
                try:
                    chan.sendall(data)
                except (BrokenPipeError, OSError):
                    break
            if chan in r:
                if chan.recv_ready():
                    d = chan.recv(4096)
                    if not d:
                        break
                    os.write(master, d)
                else:
                    break
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGHUP)
        except Exception:  # noqa: BLE001
            pass
        try:
            os.close(master)
        except Exception:  # noqa: BLE001
            pass
        chan.close()


def _run_exec(chan: paramiko.Channel, command: str, use_pty: bool = False):
    if use_pty:
        # ssh -tt host cmd：与真 ssh 一致，给命令分配 tty
        master, slave = pty.openpty()
        def _setup():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        p2 = subprocess.Popen(["/bin/bash", "-c", command],
                              stdin=slave, stdout=slave, stderr=slave,
                              preexec_fn=_setup, close_fds=True)
        os.close(slave)
        try:
            while True:
                r, _, _ = select.select([master], [], [], 1.0)
                if r:
                    try:
                        d = os.read(master, 4096)
                    except OSError:
                        break
                    if not d:
                        break
                    chan.sendall(d)
                elif p2.poll() is not None:
                    break
            chan.send_exit_status(p2.wait())
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                os.close(master)
            except Exception:  # noqa: BLE001
                pass
            chan.close()
        return
    try:
        p = subprocess.run(["/bin/bash", "-lc", command], capture_output=True, timeout=3600)
        if p.stdout:
            chan.sendall(p.stdout)
        if p.stderr:
            chan.sendall_stderr(p.stderr)
        chan.send_exit_status(p.returncode)
    except Exception as e:  # noqa: BLE001
        chan.sendall_stderr(f"error: {e}\n".encode())
        chan.send_exit_status(1)
    finally:
        chan.close()


def handle(client: socket.socket):
    transport = None
    try:
        # 降低小包延迟（Nagle 会攒包，交互式场景明显）
        try:
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:  # noqa: BLE001
            pass
        # 先自己读第一行 banner，拦截非法客户端（避免 paramiko 内部抛异常）
        # Cloudflare 隧道会先连上来但不发数据，paramiko 会卡住/抛 SSHException，
        # 而 paramiko 5.x 的 Transport.run() 在未捕获异常时会 os._exit(1) 杀掉进程。
        transport = paramiko.Transport(client, default_window_size=2*1024*1024,
                                       default_max_packet_size=32768)
        transport.banner_timeout = 60
        transport.auth_timeout = 60
        # 关键：paramiko 默认首选 mlkem768x25519（后量子），纯 Python 实现要 ~2.2s；
        # 换成 curve25519-sha256 后握手降到亚秒级。
        try:
            opts = transport.get_security_options()
            # 排除后量子 KEX（mlkem768x25519 在纯 Python 下约 2s）；其余保留
            kept = tuple(k for k in opts.kex if not k.startswith("mlkem"))
            if kept:
                opts.kex = kept
            opts.ciphers = tuple(
                c for c in opts.ciphers
                if c in ("aes128-gcm@openssh.com", "aes128-ctr", "aes256-ctr")
            ) or opts.ciphers
        except Exception:  # noqa: BLE001
            pass
        hk = load_hostkey()
        if hk is None:
            print("[sshd] 没有可用 host key", flush=True)
            transport.close()
            return
        transport.add_server_key(hk)
        # 稳定性：每 15s 发 keepalive，隧道抖动时不至于被判死
        transport.set_keepalive(15)
        user = _read(USER_FILE, "atom")
        password = _read(PASS_FILE)   # 为空表示免密登录
        print(f"[sshd] auth 模式: {'免密' if not password else '密码'} user={user}", flush=True)
        srv = Server(user, password)
        try:
            transport.start_server(server=srv)
        except Exception as e:  # noqa: BLE001
            print(f"[sshd] start_server 失败: {type(e).__name__}", flush=True)
            try: transport.close()
            except Exception: pass
            try: client.close()
            except Exception: pass
            return
        # 一个 transport 上可以有多个 session channel（客户端复用连接时）
        # 注意：transport.is_active() 在客户端断开后才变 False；
        # 这里加总超时，避免线程永久挂住（之前 3 个线程卡死的情况）
        import time as _t
        deadline = _t.time() + 3600
        while transport.is_active() and _t.time() < deadline:
            chan = transport.accept(1.0)
            if chan is None:
                continue
            st = srv.channels.get(chan.get_id()) or {}
            ev = st.get("event")
            if ev is None or not ev.wait(10):
                chan.close()
                continue
            cmd = st.get("command")
            use_pty = bool(st.get("pty"))
            threading.Thread(
                target=(lambda c=chan, k=cmd, p=use_pty: _run_exec(c, k, use_pty=p)) if cmd
                else (lambda c=chan: _pump_shell(c)),
                daemon=True,
            ).start()
    except (BrokenPipeError, ConnectionResetError, OSError) as e:
        print(f"[sshd] conn closed: {type(e).__name__}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[sshd] conn error: {type(e).__name__}: {e}", flush=True)
    finally:
        try:
            if transport:
                transport.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            client.shutdown(socket.SHUT_RDWR)
        except Exception:  # noqa: BLE001
            pass
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def ensure_hostkey():
    if HOSTKEY.exists():
        return
    HOSTKEY.parent.mkdir(parents=True, exist_ok=True)
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from cryptography.hazmat.primitives import serialization
        sk = ed25519.Ed25519PrivateKey.generate()
        raw = sk.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        )
        HOSTKEY.write_bytes(raw)
    except Exception as e:  # noqa: BLE001
        print(f"[sshd] ed25519 生成失败，退回 RSA: {e}", flush=True)
        paramiko.RSAKey.generate(2048).write_private_key_file(
            str(HOME / ".dshweb" / "ssh_host_rsa_key"))
        return
    os.chmod(HOSTKEY, 0o600)
    print(f"[sshd] 生成 host key {HOSTKEY}", flush=True)


def load_hostkey():
    for cls, path in ((paramiko.Ed25519Key, HOSTKEY),
                      (paramiko.RSAKey, HOME / ".dshweb" / "ssh_host_rsa_key")):
        try:
            if path.exists():
                return cls(filename=str(path))
        except Exception:  # noqa: BLE001
            continue
    return None


def main():
    # 关键：SSH 客户端断开时写 socket 会触发 SIGPIPE，默认行为是杀进程。
    # 忽略它，改由 Python 抛 BrokenPipeError 由 handle() 捕获。
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    except Exception:  # noqa: BLE001
        pass
    ensure_hostkey()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", PORT))
    sock.listen(50)
    print(f"[sshd] listening 0.0.0.0:{PORT}", flush=True)
    print(f"[sshd] ready, pid={os.getpid()}", flush=True)

    # 健康看门狗：直接对 listen socket 做 getsockopt，判断内核是否真的在 LISTEN。
    # （原先读 /proc/net/tcp 判断 state==0A 会被同端口的 TIME_WAIT 行干扰，误判。）
    def _watch():
        while True:
            time.sleep(10)
            try:
                if sock.fileno() < 0:
                    print("[sshd] listen socket 已失效，退出待重启", flush=True)
                    os._exit(1)
                err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if err != 0:
                    print(f"[sshd] listen socket 异常 SO_ERROR={err}，退出待重启", flush=True)
                    os._exit(1)
            except Exception as e:  # noqa: BLE001
                print(f"[sshd] watchdog 检查异常 {type(e).__name__}，退出待重启", flush=True)
                os._exit(1)

    threading.Thread(target=_watch, daemon=True).start()

    # 心跳：确认进程本身活着（而不是卡死）
    def _beat():
        while True:
            time.sleep(30)
            print(f"[sshd] alive pid={os.getpid()}", flush=True)

    threading.Thread(target=_beat, daemon=True).start()

    while True:
        try:
            r, _, _ = select.select([sock], [], [], 1.0)
            if not r:
                continue
            client, addr = sock.accept()
            client.settimeout(30)
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
            continue
        # 每个连接交给独立子进程处理（subprocess 传 fd），
        # 子进程里 paramiko 怎么崩都不会碰到父进程的 listen socket。
        try:
            client_fd = client.detach()   # 拿裸 fd，避免 Python socket 对象跨进程
        except Exception:  # noqa: BLE001
            try: client.close()
            except Exception: pass
            continue
        try:
            import subprocess as _sp
            _sp.Popen(
                [sys.executable, os.path.abspath(__file__), "--handle-fd", str(client_fd)],
                pass_fds=(client_fd,),
                stdin=_sp.DEVNULL, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                start_new_session=True,
            )
            os.close(client_fd)
        except Exception as e:  # noqa: BLE001
            print(f"[sshd] spawn 失败 {type(e).__name__}: {e}", flush=True)
            try: os.close(client_fd)
            except Exception: pass


if __name__ == "__main__":
    # 子进程模式：从继承的 fd 接管一条连接
    if len(sys.argv) >= 3 and sys.argv[1] == "--handle-fd":
        try:
            fd = int(sys.argv[2])
            csock = socket.socket(fileno=fd)
            csock.settimeout(60)
            handle(csock)
        except BaseException as e:  # noqa: BLE001
            print(f"[sshd][child] {type(e).__name__}: {e}", flush=True)
        finally:
            os._exit(0)
    main()
