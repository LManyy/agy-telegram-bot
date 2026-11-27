"""通用单消息分页切分、持久化缓存与内联翻页键盘组件。"""

from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path
from typing import Any


from ..md_renderer import truncate_utf16, utf16_len


def paginate_text(
    body: str,
    *,
    header: str = "",
    page_chars: int = 2400,
    max_pages: int = 8,
    code_lang: str = "",
    overflow_notice: str = "⚠️ 内容过长已达手机端展示上限，完整内容请在本地终端查看。",
) -> list[str]:
    """按 UTF-16 预算逐行分页，并为页头、围栏和截断提示预留空间。"""
    raw = (body or "").strip()
    if not raw:
        return [truncate_utf16(header.strip() or "(空内容)", 4096)]

    safe_max_pages = max(1, max_pages)
    page_suffix = f"（第 {safe_max_pages}/{safe_max_pages} 页）" if safe_max_pages > 1 else ""
    header_overhead = utf16_len(header + page_suffix) + 2 if header else 0
    fence_overhead = utf16_len(f"```{code_lang}\n\n```") if code_lang else 0
    available = 4096 - header_overhead - fence_overhead
    if available < 2:
        raise ValueError("页头或围栏标签过长，无法容纳正文")
    safe_page_chars = min(max(300, page_chars), available)
    if code_lang:
        raw = raw.replace("```", "``\u200b`")

    lines = raw.splitlines()
    raw_pages: list[str] = []
    cur_lines: list[str] = []
    cur_len = 0
    truncated = False

    for line in lines:
        # 单行超长时按片段切分，避免单页撑爆 Telegram 限制
        pieces: list[str] = []
        remaining = line
        while utf16_len(remaining) > safe_page_chars:
            piece = truncate_utf16(remaining, safe_page_chars)
            pieces.append(piece)
            remaining = remaining[len(piece):]
        pieces.append(remaining)
        for piece in pieces:
            add_len = utf16_len(piece) + (1 if cur_lines else 0)
            if cur_lines and cur_len + add_len > safe_page_chars:
                raw_pages.append("\n".join(cur_lines))
                if len(raw_pages) >= safe_max_pages:
                    truncated = True
                    break
                cur_lines = [piece]
                cur_len = utf16_len(piece)
            else:
                cur_lines.append(piece)
                cur_len += add_len
        if truncated:
            break

    if not truncated and cur_lines:
        if len(raw_pages) < safe_max_pages:
            raw_pages.append("\n".join(cur_lines))
        else:
            truncated = True

    total = len(raw_pages)
    rendered_pages: list[str] = []
    for idx, chunk in enumerate(raw_pages):
        parts: list[str] = []
        if header:
            parts.append(f"{header}（第 {idx + 1}/{total} 页）" if total > 1 else header)
        notice = ""
        if truncated and idx == total - 1 and overflow_notice:
            notice = truncate_utf16(overflow_notice, max(0, available - 2))
            chunk = truncate_utf16(chunk, available - utf16_len(notice) - 2)
        if code_lang:
            parts.append(f"```{code_lang}\n{chunk}\n```")
        else:
            parts.append(chunk)
        if notice:
            parts.append(notice)
        rendered_pages.append("\n\n".join(parts))
    return rendered_pages


def build_page_keyboard(
    token: str,
    page: int,
    total_pages: int,
    back_cb: str = "menu:home",
    exportable: bool = False,
) -> dict[str, Any]:
    """构建通用单消息翻页按钮行。"""
    rows: list[list[dict[str, str]]] = []
    if total_pages > 1:
        nav: list[dict[str, str]] = []
        if page > 0:
            nav.append({"text": "⬅ 上一页", "callback_data": f"pg:{token}:{page - 1}"})
        nav.append({"text": f"{page + 1}/{total_pages}", "callback_data": "pg:noop"})
        if page + 1 < total_pages:
            nav.append({"text": "下一页 ➡", "callback_data": f"pg:{token}:{page + 1}"})
        rows.append(nav)
    bottom: list[dict[str, str]] = []
    if exportable:
        bottom.append({"text": "📄 导出 .md", "callback_data": f"pg:export:{token}"})
    bottom.append({"text": "« 返回主菜单", "callback_data": back_cb})
    rows.append(bottom)
    return {"inline_keyboard": rows}


class PageCache:
    """带持久化与条数上限的通用分页缓存（重启后仍可继续翻页）。"""

    def __init__(self, cache_file: Path | None = None, max_entries: int = 60) -> None:
        self.cache_file = cache_file
        self.max_entries = max(10, max_entries)
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.cache_file is None or not self.cache_file.is_file():
            return
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(v, dict) and isinstance(v.get("pages"), list) and v["pages"]:
                        self._items[str(k)] = {
                            "pages": [str(p) for p in v["pages"]],
                            "back_cb": str(v.get("back_cb") or "menu:home"),
                            "raw_body": str(v.get("raw_body") or ""),
                        }
        except Exception:
            pass

    def _save_locked(self) -> None:
        if self.cache_file is None:
            return
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._items, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.cache_file)
        except Exception:
            pass

    def put(self, pages: list[str], back_cb: str = "menu:home", raw_body: str = "") -> str:
        token = secrets.token_hex(4)
        with self._lock:
            self._items[token] = {"pages": list(pages), "back_cb": back_cb, "raw_body": raw_body}
            while len(self._items) > self.max_entries:
                oldest = next(iter(self._items))
                self._items.pop(oldest, None)
            self._save_locked()
        return token

    def get_raw(self, token: str) -> str:
        with self._lock:
            entry = self._items.get(token)
            return str(entry.get("raw_body") or "") if entry else ""

    def get(self, token: str, page: int) -> tuple[str, dict[str, Any]] | None:
        with self._lock:
            entry = self._items.get(token)
            if not entry:
                return None
            pages: list[str] = entry["pages"]
            back_cb: str = entry["back_cb"]
            exportable = bool(entry.get("raw_body"))
        idx = max(0, min(page, len(pages) - 1))
        return pages[idx], build_page_keyboard(token, idx, len(pages), back_cb=back_cb, exportable=exportable)
