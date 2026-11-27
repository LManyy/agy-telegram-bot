"""常用状态、帮助、历史选择等纯文本/面板视图格式化。"""

from __future__ import annotations

from typing import Any

from ..agy_ro import load_agy_settings, parse_pc_default_model
from ..topic_store import TopicBinding
from .keyboards import back_to_menu_kb, build_manage_keyboard, build_model_home_keyboard


def format_whoami(user_id: int | None, chat_id: int, thread_id: int | None) -> str:
    return (
        f"**user_id**：`{user_id}`\n"
        f"**chat_id**：`{chat_id}`\n"
        f"**topic_id**：`{thread_id if thread_id is not None else '（无 / 主会话）'}`"
    )


def help_text(command_only: bool = False) -> str:
    if command_only:
        return "\n".join(
            [
                "### agy-telegram-bot（仅命令交互模式）",
                "",
                "- `/proj` — `[-a] [关键字]` 查看本地项目与会话列表",
                "- `/status` — 查看当前群组运行模式",
                "- `/whoami` — 查看当前账号与会话标识（`user_id` / `chat_id` / `topic_id`）",
            ]
        )
    return "\n".join(
        [
            "### agy-telegram-bot 使用说明",
            "",
            "> 💡 点击消息底部的 **📋 主菜单** 可打开交互面板，也可直接发送以下斜杠命令：",
            "",
            "- `/proj` — `[-a] [关键字]` 浏览本地项目列表并通过按钮绑定",
            "- `/bind` — `<项目名>` 将当前 Topic 绑定至指定项目（需附带项目名称）",
            "- `/resume` — 浏览并恢复当前项目的历史会话",
            "- `/new` — `[会话名称]` 创建新会话（也可从菜单进入后直接输入名称）",
            "- `/cancel` — 取消当前「新建会话」输入状态（仅在等待输入名称时有效）",
            "- `/btw` — `<问题>` 并发旁路提问（需附带问题内容，不写入主会话历史）",
            "- `/last`（`/history`）— 查看当前会话最近 1～5 条历史问答",
            "- `/diff` — 查看当前绑定项目的 Git 变更摘要",
            "- `/send` — `<路径或文件名>` 直接下载当前项目内的文件（不经过 AI）",
            "- `/skills` · `/mcp` · `/agents` — 查看当前环境可用的 Skills / MCP / Agents",
            "- `/title` — `<新标题>` 修改当前会话显示标题（需附带标题内容）",
            "- `/cid` — 获取当前会话 ID 及跨 Topic 读取指引",
            "- `/compact` · `/rewind` — 压缩当前会话上下文或回退至上一轮",
            "- `/status` — 查看当前项目绑定与会话运行状态",
            "- `/model` · `/usage` — 调整模型/模式/沙箱配置，或查询配额、Credits 与上下文用量",
            "- `/whoami` — 查看当前 `user_id` / `chat_id` / `topic_id`",
            "- `/menu` · `/help` — 打开控制面板或查看使用说明",
            "- `/stop` · `/unbind` · `/clear` — 已收纳至「⚠️ 高危操作」二级菜单",
        ]
    )


def build_manage_view() -> tuple[str, dict[str, Any]]:
    text = (
        "⚠️ **高危操作**\n"
        "> 为防止误触，以下操作已统一收纳至高危二级菜单：\n\n"
        "- **⏹ 停止执行**：立即中断当前正在运行的任务\n"
        "- **🔓 解除绑定**：解除本 Topic 的项目与会话绑定\n"
        "- **🧹 清空记录**：清理本 Topic 的历史聊天记录（保留项目与会话绑定）"
    )
    return text, build_manage_keyboard()


def build_status_view(
    *,
    command_only: bool,
    binding: TopicBinding | None,
    busy: bool = False,
    session_title: str = "",
) -> tuple[str, dict[str, Any]]:
    if command_only:
        return (
            "当前群组已配置为**仅命令交互模式**（不可绑定项目或发起对话），可通过 `/proj` 查看本地项目与会话列表。",
            back_to_menu_kb(),
        )
    if binding is None:
        return (
            "当前尚未绑定项目，请通过「📂 项目列表」选择并绑定。",
            {
                "inline_keyboard": [
                    [{"text": "📂 项目列表", "callback_data": "menu:proj"}],
                    [{"text": "« 返回主菜单", "callback_data": "menu:home"}],
                ]
            },
        )
    state = "🟡 执行中" if busy else "🟢 空闲"
    sess_desc = session_title or binding.session_title or binding.conversation_id or "（尚未选择会话）"
    extra = []
    if binding.model:
        extra.append(f"**模型**：`{binding.model}`")
    if binding.effort:
        extra.append(f"**思考强度**：`{binding.effort}`")
    if binding.mode:
        extra.append(f"**执行模式**：`{binding.mode}`")
    lines = [
        f"**项目**：`{binding.project_name}`",
        f"**目录**：`{binding.project_path}`",
        f"**会话**：`{sess_desc}`",
        *extra,
        f"**状态**：{state}",
    ]
    inline_kb = {
        "inline_keyboard": [
            [
                {"text": "💬 切换会话", "callback_data": "rp:0"},
                {"text": "🆔 会话 ID", "callback_data": "menu:cid"},
            ],
            [
                {"text": "⚠️ 高危操作", "callback_data": "menu:manage"},
                {"text": "« 返回主菜单", "callback_data": "menu:home"},
            ],
        ]
    }
    return "\n".join(lines), inline_kb


def build_model_text(binding: TopicBinding | None = None) -> str:
    if binding is None:
        return "🤖 **模型与模式设置**\n当前尚未绑定项目，请先通过「📂 项目列表」绑定后再调整会话配置。"
    pc_model, pc_effort = parse_pc_default_model(str(load_agy_settings().get("model") or ""))
    model = binding.model or (f"默认（{pc_model}）" if pc_model else "默认（ACP）")
    effort = binding.effort or (f"默认（{pc_effort}）" if pc_effort else "默认（high）")
    mode = binding.mode or "auto"
    sb = "开启（`--sandbox`）" if binding.sandbox else "关闭"
    return (
        "🤖 **模型与模式设置**\n"
        f"- **模型**：`{model}`\n"
        f"- **思考强度**：`{effort}`\n"
        f"- **执行模式**：`{mode}`\n"
        f"- **终端沙箱**：{sb}\n\n"
        "> 💡 `auto` 模式会自动放行安全的读写与常规命令，仅不可逆操作需要授权确认；终端沙箱开关可直接在本面板切换。"
    )


def build_model_view(binding: TopicBinding | None = None) -> tuple[str, dict[str, Any]]:
    text = build_model_text(binding)
    kb = build_model_home_keyboard(sandbox=bool(binding and binding.sandbox)) if binding is not None else back_to_menu_kb()
    return text, kb


def build_usage_text() -> str:
    return "⏳ 正在查询..."


def build_history_picker(binding: TopicBinding | None, session_title: str = "") -> tuple[str, dict[str, Any]]:
    if binding is None:
        return "当前未绑定项目，请先点击 `📂 项目列表` 绑定。", back_to_menu_kb()
    if not binding.conversation_id:
        return "当前尚未选择会话，请先点击 `💬 选择会话` 或 `➕ 新建会话`。", back_to_menu_kb()
    disp = session_title or binding.session_title or binding.conversation_id[:8]
    text = f"📜 请选择要查看的会话历史条数（按时间正序逐条发送，当前会话：`{disp}`）："
    kb = {
        "inline_keyboard": [
            [{"text": f"{n} 条", "callback_data": f"hist:{n}"} for n in range(1, 6)],
            [{"text": "« 返回主菜单", "callback_data": "menu:home"}],
        ]
    }
    return text, kb
