"""/resume 会话选择视图构建。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agy_ro import list_project_conversations
from ..topic_store import TopicBinding


def build_resume_prompt(
    *,
    topic_key: str,
    binding: TopicBinding,
    bound_map: dict[str, str],
    db_path: Path,
    page_size: int = 8,
    page: int = 0,
    prefix: str | None = None,
) -> tuple[str, dict[str, Any]]:
    convs = list_project_conversations(binding.project_id, db_path=db_path)

    total = len(convs)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    slice_items = convs[page * page_size : (page + 1) * page_size]

    rows: list[list[dict[str, str]]] = []
    for item in slice_items:
        owner = bound_map.get(item["id"])
        title_disp = item["title"]
        if item["id"] == binding.conversation_id and binding.session_title and title_disp == "(无标题)":
            title_disp = binding.session_title
        if item["id"] == binding.conversation_id:
            mark = "✅ "
        elif owner and owner != topic_key:
            mark = "🔒 "
        else:
            mark = "💬 "
        label = f"{mark}{title_disp} ({item['time'][5:]})"
        rows.append([{"text": label[:60], "callback_data": f"sc:{item['id']}"}])

    nav_row: list[dict[str, str]] = []
    if page > 0:
        nav_row.append({"text": "⬅ 上一页", "callback_data": f"rp:{page - 1}"})
    if page < total_pages - 1:
        nav_row.append({"text": "下一页 ➡", "callback_data": f"rp:{page + 1}"})
    if nav_row:
        rows.append(nav_row)

    rows.append([{"text": "➕ 快速新建会话", "callback_data": "new_quick"}])
    rows.append([{"text": "« 返回主菜单", "callback_data": "menu:home"}])

    header = prefix or f"项目 `{binding.project_name}` 的历史会话（第 {page + 1}/{total_pages} 页，共 {total} 条，`🔒` 表示已被其他 Topic 占用）："
    if not slice_items:
        header = f"项目 `{binding.project_name}` 暂无历史会话。\n请点击下方「➕ 快速新建会话」，或发送 `/new <会话名>`。"
    return header, {"inline_keyboard": rows}
