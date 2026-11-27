"""会话控制命令模块：/title、/compact、/rewind。"""

from __future__ import annotations

import os
import pty
import re
import select
import shutil
import signal
import subprocess
import time
from typing import Callable

from ..topic_store import TopicBinding, TopicStore

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def rename_topic_session(
    store: TopicStore,
    chat_id: int,
    thread_id: int | None,
    raw_title: str,
) -> tuple[bool, str]:
    """更新当前 Topic 绑定的会话显示标题（不写入 agy 本地数据库）。"""
    title = " ".join(raw_title.split()).strip()
    if not title:
        return False, "用法：`/title <新标题>`"
    binding = store.get(chat_id, thread_id)
    if binding is None or not binding.conversation_id:
        return False, "当前 Topic 尚未绑定会话，请先 `/new` 或恢复一个会话。"
    if len(title) > 80:
        title = title[:77] + "..."
    store.set_conversation(chat_id, thread_id, binding.conversation_id, title)
    return True, f"🏷️ 已更新当前会话标题为：`{title}`"


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text).replace("\r", "")


def run_pty_session_command(
    binding: TopicBinding,
    slash_cmd: str,
    *,
    agy_bin: str | None = None,
    timeout: float = 18.0,
) -> tuple[bool, str]:
    """在空闲时通过伪终端向 `agy --resume` 发送 `/compact` 或 `/rewind` 并捕获结果摘要。"""
    if not binding.conversation_id:
        return False, "当前 Topic 尚未绑定会话。"
    bin_path = agy_bin or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
    if not bin_path or not os.path.exists(bin_path):
        return False, f"未找到 `agy` 可执行文件，无法执行 `{slash_cmd}`。"

    cmd = [bin_path, "--resume", binding.conversation_id]
    master_fd, slave_fd = pty.openpty()
    proc: subprocess.Popen[bytes] | None = None
    output_chunks: list[bytes] = []
    try:
        env = dict(os.environ)
        env.setdefault("TERM", "xterm-256color")
        proc = subprocess.Popen(
            cmd,
            cwd=binding.project_path,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            preexec_fn=os.setsid,
        )
        os.close(slave_fd)
        slave_fd = -1

        # 等待 TUI 就绪并发送斜杠命令，随后退出
        deadline = time.monotonic() + timeout
        sent_cmd = False
        sent_exit = False
        cmd_sent_at = 0.0
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.25)
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                output_chunks.append(data)
            now = time.monotonic()
            if not sent_cmd and (output_chunks or now + timeout - deadline > 1.5):
                os.write(master_fd, f"{slash_cmd}\r".encode("utf-8"))
                sent_cmd = True
                cmd_sent_at = now
            elif sent_cmd and not sent_exit and (now - cmd_sent_at) >= 3.0:
                os.write(master_fd, b"\x03\x04")
                sent_exit = True
            if proc.poll() is not None and not rlist:
                break

        raw_text = _strip_ansi(b"".join(output_chunks).decode("utf-8", errors="replace"))
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        if not sent_cmd:
            return False, f"⚠️ `{slash_cmd}` 未能发送至终端（等待就绪超时）。"
        if proc.returncode not in (None, 0):
            tail = "\n".join(lines[-8:]) if lines else f"退出码 {proc.returncode}"
            return False, f"⚠️ `{slash_cmd}` 执行异常（退出码 {proc.returncode}）：\n```text\n{tail}\n```"
        if not lines and time.monotonic() >= deadline:
            return False, f"⚠️ `{slash_cmd}` 执行超时，未收到终端输出。"
        tail = "\n".join(lines[-8:]) if lines else "（命令已发送，无额外终端文本输出）"
        if len(tail) > 1200:
            tail = tail[-1200:]
        return True, f"✅ `{slash_cmd}` 执行完成：\n```text\n{tail}\n```"
    except Exception as exc:
        return False, f"⚠️ 执行 `{slash_cmd}` 失败：{exc}"
    finally:
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=1.0)
                except Exception:
                    pass


def run_compact_via_acp(
    acp_runner: object,
    conversation_id: str,
    *,
    model: str = "",
    effort: str = "",
    mode: str = "",
    on_progress: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """当 PTY `/compact` 不可用或需要显式摘要时，通过 ACP 让当前会话生成精简上下文摘要。"""
    prompt = (
        "请执行一次上下文压缩总结：用不超过 10 条要点总结当前会话的目标、已完成改动、关键文件路径、未完成事项与约束，不要修改任何文件。"
    )
    try:
        full_text, _, _ = acp_runner.run_prompt(  # type: ignore[attr-defined]
            prompt,
            desired_session_id=conversation_id,
            on_progress=on_progress,
            model=model,
            effort=effort,
            mode=mode,
        )
        summary = (full_text or "").strip() or "(无摘要输出)"
        if len(summary) > 1800:
            summary = summary[:1797] + "..."
        return True, f"🗜️ 会话上下文摘要：\n\n{summary}"
    except Exception as exc:
        return False, f"⚠️ 生成摘要失败：{exc}"
