"""Telegram 内联键盘与导航按钮构建。"""

from __future__ import annotations

from typing import Any


def build_menu_entry_keyboard() -> dict[str, Any]:
    """默认附着在消息下方的紧凑单按钮主菜单入口（不占空间）。"""
    return {"inline_keyboard": [[{"text": "📋 主菜单", "callback_data": "menu:open"}]]}


def back_to_menu_kb() -> dict[str, Any]:
    """返回主菜单按钮。"""
    return {"inline_keyboard": [[{"text": "« 返回主菜单", "callback_data": "menu:home"}]]}


def build_menu_keyboard(command_only: bool = False) -> dict[str, Any]:
    """生成主菜单内联按钮（危险/易误触操作收口至二级管理菜单）。"""
    if command_only:
        rows = [
            [
                {"text": "📂 项目列表", "callback_data": "menu:proj"},
                {"text": "📊 当前状态", "callback_data": "menu:status"},
            ],
            [
                {"text": "🆔 我的信息", "callback_data": "menu:whoami"},
                {"text": "❓ 帮助说明", "callback_data": "menu:home"},
            ],
        ]
    else:
        rows = [
            [
                {"text": "📂 项目列表", "callback_data": "menu:proj"},
                {"text": "💬 选择会话", "callback_data": "menu:resume"},
            ],
            [
                {"text": "➕ 新建会话", "callback_data": "menu:new"},
                {"text": "📜 会话历史", "callback_data": "menu:last"},
            ],
            [
                {"text": "📊 当前状态", "callback_data": "menu:status"},
                {"text": "📝 Git 变更", "callback_data": "menu:diff"},
            ],
            [
                {"text": "🤖 模型设置", "callback_data": "menu:model"},
                {"text": "📈 配额用量", "callback_data": "menu:usage"},
            ],
            [
                {"text": "🧰 环境信息", "callback_data": "env:skills"},
                {"text": "🆔 我的信息", "callback_data": "menu:whoami"},
            ],
            [
                {"text": "📥 下载文件", "callback_data": "menu:send"},
                {"text": "⚠️ 高危操作", "callback_data": "menu:manage"},
            ],
        ]
    return {"inline_keyboard": rows}


def build_manage_keyboard() -> dict[str, Any]:
    """二级高危操作菜单（防误触：停止执行、解除绑定、清空记录）。"""
    return {
        "inline_keyboard": [
            [
                {"text": "⏹ 停止执行", "callback_data": "menu:stop"},
                {"text": "🔓 解除绑定", "callback_data": "menu:unbind"},
            ],
            [
                {"text": "🧹 清空记录", "callback_data": "menu:clear"},
                {"text": "« 返回主菜单", "callback_data": "menu:home"},
            ],
        ]
    }


def build_env_keyboard() -> dict[str, Any]:
    """环境只读信息面板（Skills / MCP / Agents）。"""
    return {
        "inline_keyboard": [
            [
                {"text": "🧩 Skills", "callback_data": "env:skills"},
                {"text": "🔌 MCP", "callback_data": "env:mcp"},
                {"text": "🤖 Agents", "callback_data": "env:agents"},
            ],
            [{"text": "« 返回主菜单", "callback_data": "menu:home"}],
        ]
    }


def build_model_home_keyboard(sandbox: bool = False) -> dict[str, Any]:
    """模型、思考强度、执行模式与沙箱设置面板。"""
    sb_label = "📦 沙箱：开" if sandbox else "📦 沙箱：关"
    return {
        "inline_keyboard": [
            [
                {"text": "🤖 切换模型", "callback_data": "cfg:list:model"},
                {"text": "🧠 思考强度", "callback_data": "cfg:list:thought_level"},
            ],
            [
                {"text": "🛡 执行模式", "callback_data": "cfg:list:mode"},
                {"text": sb_label, "callback_data": "cfg:toggle:sandbox"},
            ],
            [{"text": "« 返回主菜单", "callback_data": "menu:home"}],
        ]
    }


def build_config_options_keyboard(
    config_id: str,
    options: list[dict[str, str]],
    current_val: str,
) -> dict[str, Any]:
    """根据 ACP configOptions 生成选择按钮列表。"""
    rows: list[list[dict[str, str]]] = []
    row: list[dict[str, str]] = []
    cols = 2 if config_id in ("thought_level", "mode") else 1
    for opt in options:
        val = str(opt.get("value") or "")
        name = str(opt.get("name") or val)
        if not val:
            continue
        mark = "✅ " if val == current_val else ""
        cb = f"cfg:set:{config_id}:{val}"
        if len(cb.encode("utf-8")) > 64:
            continue
        row.append({"text": f"{mark}{name}"[:48], "callback_data": cb})
        if len(row) >= cols:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "« 返回模型设置", "callback_data": "menu:model"}])
    return {"inline_keyboard": rows}


def build_report_keyboard() -> dict[str, Any]:
    return {"inline_keyboard": [
        [{"text": label, "callback_data": f"rep:{kind}"}
         for label, kind in (("配额", "usage"), ("Credits", "credits"), ("上下文", "context"))],
        *back_to_menu_kb()["inline_keyboard"],
    ]}
