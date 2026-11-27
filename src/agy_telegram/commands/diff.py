"""只读查看当前绑定项目的 Git 变更摘要。"""

from __future__ import annotations

import codecs
import os
import selectors
import subprocess
import time


def run_git_diff_raw(project_path: str, max_chars: int = 24000) -> tuple[bool, str]:
    """只读查询工作区及暂存区变更，返回 (是否有实际 diff 内容, 原始文本)。"""
    if max_chars < 32:
        raise ValueError("max_chars 不能小于 32")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*args: str, limit: int = max_chars) -> str:
        """流式读取有界输出，禁用外部差异工具及文本转换。"""
        command = ["git", "--no-pager", "-c", "core.fsmonitor=false", *args]
        if args == ("rev-parse", "--is-inside-work-tree"):
            result = subprocess.run(
                command, cwd=project_path, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, check=True,
            )
            return result.stdout.rstrip()
        with subprocess.Popen(
            command, cwd=project_path, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            deadline = time.monotonic() + 15
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            chunks: list[str] = []
            size = 0
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while size < limit:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise subprocess.TimeoutExpired(command, 15)
                        data = os.read(process.stdout.fileno(), min(4096, limit - size))
                        chunk = decoder.decode(data, final=not data)[:limit - size]
                        chunks.append(chunk)
                        size += len(chunk)
                        if not data:
                            break
                if size < limit:
                    code = process.wait(timeout=max(0, deadline - time.monotonic()))
                    if code:
                        raise subprocess.CalledProcessError(code, command)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            return "".join(chunks).rstrip()

    try:
        if git("rev-parse", "--is-inside-work-tree") != "true":
            return False, "当前项目不是 Git 工作区。"
        status = git("status", "--short")
        if not status:
            return False, "当前项目无变更。"
        sections = ["工作区状态：\n" + status]
        size = len(sections[0])
        for flags, title in (([], "未暂存"), (["--cached"], "已暂存")):
            for detail in ("--stat", "--patch"):
                prefix = f"{title}：\n"
                remaining = max_chars - size - 2 - len(prefix)
                if remaining <= 0:
                    return True, "\n\n".join(sections)[:max_chars]
                output = git("diff", "--no-ext-diff", "--no-textconv", *flags, detail, limit=remaining)
                if output:
                    section = prefix + output
                    sections.append(section)
                    size += 2 + len(section)
    except subprocess.CalledProcessError as exc:
        if "rev-parse" in exc.cmd:
            return False, "当前项目不是 Git 工作区。"
        return False, "读取 Git 变更失败。"
    except subprocess.TimeoutExpired:
        return False, "读取 Git 变更超时。"
    except OSError:
        return False, "无法读取项目目录或执行 Git。"

    body = "\n\n".join(sections)
    if len(body) > max_chars:
        body = body[:max_chars]
    return True, body


def run_git_diff_summary(project_path: str, max_chars: int = 3200) -> str:
    """只读查询工作区及暂存区变更，返回有长度上限的 Markdown。"""
    has_diff, body = run_git_diff_raw(project_path, max_chars=max_chars)
    if not has_diff:
        return body
    body = body.replace("```", "``\u200b`")
    prefix, suffix, marker = "```diff\n", "\n```", "\n…（已截断）"
    budget = max_chars - len(prefix) - len(suffix)
    if len(body) > budget:
        body = body[:budget - len(marker)] + marker
    return prefix + body + suffix
