"""/proj 命令与分页项目树视图构建。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..agy_ro import format_projects_text, list_bindable_projects


def build_proj_view(
    *,
    command_only: bool,
    project_roots: list[str],
    projects_dir: Path,
    db_path: Path,
    keyword: str = "",
    show_all: bool = False,
    page: int = 0,
    formatter: Callable[..., str] = format_projects_text,
) -> tuple[str, dict[str, Any]]:
    raw_tree = formatter(
        keyword,
        show_all=show_all,
        projects_dir=projects_dir,
        db_path=db_path,
    )
    tree_lines = raw_tree.splitlines()
    if tree_lines and tree_lines[-1].startswith("使用 "):
        tree_lines = tree_lines[:-2] if len(tree_lines) >= 2 and tree_lines[-2] == "" else tree_lines[:-1]

    formatted_lines: list[str] = []
    for line in tree_lines:
        if not line:
            formatted_lines.append("")
        elif not line[0].isspace() and line[0] not in ("├", "└", "│"):
            parts = line.split("  ", 1)
            if len(parts) == 2:
                formatted_lines.append(f"📁 **{parts[0]}**  `{parts[1][:8]}`")
            else:
                formatted_lines.append(f"📁 **{line}**")
        elif "  " in line and not line.lstrip().startswith("/"):
            idx = line.rfind("  ")
            left, right = line[:idx], line[idx + 2 :]
            formatted_lines.append(f"{left}  `{right}`")
        else:
            formatted_lines.append(f"`{line}`" if line.strip().startswith(("├", "└")) and "/" in line else line)

    blocks = [block for block in "\n".join(formatted_lines).split("\n\n") if block]
    pages: list[list[str]] = [[]]
    for block in blocks:
        if len(block) > 2800:
            notice = "…（项目内容过长，已省略部分条目）"
            lines = block.splitlines()
            kept: list[str] = []
            for line in lines:
                if len("\n".join(kept + [line, notice])) > 2800:
                    break
                kept.append(line)
            if not kept:
                kept = ["项目名称过长：" + lines[0][:2700].replace("`", "").replace("*", "")]
            block = "\n".join(kept + [notice])
        current = pages[-1]
        if current and (len(current) >= 5 or len("\n\n".join(current + [block])) > 2800):
            pages.append([])
        pages[-1].append(block)
    page = max(0, min(page, len(pages) - 1))
    text = "\n\n".join(pages[page])
    if len(pages) > 1:
        text = f"📄 **项目列表（第 {page + 1}/{len(pages)} 页，共 {len(blocks)} 项，点击下方翻页）**\n\n{text}"

    rows: list[list[dict[str, str]]] = []
    toggle_label = "📁 仅有效会话" if show_all else "🔍 显示全部（含空会话）"
    toggle_flag = "0" if show_all else "1"
    rows.append(
        [
            {"text": toggle_label, "callback_data": f"pv:{toggle_flag}"},
            {"text": "🔄 刷新", "callback_data": f"pv:{int(show_all)}:{page}"},
        ]
    )

    navigation: list[dict[str, str]] = []
    if page > 0:
        navigation.append({"text": "⬅ 上一页", "callback_data": f"pv:{int(show_all)}:{page - 1}"})
    if page + 1 < len(pages):
        navigation.append({"text": "下一页 ➡", "callback_data": f"pv:{int(show_all)}:{page + 1}"})
    if navigation:
        rows.append(navigation)

    if not command_only:
        bindable = list_bindable_projects(project_roots, projects_dir=projects_dir)
        row: list[dict[str, str]] = []
        for proj in bindable:
            cb_data = f"bp:{proj.id}"
            if len(cb_data.encode("utf-8")) > 64:
                continue
            row.append({"text": f"📌 绑定 {proj.name}", "callback_data": cb_data})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)

    rows.append([{"text": "« 返回主菜单", "callback_data": "menu:home"}])
    return text, {"inline_keyboard": rows}
