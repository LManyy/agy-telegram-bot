"""Telegram 消息分包（保持代码块闭合与 UTF-16 预算）、Markdown->HTML 渲染与末尾状态行生成。"""

from __future__ import annotations

import math
import os
import subprocess
from datetime import datetime, timezone
from typing import Any

from .md_renderer import markdown_to_tg_html, truncate_utf16, utf16_len

TG_SAFE_LIMIT = 3400
TG_HTML_MAX_UTF16 = 4000


def _update_fence_state(text: str, initial_fence: str | None) -> str | None:
    """扫描片段内围栏代码块开闭状态，返回未闭合的起始围栏行或 None。"""
    fence_state = initial_fence
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            fence_state = stripped if fence_state is None else None
    return fence_state


def _fits_tg_budget(candidate: str, html_limit: int) -> bool:
    return utf16_len(markdown_to_tg_html(candidate)) <= html_limit


def split_markdown_chunks(text: str, limit: int = TG_SAFE_LIMIT) -> list[str]:
    """按段落、代码块边界及渲染后 UTF-16 长度安全拆分长文本。"""
    if not text:
        return [""]
    html_limit = TG_HTML_MAX_UTF16 if limit >= TG_SAFE_LIMIT else max(limit, min(TG_HTML_MAX_UTF16, limit + 400))
    if len(text) <= limit and _fits_tg_budget(text, html_limit):
        return [text]

    chunks: list[str] = []
    remaining = text
    open_fence: str | None = None

    while remaining:
        prefix = f"{open_fence}\n" if open_fence is not None else ""
        budget = max(120, limit - len(prefix) - 8)

        # 若剩余全文已满足字符与渲染后 UTF-16 预算，直接收尾
        candidate_all = prefix + remaining
        if len(remaining) <= budget and _fits_tg_budget(candidate_all, html_limit):
            chunks.append(candidate_all)
            break

        # 先按原文 budget 找段落或换行切分点
        high = min(len(remaining), budget)
        cut = remaining.rfind("\n\n", 0, high)
        if cut < high // 2:
            cut = remaining.rfind("\n", 0, high)
        if cut <= 0:
            cut = high

        # 若切出的片段渲染后仍超过 Telegram HTML UTF-16 上限，按换行或二分收缩
        def _build_chunk(c: int) -> tuple[str, str | None]:
            seg = remaining[:c].rstrip()
            if not seg:
                seg = remaining[:c]
            f_state = _update_fence_state(seg, open_fence)
            body = f"{prefix}{seg}\n```" if f_state is not None else f"{prefix}{seg}"
            return body, f_state

        chunk_text, fence_state = _build_chunk(cut)
        if not _fits_tg_budget(chunk_text, html_limit) and cut > 1:
            lo, hi = 1, cut
            best = 1
            while lo <= hi:
                mid = (lo + hi) // 2
                # 尽量对齐到换行符
                nl = remaining.rfind("\n", lo, mid + 1)
                probe = nl if nl > lo else mid
                probe_text, _ = _build_chunk(probe)
                if _fits_tg_budget(probe_text, html_limit):
                    best = probe
                    lo = mid + 1
                else:
                    hi = mid - 1
            cut = best
            chunk_text, fence_state = _build_chunk(cut)

        part = remaining[:cut].rstrip()
        if not part:
            part = remaining[:cut]
        remaining = remaining[cut:].lstrip("\n")

        if fence_state is not None:
            chunks.append(f"{prefix}{part}\n```")
            open_fence = fence_state
        else:
            chunks.append(f"{prefix}{part}")
            open_fence = None

    return [c for c in chunks if c]


def get_git_branch(cwd: str) -> str:
    """只读获取当前目录的 git 分支名。"""
    if not cwd or not os.path.isdir(cwd):
        return ""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=0.3,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def _fmt_duration(secs: int) -> str:
    if secs < 60:
        return "<1m"
    mins = secs // 60
    hours, mins = divmod(mins, 60)
    days, hours = divmod(hours, 24)
    if days > 0:
        return f"{days}d{hours}h"
    if hours > 0:
        return f"{hours}h{mins}m"
    return f"{mins}m"


def _pick_bucket(quota: dict[str, Any], preferred: str, keywords: tuple[str, ...]) -> dict[str, Any] | None:
    if preferred in quota and isinstance(quota[preferred], dict):
        return quota[preferred]
    for key, val in quota.items():
        if isinstance(key, str) and isinstance(val, dict):
            low = key.lower()
            if any(kw in low for kw in keywords):
                return val
    return None


def _get_reset_seconds(bucket: dict[str, Any] | None) -> int | None:
    if not bucket:
        return None
    sec = bucket.get("reset_in_seconds")
    if sec is not None and not isinstance(sec, bool):
        try:
            sec_val = float(sec)
            if math.isfinite(sec_val):
                return max(0, int(sec_val))
        except (TypeError, ValueError):
            pass
    rt = bucket.get("reset_time")
    if isinstance(rt, str) and rt.strip():
        try:
            ts = rt.strip()
            if ts.endswith("Z"):
                ts = ts[:-1] + "+00:00"
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0, int((dt - datetime.now(timezone.utc)).total_seconds()))
        except ValueError:
            pass
    return None


def _get_quota_pct(bucket: dict[str, Any] | None) -> int | None:
    if not bucket:
        return None
    val = bucket.get("remaining_pct")
    if val is None or isinstance(val, bool):
        rem = bucket.get("remaining")
        lim = bucket.get("limit")
        if isinstance(rem, (int, float)) and isinstance(lim, (int, float)) and lim > 0:
            val = (rem / lim) * 100.0
    if val is None or isinstance(val, bool):
        return None
    try:
        pct = float(val)
        if math.isfinite(pct):
            return max(0, min(100, int(round(pct))))
    except (TypeError, ValueError):
        pass
    return None


def format_status_footer(project_name: str, meta: dict[str, Any] | None = None) -> str:
    """生成回复末尾的精简状态行：项目名 · 额度4条 · 模型 · 推理。"""
    parts = [project_name]
    info = meta or {}

    quota = info.get("quota")
    if isinstance(quota, dict) and quota:
        b5 = _pick_bucket(quota, "gemini-5h", ("5h", "5_h", "5-hour"))
        bw = _pick_bucket(quota, "gemini-weekly", ("weekly", "7d"))

        r5 = _get_reset_seconds(b5)
        rw = _get_reset_seconds(bw)
        if r5 is not None:
            parts.append(f"5h reset {_fmt_duration(r5)}")
        if rw is not None:
            parts.append(f"7d reset {_fmt_duration(rw)}")

        p5 = _get_quota_pct(b5)
        pw = _get_quota_pct(bw)
        if p5 is not None:
            parts.append(f"5h {p5}%")
        if pw is not None:
            parts.append(f"weekly {pw}%")

    model = str(info.get("model") or "").strip()
    if model:
        parts.append(model)
    effort = str(info.get("effort") or "").strip()
    if effort:
        parts.append(effort)
    return " · ".join(parts)
