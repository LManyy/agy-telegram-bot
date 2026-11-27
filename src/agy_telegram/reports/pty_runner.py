"""通过原生 PTY 获取 AGY 的交互式报告（支持短生命周期与常驻全局 TUI 复用）。"""

from __future__ import annotations

import errno
import fcntl
import math
import os
import pty
import re
import select
import signal
import struct
import termios
import threading
import time

from .quota_parser import clean_ansi

_LOGIN_ERR = "Error: AGY CLI is not signed in. Please authenticate AGY on the server."


def _spawn_pty_process(
    agy_bin: str,
    cwd: str,
    conversation_id: str | None = None,
) -> tuple[int, int]:
    """创建 PTY 子进程并返回 (pid, master_fd)。"""
    master, slave = pty.openpty()
    try:
        pid = os.fork()
    except BaseException:
        os.close(master)
        os.close(slave)
        raise

    if pid == 0:
        try:
            os.close(master)
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 80, 120, 0, 0))
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            for fd in (0, 1, 2):
                os.dup2(slave, fd)
            if slave > 2:
                os.close(slave)
            os.chdir(cwd)
            env = dict(os.environ)
            env.update(TERM="xterm-256color", NO_COLOR="0")
            if not env.get("HOME"):
                env["HOME"] = os.path.expanduser("~")
            for key in tuple(env):
                if key.startswith("TELEGRAM_"):
                    env.pop(key)
            argv = [agy_bin]
            if conversation_id:
                argv.extend(["--conversation", conversation_id, "--prompt-interactive", ""])
            os.execvpe(agy_bin, argv, env)
        except BaseException as exc:
            try:
                os.write(2, f"exec failed: {exc}\n".encode("utf-8", errors="replace"))
            finally:
                os._exit(1)

    os.close(slave)
    os.set_blocking(master, False)
    return pid, master


def _kill_and_reap(pid: int, master: int) -> None:
    """强杀子进程组、关闭 master fd 并回收僵尸进程。"""
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    finally:
        try:
            os.close(master)
        except OSError:
            pass
        finally:
            while True:
                try:
                    os.waitpid(pid, 0)
                    break
                except InterruptedError:
                    continue
                except ChildProcessError:
                    break


def _pause_until(deadline: float, seconds: float, label: str) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(label)
    time.sleep(min(seconds, remaining))


def _write_all(master: int, data: bytes, deadline: float, label: str) -> None:
    offset = 0
    while offset < len(data):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(label)
        _, writable, _ = select.select([], [master], [], min(0.05, remaining))
        if writable:
            offset += os.write(master, data[offset:])


def _drain_nonblocking(master: int) -> None:
    """非阻塞排空 PTY 中残留的旧输出。"""
    while True:
        readable, _, _ = select.select([master], [], [], 0.0)
        if not readable:
            break
        try:
            chunk = os.read(master, 4096)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EIO):
                break
            raise
        if not chunk:
            break


def _has_prompt_ready(cleaned: str, lowered: str) -> bool:
    return (
        bool(re.search(r"(?m)^[ \t]*[❯>][ \t]*(?:\n|$)", cleaned))
        or any(
            marker in lowered
            for marker in (
                "for shortcuts",
                "type a command",
                "ask anything",
                "bypass permissions",
                "plan mode",
            )
        )
        or ("accept-edits" in lowered and "gemini" in lowered)
    )


def _has_report_result(command: str, lowered: str) -> bool:
    if command in ("/usage", "/quota"):
        return (
            ("weekly limit" in lowered or "five hour limit" in lowered)
            and ("within each group" in lowered or "claude" in lowered or "quota available" in lowered)
        )
    return any(
        marker in lowered
        for marker in (
            "credits remaining",
            "g1 credits",
            "balance:",
            "active context",
            "context usage",
            "context window",
            "estimated tokens",
        )
    )


def _wait_until_prompt_ready(
    master: int,
    deadline: float,
    timeout_label: str,
) -> str | None:
    """等待 TUI 完成初始化并停留在输入提示符；若需登录则返回提示文案，EOF 返回空串。"""
    output = bytearray()
    handled_trust = False
    prompt_first_seen: float | None = None
    last_data_time = time.monotonic()

    while time.monotonic() < deadline:
        readable, _, _ = select.select([master], [], [], min(0.05, max(0.0, deadline - time.monotonic())))
        if readable:
            try:
                data = os.read(master, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    return clean_ansi(output.decode("utf-8", errors="ignore")).strip() or "AGY returned no output."
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise
            if not data:
                return clean_ansi(output.decode("utf-8", errors="ignore")).strip() or "AGY returned no output."
            output.extend(data)
            last_data_time = time.monotonic()

        cleaned = clean_ansi(output.decode("utf-8", errors="ignore"))
        lowered = cleaned.lower()
        now = time.monotonic()

        if "select login method" in lowered and "use arrow keys" in lowered:
            return _LOGIN_ERR
        if not handled_trust:
            menu = "yes, i trust this folder" in lowered
            legacy = "trust" in lowered and any(marker in lowered for marker in ("[y/n]", "yes/no", "?"))
            if menu or legacy:
                _pause_until(deadline, 0.3, timeout_label)
                _write_all(master, b"\r" if menu else b"y\r", deadline, timeout_label)
                handled_trust = True
                prompt_first_seen = None
                output.clear()
                last_data_time = time.monotonic()
                _pause_until(deadline, 0.4, timeout_label)
                continue

        if _has_prompt_ready(cleaned, lowered):
            if prompt_first_seen is None:
                prompt_first_seen = now
            if now - prompt_first_seen >= 0.25 and now - last_data_time >= 0.2:
                return None
    raise TimeoutError(timeout_label)


def _send_command_and_collect(
    master: int,
    command: str,
    deadline: float,
    timeout_label: str,
) -> str:
    """向已就绪的 PTY 发送斜杠命令并收集输出直至稳定。"""
    _write_all(master, command.encode("utf-8"), deadline, timeout_label)
    _pause_until(deadline, 0.08, timeout_label)
    _write_all(master, b"\r", deadline, timeout_label)

    output = bytearray()
    retried_enter = False
    last_data_time = time.monotonic()

    while time.monotonic() < deadline:
        readable, _, _ = select.select([master], [], [], min(0.05, max(0.0, deadline - time.monotonic())))
        if readable:
            try:
                data = os.read(master, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise
            if not data:
                break
            output.extend(data)
            last_data_time = time.monotonic()

        cleaned = clean_ansi(output.decode("utf-8", errors="ignore"))
        lowered = cleaned.lower()
        now = time.monotonic()
        has_result = _has_report_result(command, lowered)
        idle = now - last_data_time
        if has_result and idle >= 0.35:
            break
        if not retried_enter and idle >= 1.5 and not has_result:
            _write_all(master, b"\r", deadline, timeout_label)
            retried_enter = True
            last_data_time = time.monotonic()
        elif idle >= 2.8 and output:
            break
    else:
        raise TimeoutError(timeout_label)

    return clean_ansi(output.decode("utf-8", errors="ignore")).strip() or "AGY returned no output."


def run_agy_tui_report(
    *,
    agy_bin: str,
    cwd: str,
    command: str,
    conversation_id: str | None = None,
    timeout_seconds: float = 25.0,
) -> str:
    """启动临时终端，处理信任提示并返回斜杠命令的纯文本报告。"""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds 必须为有限正数")
    timeout_label = f"PTY {command} 超时（{timeout_seconds:g} 秒）"
    deadline = time.monotonic() + timeout_seconds
    pid, master = _spawn_pty_process(agy_bin, cwd, conversation_id=conversation_id)
    try:
        early = _wait_until_prompt_ready(master, deadline, timeout_label)
        if early is not None:
            return early
        return _send_command_and_collect(master, command, deadline, timeout_label)
    finally:
        _kill_and_reap(pid, master)


class PersistentTuiSession:
    """专门用于 /usage 与 /credits 的无会话常驻 PTY，复用进程以消除冷启动耗时。"""

    def __init__(self, agy_bin: str = "agy", cwd: str = "/tmp") -> None:
        self.agy_bin = agy_bin
        self.cwd = cwd if os.path.isdir(cwd) else "."
        self._lock = threading.Lock()
        self._pid: int | None = None
        self._master: int | None = None
        self._closed = False

    def _is_alive_locked(self) -> bool:
        if self._pid is None or self._master is None:
            return False
        try:
            done_pid, _ = os.waitpid(self._pid, os.WNOHANG)
        except ChildProcessError:
            self._pid = None
            try:
                os.close(self._master)
            except OSError:
                pass
            self._master = None
            return False
        if done_pid != 0:
            self._pid = None
            try:
                os.close(self._master)
            except OSError:
                pass
            self._master = None
            return False
        return True

    def _close_locked(self) -> None:
        pid, master = self._pid, self._master
        self._pid = None
        self._master = None
        if pid is not None and master is not None:
            _kill_and_reap(pid, master)
        elif master is not None:
            try:
                os.close(master)
            except OSError:
                pass

    def close(self) -> None:
        """优雅关闭常驻 TUI 子进程（可重复调用）。"""
        with self._lock:
            self._closed = True
            self._close_locked()

    def query(self, command: str, timeout_seconds: float = 20.0) -> str:
        """在常驻 TUI 中执行全局斜杠命令，失败时自动重建重试一次。"""
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须为有限正数")

        with self._lock:
            if self._closed:
                raise RuntimeError("常驻 TUI 已关闭")
            last_exc: Exception | None = None
            for attempt in range(2):
                timeout_label = f"PTY {command} 超时（{timeout_seconds:g} 秒）"
                deadline = time.monotonic() + timeout_seconds
                try:
                    if not self._is_alive_locked():
                        pid, master = _spawn_pty_process(self.agy_bin, self.cwd, conversation_id=None)
                        self._pid, self._master = pid, master
                        early = _wait_until_prompt_ready(master, deadline, timeout_label)
                        if early is not None:
                            self._close_locked()
                            return early
                    else:
                        assert self._master is not None
                        _drain_nonblocking(self._master)

                    assert self._master is not None
                    result = _send_command_and_collect(self._master, command, deadline, timeout_label)
                    # 查询结束后发 Esc 退出覆盖面板并等待退回输入提示符，避免下次命令被转义吞字
                    try:
                        _write_all(self._master, b"\x1b", time.monotonic() + 1.0, timeout_label)
                        reset_deadline = time.monotonic() + 0.6
                        reset_buf = bytearray()
                        while time.monotonic() < reset_deadline:
                            r, _, _ = select.select([self._master], [], [], 0.05)
                            if not r:
                                if reset_buf:
                                    break
                                continue
                            chunk = os.read(self._master, 4096)
                            if not chunk:
                                break
                            reset_buf.extend(chunk)
                            if "for shortcuts" in clean_ansi(reset_buf.decode("utf-8", errors="ignore")).lower():
                                _drain_nonblocking(self._master)
                                break
                    except Exception:
                        self._close_locked()
                    return result
                except Exception as exc:
                    last_exc = exc
                    self._close_locked()
                    if attempt == 0 and not self._closed:
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("常驻 TUI 查询失败")
