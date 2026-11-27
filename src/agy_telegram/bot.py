"""Telegram 更新路由、常驻按钮、交互式会话选择与 agy 流式执行。"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .agy_ro import (
    DB_PATH,
    PROJECTS_DIR,
    conversation_exists,
    format_projects_text,
    get_conversation_title,
    get_last_qa,
    get_recent_qa,
    list_bindable_projects,
    list_project_conversations,
    load_agy_settings,
    load_allow_rules,
    parse_pc_default_model,
    resolve_bind_target,
)
from .acp_client import AcpManager
from .agy_runner import RunnerManager
from .auto_delete import AutoDeleteManager, TopicMessageTracker
from .commands.btw import run_btw_question
from .commands.diff import run_git_diff_raw, run_git_diff_summary
from .commands.extras import list_agents_summary, list_mcp_summary, list_skills_summary
from .commands.send_file import lookup_project_files, safe_read_project_file
from .commands.session_ops import rename_topic_session, run_compact_via_acp, run_pty_session_command
from .reports.pty_runner import PersistentTuiSession, run_agy_tui_report
from .reports import quota_parser

_ORIG_RUN_AGY_TUI_REPORT = run_agy_tui_report
from .commands.proj import build_proj_view
from .commands.resume import build_resume_prompt
from .config import BotConfig
from .formatter import format_status_footer
from .logger import get_logger
from .media import (
    MAX_TG_FILE_BYTES, extract_attachment_from_message as _extract_attachment_from_message,
    extract_voice_from_message, transcribe_audio_with_agy, find_safe_local_images,
)
from .permissions import (
    _PendingPermission,
    _is_project_rw_permission,
    build_permission_prompt as _build_permission_prompt,
    is_settings_allowed_permission,
    pick_allow_option as _pick_allow_option,
)
from .tg_client import StreamMessageWriter, TelegramClient, sanitize_tg_error
from .topic_store import TopicBinding, TopicStore, make_topic_key
from .ui.keyboards import (
    back_to_menu_kb,
    build_config_options_keyboard,
    build_env_keyboard,
    build_menu_entry_keyboard,
    build_menu_keyboard,
    build_report_keyboard,
)
from .ui.pagination import PageCache, paginate_text
from .ui.views import (
    build_history_picker,
    build_manage_view,
    build_model_text,
    build_model_view,
    build_status_view as render_status_view,
    build_usage_text,
    format_whoami,
    help_text,
)

logger = get_logger(__name__)

BUTTON_TO_CMD = {
    "📂 项目列表": "/proj",
    "💬 选择会话": "/resume",
    "📊 当前状态": "/status",
    "➕ 新建会话": "/new",
    "⏹ 停止执行": "/stop",
    "📜 上条记录": "/last",
    "🆔 我的信息": "/whoami",
    "❓ 帮助": "/help",
}

DEFAULT_REPLY_KEYBOARD: dict[str, Any] = {
    "keyboard": [
        [{"text": "📂 项目列表"}, {"text": "💬 选择会话"}, {"text": "📊 当前状态"}],
        [{"text": "➕ 新建会话"}, {"text": "📜 上条记录"}, {"text": "⏹ 停止执行"}],
        [{"text": "🆔 我的信息"}, {"text": "❓ 帮助"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

COMMAND_ONLY_REPLY_KEYBOARD: dict[str, Any] = {
    "keyboard": [
        [{"text": "📂 项目列表"}, {"text": "📊 当前状态"}, {"text": "🆔 我的信息"}],
        [{"text": "❓ 帮助"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

NEW_SESSION_FORCE_PROMPT = "请输入新会话名称（直接回复本消息即可创建）："
PAGE_SIZE = 6


@dataclass(frozen=True)
class BotReply:
    chat_id: int
    thread_id: int | None
    text: str
    reply_markup: dict[str, Any] | None = None
    track_command_delete: bool = True


def _strip_bot_mention(cmd: str) -> str:
    return cmd.split("@", 1)[0].lower()


def is_command_message(msg: dict[str, Any]) -> bool:
    """判断一条入站消息是否属于与 Bot 的命令/按钮交互（非正常 AI 对话正文）。"""
    text = msg.get("text")
    if not isinstance(text, str) or not text.strip():
        return False
    stripped = text.strip()
    if stripped.startswith("/") or stripped in BUTTON_TO_CMD:
        return True
    reply_to = msg.get("reply_to_message")
    if (
        isinstance(reply_to, dict)
        and isinstance(reply_to.get("text"), str)
        and NEW_SESSION_FORCE_PROMPT in reply_to["text"]
    ):
        return True
    return False


class BotRouter:
    def __init__(
        self,
        config: BotConfig,
        store: TopicStore,
        runner_manager: RunnerManager | None = None,
        projects_dir: Path = PROJECTS_DIR,
        db_path: Path = DB_PATH,
        on_command_sent: Callable[[int, int, int | float], None] | None = None,
        acp_manager: AcpManager | None = None,
        topic_tracker: TopicMessageTracker | None = None,
        auto_delete: AutoDeleteManager | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runner_manager = runner_manager or RunnerManager()
        self.acp_manager = acp_manager
        self.topic_tracker = topic_tracker
        self.auto_delete = auto_delete
        self.projects_dir = projects_dir
        self.db_path = db_path
        self.on_command_sent = on_command_sent
        self._workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()
        self._pending_perms: dict[str, _PendingPermission] = {}
        self._perm_lock = threading.Lock()
        self._auto_approve_topics: dict[str, str] = {}
        self._awaiting_new_session: set[str] = set()
        self._busy_stashed: dict[str, dict[str, Any]] = {}
        self._queued_prompts: dict[str, list[dict[str, Any]]] = {}
        self._send_file_tokens: dict[str, tuple[str, Path]] = {}
        self._queue_lock = threading.Lock()
        self._active_topics: set[str] = set()
        self._topic_cancellations: dict[str, threading.Event] = {}
        self._active_lock = threading.Lock()
        self._closing = False
        self._report_tui = PersistentTuiSession(agy_bin="agy", cwd="/tmp" if os.path.isdir("/tmp") else ".")
        cache_path = self.config.state_file.parent / "pages_cache.json" if isinstance(self.config.state_file, Path) else None
        self._page_cache = PageCache(cache_path)

    def _clear_topic_queue(self, topic_key: str) -> None:
        with self._queue_lock:
            self._queued_prompts.pop(topic_key, None)
            stale = [tok for tok, item in self._busy_stashed.items() if item.get("topic_key") == topic_key]
            for tok in stale:
                self._busy_stashed.pop(tok, None)

    def close(self) -> None:
        """停机收尾：停止新任务派发、清空排队、唤醒挂起权限等待并释放后台资源。"""
        self._closing = True
        with self._queue_lock:
            self._queued_prompts.clear()
            self._busy_stashed.clear()
            self._send_file_tokens.clear()
        with self._perm_lock:
            items = list(self._pending_perms.values())
            self._pending_perms.clear()
        for item in items:
            item.decision = "deny"
            item.selected_outcome = {"outcome": {"outcome": "cancelled"}}
            item.event.set()
        self._report_tui.close()

    def _cancel_pending_perms(self, topic_key: str) -> None:
        with self._perm_lock:
            matched = [k for k, v in self._pending_perms.items() if v.topic_key == topic_key]
            items = [self._pending_perms.pop(k) for k in matched]
        for item in items:
            item.decision = "deny"
            item.selected_outcome = {"outcome": {"outcome": "cancelled"}}
            item.event.set()

    def _cancel_topic_preprocessing(self, topic_key: str) -> bool:
        with self._active_lock:
            cancelled = self._topic_cancellations.get(topic_key)
            if cancelled is not None:
                cancelled.set()
            return topic_key in self._active_topics

    def _reset_topic_runtime(self, topic_key: str) -> None:
        self._cancel_topic_preprocessing(topic_key)
        self._clear_topic_queue(topic_key)
        self._cancel_pending_perms(topic_key)
        with self._perm_lock:
            self._auto_approve_topics.pop(topic_key, None)
        self._awaiting_new_session.discard(topic_key)
        self.runner_manager.reset_topic(topic_key)
        if self.acp_manager is not None:
            self.acp_manager.reset_topic(topic_key)

    def _unbind_topic(self, chat_id: int, thread_id: int | None) -> str:
        self._reset_topic_runtime(make_topic_key(chat_id, thread_id))
        removed = self.store.unbind(chat_id, thread_id)
        return "已解除当前 Topic/会话的项目绑定。" if removed else "当前 Topic/会话尚未绑定任何项目。"

    def wait_workers(self, timeout: float = 4.0) -> None:
        """等待正在收尾的后台发送线程完成最终消息推送。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._workers_lock:
            threads = list(self._workers)
        for t in threads:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            t.join(timeout=rem)

    @staticmethod
    def build_menu_entry_keyboard() -> dict[str, Any]:
        """默认附着在消息下方的紧凑单按钮主菜单入口（不占空间）。"""
        return build_menu_entry_keyboard()

    def _default_keyboard(self, chat_id: int, thread_id: int | None = None) -> dict[str, Any]:
        return build_menu_entry_keyboard()

    def build_menu_keyboard(self, chat_id: int, thread_id: int | None = None) -> dict[str, Any]:
        """生成主菜单内联按钮。"""
        return build_menu_keyboard(self.config.is_command_only_chat(chat_id, thread_id))

    def _build_menu_view(self, chat_id: int, thread_id: int | None = None) -> tuple[str, dict[str, Any]]:
        """生成 BotFather 风格的内联控制面板（不产生引用消息）。"""
        return self._help_text(chat_id, thread_id), self.build_menu_keyboard(chat_id, thread_id)

    @staticmethod
    def _back_to_menu_kb() -> dict[str, Any]:
        return back_to_menu_kb()

    def _build_status_view(self, chat_id: int, thread_id: int | None = None) -> tuple[str, dict[str, Any]]:
        command_only = self.config.is_command_only_chat(chat_id, thread_id)
        binding = self.store.get(chat_id, thread_id)
        busy = False
        real_title = ""
        if not command_only and binding is not None:
            topic_key = make_topic_key(chat_id, thread_id)
            runner = self.runner_manager.get_runner(topic_key, binding.project_id, binding.project_path)
            acp_busy = (
                self.acp_manager.get_runner(
                    topic_key, binding.project_path, binding.project_id, sandbox=bool(binding.sandbox)
                ).is_busy
                if self.acp_manager is not None
                else False
            )
            busy = runner.is_busy or acp_busy
            if binding.conversation_id:
                real_title = get_conversation_title(binding.conversation_id, db_path=self.db_path)
        return render_status_view(command_only=command_only, binding=binding, busy=busy, session_title=real_title)

    @staticmethod
    def _build_model_text() -> str:
        return build_model_text()

    @staticmethod
    def _build_usage_text() -> str:
        return build_usage_text()

    def _build_history_picker(self, chat_id: int, thread_id: int | None = None) -> tuple[str, dict[str, Any]]:
        binding = self.store.get(chat_id, thread_id)
        real_title = (
            get_conversation_title(binding.conversation_id, db_path=self.db_path)
            if binding is not None and binding.conversation_id
            else ""
        )
        return build_history_picker(binding, session_title=real_title)

    def _clear_topic_messages(
        self,
        chat_id: int,
        thread_id: int | None,
        client: TelegramClient | None,
        keep_message_id: int | None = None,
    ) -> int:
        deleted_count = 0
        if self.topic_tracker is not None and client is not None:
            tracker = self.topic_tracker
            key = tracker._key(chat_id, thread_id)
            with tracker._lock:
                mids = list(tracker._topics.get(key, []))
            if keep_message_id is not None:
                mids = [m for m in mids if m != keep_message_id]
            for mid in reversed(mids):
                try:
                    if client.delete_message(chat_id, mid):
                        with tracker._lock:
                            tracked = tracker._topics.get(key, [])
                            if mid in tracked:
                                tracked.remove(mid)
                                if not tracked:
                                    tracker._topics.pop(key, None)
                                tracker._save_locked()
                        if self.auto_delete is not None:
                            self.auto_delete.untrack_many(chat_id, [mid])
                        deleted_count += 1
                except Exception:
                    pass
        return deleted_count

    def handle_update(
        self,
        update: dict[str, Any],
        client: TelegramClient | None = None,
        spawn_worker: Callable[[Callable[[], None]], None] | None = None,
    ) -> BotReply | None:
        """处理单条 Telegram update（message 或 callback_query）。"""
        cb = update.get("callback_query")
        if isinstance(cb, dict):
            return self._handle_callback(cb, client=client, spawn_worker=spawn_worker)

        msg = update.get("message")
        if not isinstance(msg, dict):
            return None

        attachment_info = _extract_attachment_from_message(msg)
        voice_info = extract_voice_from_message(msg)
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip():
            caption = msg.get("caption")
            text = caption if isinstance(caption, str) else ""
        if not text.strip() and attachment_info is None and voice_info is None:
            return None

        chat = msg.get("chat") or {}
        user = msg.get("from") or {}
        chat_id = chat.get("id")
        user_id = user.get("id")
        thread_id = msg.get("message_thread_id")

        if not isinstance(chat_id, int):
            return None

        stripped = text.strip()
        stripped = BUTTON_TO_CMD.get(stripped, stripped)
        cmd = _strip_bot_mention(stripped.split()[0]) if stripped.startswith("/") else ""

        if not self.config.allow_user_ids and cmd == "/whoami":
            return BotReply(chat_id, thread_id, self._format_whoami(user_id, chat_id, thread_id))

        if not self.config.is_authorized(user_id, chat_id):
            logger.warning("拦截未授权消息: user_id=%s chat_id=%s:%s", user_id, chat_id, thread_id)
            return None

        logger.info(
            "收到消息: chat=%s:%s user=%s cmd=%s len=%d has_attach=%s",
            chat_id,
            thread_id if thread_id is not None else 0,
            user_id,
            cmd or "-",
            len(stripped),
            attachment_info is not None,
        )
        kb = self._default_keyboard(chat_id, thread_id)

        if cmd in ("/start", "/help", "/menu"):
            menu_text, menu_kb = self._build_menu_view(chat_id, thread_id)
            return BotReply(chat_id, thread_id, menu_text, reply_markup=menu_kb)
        if cmd == "/model":
            m_text, m_kb = build_model_view(self.store.get(chat_id, thread_id))
            return BotReply(chat_id, thread_id, m_text, reply_markup=m_kb)
        if cmd == "/usage":
            return self._start_report(chat_id, thread_id, "usage", client, spawn_worker)
        if cmd == "/diff":
            d_text, d_kb = self._build_diff_view(chat_id, thread_id)
            return BotReply(chat_id, thread_id, d_text, reply_markup=d_kb)
        if cmd == "/send":
            query = stripped.split(maxsplit=1)[1].strip() if " " in stripped else ""
            return self._handle_send_file(chat_id, thread_id, query, client, kb)
        if cmd in ("/skills", "/mcp", "/agents"):
            e_text, e_kb = self._build_env_view(chat_id, thread_id, cmd.lstrip("/"))
            return BotReply(chat_id, thread_id, e_text, reply_markup=e_kb)
        if cmd == "/whoami":
            return BotReply(chat_id, thread_id, self._format_whoami(user_id, chat_id, thread_id), reply_markup=kb)
        if cmd == "/proj":
            raw_args = stripped.split()[1:]
            show_all = any(a in ("-a", "--all") for a in raw_args)
            keywords = [a for a in raw_args if a not in ("-a", "--all")]
            keyword = keywords[0] if keywords else ""
            proj_text, inline_kb = self._build_proj_view(chat_id, thread_id=thread_id, keyword=keyword, show_all=show_all)
            return BotReply(chat_id, thread_id, proj_text, reply_markup=inline_kb)

        if self.config.is_command_only_chat(chat_id, thread_id):
            if cmd == "/status":
                return BotReply(
                    chat_id,
                    thread_id,
                    "**当前群组模式**：仅命令交互（暂不支持绑定项目或发起会话）。",
                    reply_markup=kb,
                )
            return BotReply(
                chat_id,
                thread_id,
                "当前群组已配置为仅命令交互模式（`commandOnlyChatIds`），暂不支持绑定项目或发起会话。",
                reply_markup=kb,
            )

        topic_key = make_topic_key(chat_id, thread_id)
        if cmd == "/cancel" and topic_key in self._awaiting_new_session:
            self._awaiting_new_session.discard(topic_key)
            return BotReply(chat_id, thread_id, "已取消新建会话。", reply_markup=kb)

        if cmd:
            self._awaiting_new_session.discard(topic_key)

        # 检查是否处于“等待直接输入新会话名”状态，或兼容旧 ForceReply 引用回复
        reply_to = msg.get("reply_to_message")
        is_reply_prompt = (
            isinstance(reply_to, dict)
            and isinstance(reply_to.get("text"), str)
            and NEW_SESSION_FORCE_PROMPT in reply_to["text"]
        )
        if not cmd and (topic_key in self._awaiting_new_session or is_reply_prompt):
            self._awaiting_new_session.discard(topic_key)
            binding = self.store.get(chat_id, thread_id)
            if binding is None:
                return BotReply(chat_id, thread_id, "当前未绑定项目，请先 `/proj` 选择绑定。", reply_markup=kb)
            return self._start_new_named_session(
                chat_id, thread_id, binding, stripped, client=client, spawn_worker=spawn_worker
            )

        if cmd == "/bind":
            query = stripped.split(maxsplit=1)[1].strip() if " " in stripped else ""
            return BotReply(chat_id, thread_id, self._handle_bind(chat_id, thread_id, query), reply_markup=kb)

        if cmd == "/unbind":
            reply = self._unbind_topic(chat_id, thread_id)
            return BotReply(chat_id, thread_id, reply, reply_markup=kb)

        if cmd == "/clear":
            self._cancel_pending_perms(make_topic_key(chat_id, thread_id))
            deleted_count = self._clear_topic_messages(chat_id, thread_id, client)
            return BotReply(
                chat_id,
                thread_id,
                f"🧹 已清理本 Topic 历史聊天记录（共 {deleted_count} 条；项目与会话绑定保留）。",
                reply_markup=kb,
            )

        if cmd == "/status":
            status_text, inline_kb = self._build_status_view(chat_id, thread_id)
            return BotReply(chat_id, thread_id, status_text, reply_markup=inline_kb)

        if cmd == "/resume":
            binding = self.store.get(chat_id, thread_id)
            if binding is None:
                return BotReply(chat_id, thread_id, "当前未绑定项目，请先点击 `📂 项目列表` 选择并绑定项目。", reply_markup=kb)
            msg_text, inline_kb = self._build_resume_prompt(chat_id, thread_id, binding, page=0)
            return BotReply(chat_id, thread_id, msg_text, reply_markup=inline_kb)

        if cmd == "/new":
            binding = self.store.get(chat_id, thread_id)
            if binding is None:
                return BotReply(chat_id, thread_id, "当前未绑定项目，请先点击 `📂 项目列表` 选择并绑定项目。", reply_markup=kb)
            topic_key = make_topic_key(chat_id, thread_id)
            runner = self.runner_manager.get_runner(topic_key, binding.project_id, binding.project_path)
            acp_runner = (
                self.acp_manager.get_runner(
                    topic_key, binding.project_path, binding.project_id, sandbox=bool(binding.sandbox)
                )
                if self.acp_manager is not None
                else None
            )
            if runner.is_busy or (acp_runner is not None and acp_runner.is_busy):
                return BotReply(chat_id, thread_id, "当前会话正在执行中，请先停止执行后再新建会话。", reply_markup=kb)
            title = stripped.split(maxsplit=1)[1].strip() if " " in stripped else ""
            if not title:
                self._awaiting_new_session.add(make_topic_key(chat_id, thread_id))
                return BotReply(
                    chat_id,
                    thread_id,
                    "请输入新会话名称（直接发送即可创建，发送 `/cancel` 可取消）：",
                    reply_markup=kb,
                )
            return self._start_new_named_session(
                chat_id, thread_id, binding, title, client=client, spawn_worker=spawn_worker
            )

        if cmd == "/stop":
            topic_key = make_topic_key(chat_id, thread_id)
            preprocessing = self._cancel_topic_preprocessing(topic_key)
            self._clear_topic_queue(topic_key)
            self._cancel_pending_perms(topic_key)
            stopped = self.runner_manager.cancel_topic(topic_key) or preprocessing
            if self.acp_manager is not None:
                stopped = self.acp_manager.cancel_topic(topic_key) or stopped
            if stopped:
                return BotReply(
                    chat_id,
                    thread_id,
                    "⏹ 已停止执行。",
                    reply_markup=kb,
                    track_command_delete=False,
                )
            return BotReply(chat_id, thread_id, "当前暂无运行中的任务。", reply_markup=kb)

        if cmd in ("/last", "/history"):
            hist_text, hist_kb = self._build_history_picker(chat_id, thread_id)
            return BotReply(chat_id, thread_id, hist_text, reply_markup=hist_kb)

        if cmd == "/btw":
            question = stripped.split(maxsplit=1)[1].strip() if " " in stripped else ""
            if not question:
                return BotReply(chat_id, thread_id, "请在 `/btw` 后输入旁路问题（不会写入主会话历史）。", reply_markup=kb)
            binding_btw = self.store.get(chat_id, thread_id)
            if binding_btw is None:
                return BotReply(chat_id, thread_id, "当前 Topic 尚未绑定项目，请先 `/proj` 绑定。", reply_markup=kb)
            return self._start_btw(chat_id, thread_id, binding_btw, question, client, spawn_worker, kb)

        if cmd == "/title":
            new_title = stripped.split(maxsplit=1)[1].strip() if " " in stripped else ""
            _, title_msg = rename_topic_session(self.store, chat_id, thread_id, new_title)
            return BotReply(chat_id, thread_id, title_msg, reply_markup=kb)

        if cmd in ("/compact", "/rewind"):
            return self._handle_session_op_cmd(chat_id, thread_id, cmd, client, spawn_worker, kb)

        if cmd == "/cid":
            cid_text, cid_kb = self._build_cid_view(chat_id, thread_id)
            return BotReply(chat_id, thread_id, cid_text, reply_markup=cid_kb)

        binding = self.store.get(chat_id, thread_id)
        if binding is None:
            proj_text, inline_kb = self._build_proj_view(chat_id, thread_id=thread_id, keyword="", show_all=False)
            return BotReply(
                chat_id,
                thread_id,
                f"当前 Topic 尚未绑定项目，请点击下方按钮直接绑定：\n\n{proj_text}",
                reply_markup=inline_kb,
                track_command_delete=False,
            )

        if not binding.conversation_id:
            msg_text, inline_kb = self._build_resume_prompt(
                chat_id,
                thread_id,
                binding,
                page=0,
                prefix="当前无会话，请选择已有会话或新建会话：",
            )
            return BotReply(
                chat_id,
                thread_id,
                msg_text,
                reply_markup=inline_kb,
                track_command_delete=False,
            )

        if conversation_exists(
            binding.conversation_id,
            db_path=self.db_path,
            project_id=binding.project_id,
        ) is False:
            old_desc = binding.session_title or binding.conversation_id[:8]
            updated = self._invalidate_deleted_session(chat_id, thread_id, binding)
            msg_text, inline_kb = self._build_resume_prompt(
                chat_id,
                thread_id,
                updated,
                page=0,
                prefix=(
                    f"⚠️ 当前绑定的会话 `{old_desc}` 已在本地删除，已自动解除会话关联。\n"
                    "本次消息已拒绝发送，请重新选择已有会话或新建会话："
                ),
            )
            return BotReply(
                chat_id,
                thread_id,
                msg_text,
                reply_markup=inline_kb,
                track_command_delete=False,
            )

        topic_key = make_topic_key(chat_id, thread_id)
        acquired = False
        if not self._is_topic_busy(topic_key, binding):
            if client is None:
                return BotReply(chat_id, thread_id, f"[{binding.project_name}] 已接收消息（测试模式，未连接消息客户端）。", reply_markup=kb)
            acquired = self._try_acquire_topic(topic_key)
        if not acquired:
            if client is None:
                return BotReply(
                    chat_id,
                    thread_id,
                    "当前项目正在执行上一条消息，请等待完成或点击 `⏹ 停止执行`。",
                    reply_markup=kb,
                    track_command_delete=False,
                )
            q_token = secrets.token_hex(4)
            with self._queue_lock:
                while len(self._busy_stashed) >= 100:
                    oldest_tok = next(iter(self._busy_stashed))
                    self._busy_stashed.pop(oldest_tok, None)
                self._busy_stashed[q_token] = {
                    "topic_key": topic_key,
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "stripped": stripped,
                    "voice_info": voice_info,
                    "attachment_info": attachment_info,
                    "kb": kb,
                }
            q_kb = {
                "inline_keyboard": [
                    [
                        {"text": "⚡ 中断并发送", "callback_data": f"q:interrupt:{q_token}"},
                        {"text": "🕒 完成后发送", "callback_data": f"q:enqueue:{q_token}"},
                    ],
                    [{"text": "取消", "callback_data": f"q:cancel:{q_token}"}],
                ]
            }
            return BotReply(
                chat_id,
                thread_id,
                "⏳ 当前任务正在执行中，要如何处理这条新消息？",
                reply_markup=q_kb,
                track_command_delete=False,
            )

        payload = {
            "topic_key": topic_key,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "stripped": stripped,
            "voice_info": voice_info,
            "attachment_info": attachment_info,
            "kb": kb,
        }
        self._dispatch_chat_prompt(payload, client=client, spawn_worker=spawn_worker, already_acquired=True)
        return None

    def _try_acquire_topic(self, topic_key: str) -> bool:
        with self._active_lock:
            if self._closing or topic_key in self._active_topics:
                return False
            self._active_topics.add(topic_key)
            self._topic_cancellations[topic_key] = threading.Event()
            return True

    def _release_topic(self, topic_key: str) -> None:
        with self._active_lock:
            self._active_topics.discard(topic_key)
            self._topic_cancellations.pop(topic_key, None)

    def _is_topic_busy(self, topic_key: str, binding: TopicBinding | None) -> bool:
        with self._active_lock:
            if topic_key in self._active_topics:
                return True
        if binding is None:
            return False
        runner = self.runner_manager.get_runner(topic_key, binding.project_id, binding.project_path)
        if runner.is_busy:
            return True
        if self.acp_manager is not None:
            acp_runner = self.acp_manager.get_runner(
                topic_key, binding.project_path, binding.project_id, sandbox=bool(binding.sandbox)
            )
            if acp_runner.is_busy:
                return True
        return False

    def _build_env_view(self, chat_id: int, thread_id: int | None, tab: str) -> tuple[str, dict[str, Any]]:
        binding = self.store.get(chat_id, thread_id)
        project_path = binding.project_path if binding is not None else ""
        norm = tab if tab in ("skills", "mcp", "agents") else "skills"
        if norm == "mcp":
            body = list_mcp_summary(project_path)
        elif norm == "agents":
            body = list_agents_summary(project_path)
        else:
            body = list_skills_summary(project_path)
        return body, build_env_keyboard()

    def _send_validated_document(
        self,
        chat_id: int,
        thread_id: int | None,
        project_path: str,
        fpath: Path,
        client: TelegramClient,
    ) -> tuple[bool, str]:
        ok, data = safe_read_project_file(project_path, fpath)
        if not ok:
            return False, str(data)
        try:
            rel = fpath.relative_to(Path(os.path.realpath(project_path))).as_posix()
        except ValueError:
            rel = fpath.name
        try:
            client.send_document(
                chat_id,
                fpath.name,
                data,
                caption=f"📥 `{rel}`",
                message_thread_id=thread_id,
            )
            return True, rel
        except Exception as exc:
            return False, f"❌ 发送文件失败：`{sanitize_tg_error(str(exc))}`"

    def _handle_send_file(
        self,
        chat_id: int,
        thread_id: int | None,
        query: str,
        client: TelegramClient | None,
        kb: dict[str, Any],
        message_id: int | None = None,
    ) -> BotReply | None:
        binding = self.store.get(chat_id, thread_id)
        if binding is None or self.config.is_command_only_chat(chat_id, thread_id):
            msg = "当前 Topic 尚未绑定项目，请先 `/proj` 绑定。"
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, msg, reply_markup=self._back_to_menu_kb())
                return None
            return BotReply(chat_id, thread_id, msg, reply_markup=kb)

        res = lookup_project_files(binding.project_path, query)
        if res.status == "single" and res.files:
            fpath = res.files[0]
            if client is None:
                return BotReply(chat_id, thread_id, f"📥 已定位文件 `{fpath.name}`（测试模式，未连接消息客户端）。", reply_markup=kb)
            ok, info = self._send_validated_document(chat_id, thread_id, binding.project_path, fpath, client)
            if ok:
                return None
            return BotReply(chat_id, thread_id, info, reply_markup=kb)

        if res.status == "multiple" and res.files:
            proj_real = Path(os.path.realpath(binding.project_path))
            rows: list[list[dict[str, str]]] = []
            with self._queue_lock:
                for fpath in res.files:
                    while len(self._send_file_tokens) >= 100:
                        oldest = next(iter(self._send_file_tokens))
                        self._send_file_tokens.pop(oldest, None)
                    tok = secrets.token_hex(4)
                    self._send_file_tokens[tok] = (binding.project_path, fpath)
                    try:
                        rel = fpath.relative_to(proj_real).as_posix()
                    except ValueError:
                        rel = fpath.name
                    label = rel if len(rel) <= 44 else "..." + rel[-41:]
                    rows.append([{"text": f"📄 {label}", "callback_data": f"sf:{tok}"}])
            rows.append([{"text": "« 返回主菜单", "callback_data": "menu:home"}])
            picker_kb = {"inline_keyboard": rows}
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, res.message, reply_markup=picker_kb)
                return None
            return BotReply(chat_id, thread_id, res.message, reply_markup=picker_kb)

        out_kb = self._back_to_menu_kb() if isinstance(message_id, int) else kb
        if client is not None and isinstance(message_id, int):
            client.edit_message_text(chat_id, message_id, res.message, reply_markup=out_kb)
            return None
        return BotReply(chat_id, thread_id, res.message, reply_markup=out_kb)

    def _build_cid_view(self, chat_id: int, thread_id: int | None) -> tuple[str, dict[str, Any]]:
        binding = self.store.get(chat_id, thread_id)
        kb = self._back_to_menu_kb()
        if binding is None or self.config.is_command_only_chat(chat_id, thread_id):
            return "当前 Topic 尚未绑定项目，请先 `/proj` 绑定。", kb
        if not binding.conversation_id:
            return "当前 Topic 尚未绑定会话，请先 `/new` 或 `/resume` 选择会话。", kb
        cid = binding.conversation_id
        title = binding.session_title or cid[:8]
        transcript_path = f"~/.gemini/antigravity-cli/brain/{cid}/.system_generated/logs/transcript.jsonl"
        text = (
            f"🆔 **当前会话 ID**\n"
            f"- **项目**：`{binding.project_name}`\n"
            f"- **会话**：`{title}`\n"
            f"- **Session ID**：`{cid}`\n"
            f"- **本地记录**：`{transcript_path}`\n\n"
            "**跨 Topic 使用说明**：\n"
            "1. 点击上方 `Session ID` 即可复制；\n"
            "2. 在另一个 Topic 中直接发送以下指令，即可让新会话读取原会话记录：\n"
            f"> `请读取会话 {cid} 的 transcript.jsonl 记录并继续处理`"
        )
        return text, kb

    def _handle_session_op_cmd(
        self,
        chat_id: int,
        thread_id: int | None,
        cmd: str,
        client: TelegramClient | None,
        spawn_worker: Callable[[Callable[[], None]], None] | None,
        kb: dict[str, Any],
    ) -> BotReply | None:
        binding = self.store.get(chat_id, thread_id)
        if binding is None:
            return BotReply(chat_id, thread_id, "当前 Topic 尚未绑定项目，请先 `/proj` 绑定。", reply_markup=kb)
        if not binding.conversation_id:
            return BotReply(chat_id, thread_id, "当前 Topic 尚未绑定会话，请先 `/new` 或恢复一个会话。", reply_markup=kb)
        topic_key = make_topic_key(chat_id, thread_id)
        if self._is_topic_busy(topic_key, binding) or (client is not None and not self._try_acquire_topic(topic_key)):
            return BotReply(
                chat_id,
                thread_id,
                f"当前任务正在执行中，请等待空闲或停止后再执行 `{cmd}`。",
                reply_markup=kb,
            )
        if client is None:
            return BotReply(chat_id, thread_id, f"`{cmd}` 已接收（测试模式，未连接消息客户端）。", reply_markup=kb)
        sent = client.send_one(chat_id, f"⏳ 正在执行 `{cmd}`...", message_thread_id=thread_id, reply_markup=kb)
        mid = sent.get("message_id") if isinstance(sent, dict) else None

        def _op_worker() -> None:
            try:
                ok, msg_text = run_pty_session_command(binding, cmd)
                if not ok and cmd == "/compact" and self.acp_manager is not None:
                    acp_runner = self.acp_manager.get_runner(
                        topic_key, binding.project_path, binding.project_id, sandbox=bool(binding.sandbox)
                    )
                    _, msg_text = run_compact_via_acp(
                        acp_runner,
                        binding.conversation_id,
                        model=binding.model,
                        effort=binding.effort,
                        mode=binding.mode or "auto",
                    )
                if isinstance(mid, int):
                    client.edit_message_text(chat_id, mid, msg_text, reply_markup=kb)
                else:
                    client.send_message(chat_id, msg_text, message_thread_id=thread_id, reply_markup=kb)
            finally:
                self._release_topic(topic_key)

        try:
            self._dispatch_worker(_op_worker, spawn_worker)
        except Exception:
            self._release_topic(topic_key)
            raise
        return None

    def _dispatch_chat_prompt(
        self,
        payload: dict[str, Any],
        *,
        client: TelegramClient,
        spawn_worker: Callable[[Callable[[], None]], None] | None,
        already_acquired: bool = False,
    ) -> None:
        topic_key = str(payload["topic_key"])
        if self._closing:
            if already_acquired:
                self._release_topic(topic_key)
            return
        if not already_acquired and not self._try_acquire_topic(topic_key):
            with self._queue_lock:
                self._queued_prompts.setdefault(topic_key, []).insert(0, payload)
            return
        with self._active_lock:
            cancellation = self._topic_cancellations[topic_key]
        chat_id = int(payload["chat_id"])
        thread_id = payload["thread_id"]
        stripped = str(payload.get("stripped") or "")
        voice_info = payload.get("voice_info")
        attachment_info = payload.get("attachment_info")
        kb = payload.get("kb") or self._default_keyboard(chat_id, thread_id)

        binding = self.store.get(chat_id, thread_id)
        if binding is None or not binding.conversation_id:
            self._release_topic(topic_key)
            client.send_message(chat_id, "⚠️ 会话绑定已失效，排队消息未发送。", message_thread_id=thread_id, reply_markup=kb)
            return
        if conversation_exists(
            binding.conversation_id,
            db_path=self.db_path,
            project_id=binding.project_id,
        ) is False:
            old_desc = binding.session_title or binding.conversation_id[:8]
            self._invalidate_deleted_session(chat_id, thread_id, binding)
            self._release_topic(topic_key)
            client.send_message(
                chat_id,
                f"⚠️ 当前绑定的会话 `{old_desc}` 已在本地删除，已自动解除会话关联，排队消息未发送。\n请使用 `/resume` 或 `/new` 重新选择会话。",
                message_thread_id=thread_id,
                reply_markup=kb,
            )
            return

        use_acp = self.acp_manager is not None
        acp_runner = (
            self.acp_manager.get_runner(
                topic_key, binding.project_path, binding.project_id, sandbox=bool(binding.sandbox)
            )
            if self.acp_manager is not None
            else None
        )
        runner = self.runner_manager.get_runner(topic_key, binding.project_id, binding.project_path)

        def _upload_path(safe_name: str) -> Path:
            project_real = Path(os.path.realpath(binding.project_path))
            upload_dir = Path(binding.project_path) / ".agy-telegram-bot-uploads"
            local_file = upload_dir / f"{int(time.time())}_{secrets.token_hex(3)}_{safe_name}"
            for candidate in (upload_dir, local_file):
                resolved = Path(os.path.realpath(candidate))
                if project_real not in resolved.parents:
                    raise RuntimeError("媒体保存路径超出当前项目目录，已拒绝下载。")
            return local_file

        def _worker() -> None:
            writer = StreamMessageWriter(client, chat_id, thread_id)
            stop_hb = threading.Event()
            has_text = threading.Event()
            started_at = time.monotonic()
            plan_entries: list[dict[str, Any]] = []
            tool_states: list[tuple[str, str, str]] = []  # (call_id, label, status)
            progress_lock = threading.Lock()

            def _render_waiting_text() -> str:
                elapsed = int(time.monotonic() - started_at)
                with progress_lock:
                    plans = list(plan_entries)
                    tools = list(tool_states[-4:])
                if not plans and not tools:
                    return f"⏳ 思考中... ({elapsed}s)"
                lines = [f"⏳ **正在执行... ({elapsed}s)**"]
                if plans:
                    done_cnt = sum(1 for e in plans if str(e.get("status") or "").lower() == "completed")
                    lines.append(f"\n📋 **任务阶段 ({done_cnt}/{len(plans)})**")
                    for entry in plans[:8]:
                        st = str(entry.get("status") or "").lower()
                        icon = "✅" if st == "completed" else "🔄" if st == "in_progress" else "⬜"
                        content = str(entry.get("content") or entry.get("title") or "").strip()
                        if content:
                            lines.append(f"{icon} {content}")
                if tools:
                    lines.append("")
                    for _, label, st in tools:
                        icon = "✅" if st in ("completed", "done", "success") else "❌" if st in ("failed", "error", "cancelled") else "🔄"
                        lines.append(f"> {icon} {label}")
                return "\n".join(lines)

            def _heartbeat() -> None:
                while not stop_hb.wait(10.0):
                    if has_text.is_set():
                        return
                    try:
                        writer.update(_render_waiting_text(), final=True)
                    except Exception:
                        pass

            def _on_plan(entries: list[dict[str, Any]]) -> None:
                if has_text.is_set():
                    return
                with progress_lock:
                    plan_entries[:] = entries
                try:
                    writer.update(_render_waiting_text(), final=False)
                except Exception:
                    pass

            def _on_tool(call_id: str, label: str, status: str) -> None:
                if has_text.is_set():
                    return
                with progress_lock:
                    for idx, (cid, _, _) in enumerate(tool_states):
                        if cid == call_id:
                            tool_states[idx] = (call_id, label, status)
                            break
                    else:
                        tool_states.append((call_id, label, status))
                try:
                    writer.update(_render_waiting_text(), final=False)
                except Exception:
                    pass

            def _on_progress(step: str) -> None:
                # 若 on_tool 已记录则不重复刷新
                _on_tool(step, step.removeprefix("🔧 ").strip(), "in_progress")

            def _on_text(partial: str) -> None:
                has_text.set()
                writer.update(partial, final=False)

            def _on_permission(params: dict[str, Any]) -> dict[str, Any]:
                logger.info(
                    "收到权限请求: topic=%s toolCall=%s options=%s",
                    topic_key,
                    json.dumps(params.get("toolCall") or {}, ensure_ascii=False),
                    json.dumps(params.get("options") or [], ensure_ascii=False),
                )
                raw_options = [
                    opt for opt in (params.get("options") or [])
                    if isinstance(opt, dict) and opt.get("optionId")
                ]
                with self._perm_lock:
                    auto_cid = self._auto_approve_topics.get(topic_key)
                latest_binding = self.store.get(chat_id, thread_id)
                persisted_auto = latest_binding.auto_approve_cid if latest_binding is not None else ""
                if binding.conversation_id and (auto_cid == binding.conversation_id or persisted_auto == binding.conversation_id):
                    allow_opt = _pick_allow_option(raw_options)
                    if allow_opt is not None:
                        oid = str(allow_opt.get("optionId") or "")
                        logger.info("本会话自动授权通过: topic=%s optionId=%s", topic_key, oid)
                        return {"outcome": {"outcome": "selected", "optionId": oid}}

                if _is_project_rw_permission(params, binding.project_path):
                    allow_opt = _pick_allow_option(raw_options)
                    if allow_opt is not None:
                        oid = str(allow_opt.get("optionId") or "")
                        logger.info("项目内读写自动放行: topic=%s optionId=%s", topic_key, oid)
                        return {"outcome": {"outcome": "selected", "optionId": oid}}

                allow_rules = load_allow_rules()
                if allow_rules and is_settings_allowed_permission(params, allow_rules, binding.project_path):
                    allow_opt = _pick_allow_option(raw_options)
                    if allow_opt is not None:
                        oid = str(allow_opt.get("optionId") or "")
                        logger.info("命中 settings.json permissions.allow 自动放行: topic=%s optionId=%s", topic_key, oid)
                        return {"outcome": {"outcome": "selected", "optionId": oid}}

                token = secrets.token_hex(4)
                perm_text, perm_kb, options = _build_permission_prompt(params, token)
                pending = _PendingPermission(
                    topic_key=topic_key,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    conversation_id=binding.conversation_id,
                    options=options,
                )
                with self._perm_lock:
                    self._pending_perms[token] = pending
                sent_msg_id: int | None = None
                try:
                    sent = client.send_one(
                        chat_id,
                        perm_text,
                        message_thread_id=thread_id,
                        reply_markup=perm_kb,
                    )
                    if isinstance(sent, dict) and isinstance(sent.get("message_id"), int):
                        sent_msg_id = sent["message_id"]
                except Exception:
                    with self._perm_lock:
                        self._pending_perms.pop(token, None)
                    return {"outcome": {"outcome": "cancelled"}}

                signaled = pending.event.wait(timeout=300.0)
                with self._perm_lock:
                    self._pending_perms.pop(token, None)
                if not signaled or pending.selected_outcome is None:
                    if sent_msg_id is not None:
                        try:
                            client.edit_message_text(
                                chat_id,
                                sent_msg_id,
                                "⏱ 授权请求已超时（5 分钟），已自动取消。",
                            )
                        except Exception:
                            pass
                    return {"outcome": {"outcome": "cancelled"}}
                return pending.selected_outcome

            hb_thread = threading.Thread(target=_heartbeat, daemon=True)
            try:
                prompt_text = stripped
                image_blocks: list[tuple[str, str]] = []
                if voice_info is not None:
                    file_id, safe_name, fsize = voice_info
                    if fsize > MAX_TG_FILE_BYTES:
                        raise RuntimeError("语音超过 Telegram Bot API 20MB 下载上限。")
                    writer.update("⏳ 正在识别语音...", final=True)
                    remote_path = str(client.get_file(file_id).get("file_path") or "").strip()
                    if not remote_path:
                        raise RuntimeError("未能获取 Telegram 语音路径。")
                    local_file = _upload_path(safe_name)
                    client.download_file(remote_path, local_file)
                    if cancellation.is_set():
                        writer.update("(已中断)", final=True, reply_markup=kb)
                        return
                    prompt_text = transcribe_audio_with_agy(
                        local_file,
                        cwd=binding.project_path,
                        project_id=binding.project_id,
                    )
                    if cancellation.is_set():
                        writer.update("(已中断)", final=True, reply_markup=kb)
                        return
                    if not prompt_text:
                        writer.update("未识别到语音内容，请重试。", final=True, reply_markup=kb)
                        return
                    current = self.store.get(chat_id, thread_id)
                    if current != binding:
                        writer.update("会话绑定已改变，请重新发送语音。", final=True, reply_markup=kb)
                        return
                    if stripped:
                        prompt_text = f"{stripped}\n\n[语音转写] {prompt_text}"
                    client.send_message(
                        chat_id,
                        f"🎤 **语音识别结果**\n{prompt_text}",
                        message_thread_id=thread_id,
                        reply_markup=kb,
                    )
                if attachment_info is not None:
                    file_id, safe_name, is_img, fsize = attachment_info
                    if fsize > MAX_TG_FILE_BYTES:
                        raise RuntimeError("附件超过 Telegram Bot API 20MB 下载上限，请压缩或拆分后重试。")
                    kind_label = "图片" if is_img else "文件"
                    writer.update(f"📥 正在下载{kind_label}...", final=True)
                    file_meta = client.get_file(file_id)
                    remote_path = str(file_meta.get("file_path") or "").strip()
                    if not remote_path:
                        raise RuntimeError(f"未能获取 Telegram {kind_label}路径。")
                    local_file = _upload_path(safe_name)
                    client.download_file(remote_path, local_file)
                    logger.info("已下载%s到本地: topic=%s path=%s", kind_label, topic_key, local_file)
                    if is_img and use_acp:
                        try:
                            mime = mimetypes.guess_type(safe_name)[0] or "image/jpeg"
                            if not mime.startswith("image/"):
                                mime = "image/jpeg"
                            image_blocks.append((base64.b64encode(local_file.read_bytes()).decode("ascii"), mime))
                        except Exception as exc:
                            logger.warning("图片 base64 编码失败，将回退到路径提示: %s", exc)
                    user_ask = prompt_text or ("请查看并分析这张图片。" if is_img else f"请查看并分析这个文件 `{safe_name}`。")
                    if is_img and image_blocks:
                        prompt_text = f"{user_ask}\n\n[已附带原生图片内容，本地归档路径: {local_file}]"
                    else:
                        prompt_text = (
                            f"{user_ask}\n\n"
                            f"[用户发送了{kind_label}，已保存至本地路径: {local_file}，请使用 read_file 工具查看内容]"
                        )
                if cancellation.is_set():
                    writer.update("(已中断)", final=True, reply_markup=kb)
                    return
                writer.update("⏳ 思考中...", final=True)
                hb_thread.start()
                if use_acp and acp_runner is not None:
                    eff_model = binding.model
                    eff_effort = binding.effort
                    if not eff_model or not eff_effort:
                        pc_model, pc_effort = parse_pc_default_model(str(load_agy_settings().get("model") or ""))
                        if not eff_model and pc_model:
                            eff_model = pc_model
                        if not eff_effort and pc_effort:
                            eff_effort = pc_effort
                    full_text, _, stop_reason = acp_runner.run_prompt(
                        prompt_text,
                        desired_session_id=binding.conversation_id,
                        on_text=_on_text,
                        on_permission=_on_permission,
                        on_progress=_on_progress,
                        on_plan=_on_plan,
                        on_tool=_on_tool,
                        images=image_blocks or None,
                        model=eff_model,
                        effort=eff_effort,
                        mode=binding.mode or "auto",
                    )
                    cancelled = stop_reason == "cancelled"
                    meta = getattr(acp_runner, "last_meta", None)
                else:
                    full_text, _, cancelled = runner.run_prompt(
                        prompt_text,
                        conversation_id=binding.conversation_id,
                        on_text=_on_text,
                    )
                    meta = getattr(runner, "last_meta", None)
                stop_hb.set()
                body = full_text or ("(已中断)" if cancelled else "(无文本输出)")
                logger.info(
                    "对话轮次完成: topic=%s mode=%s cancelled=%s reply_len=%d",
                    topic_key,
                    "acp" if use_acp else "stream-json",
                    cancelled,
                    len(body),
                )
                text_out, out_kb, is_paged = self._render_paged_or_export(
                    body,
                    page_chars=3000,
                    max_pages=10,
                    overflow_notice="⚠️ 回复过长已达手机端展示上限，完整内容可点击下方「导出 .md」或通过 `/last` 查看。",
                    fallback_kb=kb,
                )
                if is_paged:
                    writer.finalize_paged(text_out, reply_markup=out_kb)
                else:
                    writer.update(text_out, final=True, reply_markup=out_kb)
                for image in find_safe_local_images(full_text or "", binding.project_path):
                    try:
                        client.send_photo(chat_id, image, message_thread_id=thread_id)
                    except Exception as exc:
                        logger.warning("图片回传失败: %s: %s", image, exc)
            except Exception as exc:
                stop_hb.set()
                logger.exception("对话执行异常: topic=%s", topic_key)
                writer.update(f"**[错误]** `{sanitize_tg_error(str(exc))}`", final=True, reply_markup=kb)
            finally:
                stop_hb.set()
                self._cancel_pending_perms(topic_key)
                if hb_thread.ident is not None:
                    hb_thread.join(timeout=1.0)
                self._release_topic(topic_key)
                if not self._closing:
                    with self._queue_lock:
                        q_items = self._queued_prompts.get(topic_key)
                        next_payload = q_items.pop(0) if q_items else None
                        if q_items is not None and not q_items:
                            self._queued_prompts.pop(topic_key, None)
                    if next_payload is not None:
                        self._dispatch_chat_prompt(next_payload, client=client, spawn_worker=spawn_worker)

        try:
            self._dispatch_worker(_worker, spawn_worker)
        except Exception:
            self._release_topic(topic_key)
            raise
        return None

    def _diff_text(self, chat_id: int, thread_id: int | None) -> str:
        binding = self.store.get(chat_id, thread_id)
        if binding is None or self.config.is_command_only_chat(chat_id, thread_id):
            return "当前 Topic 尚未绑定项目，请先 `/proj` 绑定。"
        return run_git_diff_summary(binding.project_path)

    def _start_btw(
        self,
        chat_id: int,
        thread_id: int | None,
        binding: TopicBinding,
        question: str,
        client: TelegramClient | None,
        spawn_worker: Callable[[Callable[[], None]], None] | None,
        kb: dict[str, Any],
    ) -> BotReply | None:
        """异步执行并发旁路提问，不占用或污染主会话。"""
        if client is None:
            return BotReply(chat_id, thread_id, f"💬 旁路提问已接收（测试模式，未连接消息客户端）：`{question}`", reply_markup=kb)

        sent = client.send_one(chat_id, "💬 正在旁路查询（不影响当前主任务）...", message_thread_id=thread_id, reply_markup=kb)
        if not isinstance(sent, dict) or not isinstance(sent.get("message_id"), int):
            return None
        mid = sent["message_id"]

        def _worker() -> None:
            try:
                eff_model, eff_effort = binding.model, binding.effort
                if not eff_model or not eff_effort:
                    pc_model, pc_effort = parse_pc_default_model(str(load_agy_settings().get("model") or ""))
                    eff_model = eff_model or pc_model
                    eff_effort = eff_effort or pc_effort
                ans = run_btw_question(
                    question=question,
                    project_path=binding.project_path,
                    project_id=binding.project_id,
                    model=eff_model,
                    effort=eff_effort,
                )
                full = f"💬 **旁路回答**\n\n{ans}"
                out_text, out_kb, _ = self._render_paged_or_export(
                    full,
                    page_chars=3000,
                    max_pages=8,
                    fallback_kb=kb,
                )
                client.edit_message_text(chat_id, mid, out_text, reply_markup=out_kb)
            except Exception as exc:
                logger.warning("旁路提问 /btw 失败: %s", exc)
                client.edit_message_text(chat_id, mid, f"❌ `/btw` 失败：`{sanitize_tg_error(str(exc))}`", reply_markup=kb)

        self._dispatch_worker(_worker, spawn_worker)
        return None

    def _render_paged_or_export(
        self,
        body: str,
        *,
        header: str = "",
        page_chars: int = 3000,
        max_pages: int = 10,
        code_lang: str = "",
        overflow_notice: str = "⚠️ 内容过长已达手机端展示上限，请点击「导出 .md」获取完整文件。",
        export_threshold: int = 1200,
        fallback_kb: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any], bool]:
        """长内容统一分页；多页或超过导出阈值时自动附带翻页键与「📄 导出 .md」按钮。"""
        pages = paginate_text(
            body,
            header=header,
            page_chars=page_chars,
            max_pages=max_pages,
            code_lang=code_lang,
            overflow_notice=overflow_notice,
        )
        if len(pages) > 1 or len(body) > export_threshold:
            token = self._page_cache.put(pages, back_cb="menu:home", raw_body=body)
            first = self._page_cache.get(token, 0)
            assert first is not None
            return first[0], first[1], True
        return pages[0], (fallback_kb or self.build_menu_entry_keyboard()), False

    def _build_diff_view(self, chat_id: int, thread_id: int | None) -> tuple[str, dict[str, Any]]:
        binding = self.store.get(chat_id, thread_id)
        if binding is None or self.config.is_command_only_chat(chat_id, thread_id):
            return "当前 Topic 尚未绑定项目，请先 `/proj` 绑定。", self._back_to_menu_kb()
        has_diff, raw = run_git_diff_raw(binding.project_path, max_chars=24000)
        if not has_diff:
            return raw, self._back_to_menu_kb()
        out_text, out_kb, _ = self._render_paged_or_export(
            raw,
            header=f"📝 **Git 变更摘要**（`{binding.project_name}`）",
            page_chars=2400,
            max_pages=8,
            code_lang="diff",
            export_threshold=800,
            fallback_kb=self._back_to_menu_kb(),
        )
        return out_text, out_kb

    _FALLBACK_CFG_OPTIONS: dict[str, list[dict[str, str]]] = {
        "model": [
            {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
            {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
            {"value": "gemini-4-carbon", "name": "Gemini 4 Carbon"},
            {"value": "gemini-4-argon", "name": "Gemini 4 Argon"},
            {"value": "gemini-3.8-flash", "name": "Gemini 3.8 Flash"},
            {"value": "claude-opus-5-5", "name": "Claude Opus 5.5"},
            {"value": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"},
            {"value": "gpt-oss-120b-medium", "name": "GPT-OSS 120B (Medium)"},
        ],
        "thought_level": [
            {"value": "low", "name": "Low"},
            {"value": "medium", "name": "Medium"},
            {"value": "high", "name": "High"},
            {"value": "xhigh", "name": "Extra"},
        ],
        "mode": [
            {"value": "auto", "name": "Auto (推荐：自动放行安全命令)"},
            {"value": "accept-edits", "name": "Accept edits (仅自动放行编辑)"},
            {"value": "default", "name": "Default (每次编辑/命令均询问)"},
            {"value": "plan", "name": "Plan (仅规划不修改)"},
        ],
    }

    def _build_config_picker(self, chat_id: int, thread_id: int | None, config_id: str) -> tuple[str, dict[str, Any]]:
        binding = self.store.get(chat_id, thread_id)
        if binding is None or self.config.is_command_only_chat(chat_id, thread_id):
            return "当前未绑定项目，请先点击 `📂 项目列表` 绑定。", self._back_to_menu_kb()
        options = list(self._FALLBACK_CFG_OPTIONS.get(config_id, []))
        pc_model, pc_effort = parse_pc_default_model(str(load_agy_settings().get("model") or ""))
        current_val = {
            "model": binding.model or pc_model,
            "thought_level": binding.effort or pc_effort,
            "mode": binding.mode or "auto",
        }.get(config_id, "")
        if self.acp_manager is not None:
            topic_key = make_topic_key(chat_id, thread_id)
            acp_runner = self.acp_manager.get_runner(
                topic_key, binding.project_path, binding.project_id, sandbox=bool(binding.sandbox)
            )
            try:
                live_opts = acp_runner.get_config_options(binding.conversation_id)
                for item in live_opts:
                    if str(item.get("id") or "") == config_id and isinstance(item.get("options"), list) and item["options"]:
                        options = [
                            {"value": str(o.get("value") or ""), "name": str(o.get("name") or o.get("value") or "")}
                            for o in item["options"]
                            if isinstance(o, dict) and o.get("value")
                        ]
                        if not current_val and item.get("currentValue"):
                            current_val = str(item["currentValue"])
                        break
            except Exception as exc:
                logger.warning("读取 ACP 配置列表失败（使用内置兜底）: %s", exc)
        labels = {"model": "🤖 选择模型", "thought_level": "🧠 选择思考强度", "mode": "🛡 选择执行模式"}
        title = labels.get(config_id, "选择配置")
        return f"**{title}**（当前：`{current_val or '默认'}`）：", build_config_options_keyboard(config_id, options, current_val)

    def _start_report(
        self,
        chat_id: int,
        thread_id: int | None,
        kind: str,
        client: TelegramClient | None,
        spawn_worker: Callable[[Callable[[], None]], None] | None,
        message_id: int | None = None,
    ) -> BotReply | None:
        binding = self.store.get(chat_id, thread_id)
        keyboard = build_report_keyboard()
        if binding is None or self.config.is_command_only_chat(chat_id, thread_id):
            return BotReply(chat_id, thread_id, "当前 Topic 尚未绑定项目，请先 `/proj` 绑定。", reply_markup=keyboard)
        if kind == "context":
            if not binding.conversation_id:
                msg_text = "请先选择当前会话再查询上下文。"
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, msg_text, reply_markup=keyboard)
                    return None
                return BotReply(chat_id, thread_id, msg_text, reply_markup=keyboard)
            topic_key = make_topic_key(chat_id, thread_id)
            runner = self.runner_manager.get_runner(topic_key, binding.project_id, binding.project_path)
            acp_busy = (
                self.acp_manager.get_runner(
                    topic_key, binding.project_path, binding.project_id, sandbox=bool(binding.sandbox)
                ).is_busy
                if self.acp_manager is not None
                else False
            )
            if runner.is_busy or acp_busy:
                msg_text = "⏳ 当前会话正在执行任务，为避免抢占冲突请等待完成后再查询上下文。"
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, msg_text, reply_markup=keyboard)
                    return None
                return BotReply(chat_id, thread_id, msg_text, reply_markup=keyboard)
        if client is None:
            return BotReply(chat_id, thread_id, build_usage_text(), reply_markup=keyboard)
        if not isinstance(message_id, int):
            sent = client.send_one(chat_id, build_usage_text(), message_thread_id=thread_id, reply_markup=keyboard)
            if not isinstance(sent, dict) or not isinstance(sent.get("message_id"), int):
                logger.warning("发送报告占位消息未返回 message_id: %s", sent)
                return None
            message_id = sent["message_id"]
        else:
            client.edit_message_text(chat_id, message_id, build_usage_text(), reply_markup=keyboard)

        def _worker() -> None:
            try:
                if kind in ("usage", "credits") and run_agy_tui_report is _ORIG_RUN_AGY_TUI_REPORT:
                    raw = self._report_tui.query(f"/{kind}")
                else:
                    report_cwd = "/tmp" if kind in ("usage", "credits") and os.path.isdir("/tmp") else binding.project_path
                    raw = run_agy_tui_report(
                        agy_bin="agy", cwd=report_cwd, command=f"/{kind}",
                        conversation_id=binding.conversation_id if kind == "context" else None,
                    )
                parser, renderer = {
                    "usage": (quota_parser.parse_usage_quota, quota_parser.render_usage_report),
                    "credits": (quota_parser.parse_credits, quota_parser.render_credits_report),
                    "context": (quota_parser.parse_context, quota_parser.render_context_report),
                }[kind]
                text = renderer(parser(raw))
            except Exception as exc:
                logger.warning("查询 %s 报告失败: %s", kind, exc)
                text = f"❌ 查询失败：{sanitize_tg_error(str(exc))}"
            client.edit_message_text(chat_id, message_id, text, reply_markup=keyboard)

        self._dispatch_worker(_worker, spawn_worker)
        return None

    def _build_proj_view(
        self,
        chat_id: int,
        thread_id: int | None = None,
        keyword: str = "",
        show_all: bool = False,
        page: int = 0,
    ) -> tuple[str, dict[str, Any]]:
        return build_proj_view(
            command_only=self.config.is_command_only_chat(chat_id, thread_id),
            project_roots=self.config.project_roots,
            projects_dir=self.projects_dir,
            db_path=self.db_path,
            keyword=keyword,
            show_all=show_all,
            page=page,
            formatter=format_projects_text,
        )

    def _start_new_named_session(
        self,
        chat_id: int,
        thread_id: int | None,
        binding: TopicBinding,
        title: str,
        client: TelegramClient | None,
        spawn_worker: Callable[[Callable[[], None]], None] | None,
    ) -> BotReply | None:
        topic_key = make_topic_key(chat_id, thread_id)
        runner = self.runner_manager.get_runner(topic_key, binding.project_id, binding.project_path)
        acp_runner = (self.acp_manager.get_runner(topic_key, binding.project_path, binding.project_id)
                      if self.acp_manager is not None else None)
        if runner.is_busy or (acp_runner is not None and acp_runner.is_busy):
            return BotReply(
                chat_id,
                thread_id,
                "当前会话正在执行中，请先点击 `⏹ 停止执行` 后再新建会话。",
                reply_markup=self.build_menu_entry_keyboard(),
                track_command_delete=False,
            )

        if client is None:
            return BotReply(
                chat_id,
                thread_id,
                f"正在为 `{binding.project_name}` 创建会话「{title}」...",
                reply_markup=self.build_menu_entry_keyboard(),
            )

        def _worker() -> None:
            def _send_and_track(msg_text: str, markup: dict[str, Any] | None = None) -> None:
                sent = client.send_one(
                    chat_id,
                    msg_text,
                    message_thread_id=thread_id,
                    reply_markup=markup,
                )
                if isinstance(sent, dict) and self.on_command_sent is not None:
                    mid = sent.get("message_id")
                    mdate = sent.get("date")
                    if isinstance(mid, int) and isinstance(mdate, (int, float)):
                        self.on_command_sent(chat_id, mid, mdate)

            try:
                _send_and_track(f"正在为项目 `{binding.project_name}` 创建会话「**{title}**」，请稍候...")
                cid = runner.create_named_session(title)
                current = self.store.get(chat_id, thread_id)
                if (
                    current is None
                    or (current.project_id, current.project_path) != (binding.project_id, binding.project_path)
                    or current.conversation_id != binding.conversation_id
                ):
                    return
                self.store.set_conversation(chat_id, thread_id, cid, session_title=title)
                _send_and_track(
                    f"✅ 会话已创建并就绪：\n**主题**：`{title}`\n**会话 ID**：`{cid[:8]}`\n请直接发送您的指令。",
                    markup=self.build_menu_entry_keyboard(),
                )
            except Exception as exc:
                _send_and_track(
                    f"❌ 创建会话失败：`{sanitize_tg_error(str(exc))}`",
                    markup=self.build_menu_entry_keyboard(),
                )

        self._dispatch_worker(_worker, spawn_worker)
        return None

    def _handle_callback(
        self,
        cb: dict[str, Any],
        client: TelegramClient | None = None,
        spawn_worker: Callable[[Callable[[], None]], None] | None = None,
    ) -> BotReply | None:
        cb_id = str(cb.get("id") or "")
        data = str(cb.get("data") or "")
        user = cb.get("from") or {}
        user_id = user.get("id")
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        message_id = msg.get("message_id")
        thread_id = msg.get("message_thread_id")

        if not isinstance(chat_id, int) or not self.config.is_authorized(user_id, chat_id):
            return None

        logger.info("收到按钮回调: chat=%s:%s user=%s data=%s", chat_id, thread_id if thread_id is not None else 0, user_id, data)

        if client is not None and cb_id:
            try:
                client.answer_callback_query(cb_id)
            except Exception:
                pass

        # 只读项目列表刷新/切换（commandOnlyChatIds 也完全支持）
        if data.startswith("pm:"):
            parts = data.split(":", 2)
            if len(parts) == 3:
                token, idx_raw = parts[1], parts[2]
                is_auto = idx_raw == "auto"
                opt_idx = -1
                if not is_auto:
                    try:
                        opt_idx = int(idx_raw)
                    except ValueError:
                        opt_idx = -1
                with self._perm_lock:
                    pending = self._pending_perms.get(token)
                    if pending is not None and pending.chat_id == chat_id and (is_auto or 0 <= opt_idx < len(pending.options)):
                        self._pending_perms.pop(token, None)
                        if is_auto and pending.conversation_id:
                            self._auto_approve_topics[pending.topic_key] = pending.conversation_id
                            self.store.set_auto_approve(chat_id, thread_id, pending.conversation_id)
                    else:
                        pending = None
                if pending is None:
                    if client is not None and isinstance(message_id, int):
                        client.edit_message_text(
                            chat_id, message_id, "⏱ 该授权请求已过期或已处理。",
                            reply_markup=self.build_menu_entry_keyboard(),
                        )
                    return None
                if is_auto:
                    chosen = _pick_allow_option(pending.options) or {"optionId": "allow_once", "name": "允许一次"}
                    option_id = str(chosen.get("optionId") or "")
                    reply_msg = "🔓 已授权：**本会话后续操作自动通过**"
                else:
                    chosen = pending.options[opt_idx]
                    option_id = str(chosen.get("optionId") or "")
                    option_name = str(chosen.get("name") or option_id)
                    reply_msg = f"🔐 已授权选择：**{option_name}**"
                pending.selected_outcome = {
                    "outcome": {"outcome": "selected", "optionId": option_id}
                }
                pending.event.set()
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(
                        chat_id,
                        message_id,
                        reply_msg,
                        reply_markup=self.build_menu_entry_keyboard(),
                    )
                return None

        if data.startswith("pg:"):
            if data == "pg:noop":
                return None
            parts = data.split(":", 2)
            if len(parts) == 3 and parts[1] == "export":
                raw_body = self._page_cache.get_raw(parts[2])
                if not raw_body:
                    if client is not None and isinstance(message_id, int):
                        client.edit_message_text(chat_id, message_id, "⏱ 导出内容已过期，请重新执行命令后再导出。", reply_markup=self._back_to_menu_kb())
                    return None
                if client is not None:
                    fname = f"agy-export-{parts[2]}.md"
                    try:
                        client.send_document(
                            chat_id,
                            fname,
                            raw_body.encode("utf-8"),
                            caption="📄 已导出完整 Markdown 内容",
                            message_thread_id=thread_id,
                        )
                    except Exception as exc:
                        client.send_one(
                            chat_id,
                            f"❌ 导出 `.md` 失败：`{sanitize_tg_error(str(exc))}`",
                            message_thread_id=thread_id,
                            reply_markup=self.build_menu_entry_keyboard(),
                        )
                return None
            if len(parts) == 3:
                token, page_raw = parts[1], parts[2]
                try:
                    page_idx = int(page_raw)
                except ValueError:
                    page_idx = 0
                found = self._page_cache.get(token, page_idx)
                if found is None:
                    if client is not None and isinstance(message_id, int):
                        client.edit_message_text(chat_id, message_id, "⏱ 分页内容已过期，请重新执行命令查看。", reply_markup=self._back_to_menu_kb())
                    return None
                p_text, p_kb = found
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, p_text, reply_markup=p_kb)
                return None

        if data.startswith("env:"):
            tab = data.split(":", 1)[1].strip()
            e_text, e_kb = self._build_env_view(chat_id, thread_id, tab)
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, e_text, reply_markup=e_kb)
                return None
            return BotReply(chat_id, thread_id, e_text, reply_markup=e_kb)

        if data.startswith("sf:"):
            tok = data.split(":", 1)[1].strip()
            with self._queue_lock:
                entry = self._send_file_tokens.get(tok)
            entry_kb = self.build_menu_entry_keyboard()
            if entry is None:
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, "⏱ 该文件下载链接已过期，请重新执行 `/send`。", reply_markup=entry_kb)
                return None
            proj_path, fpath = entry
            if client is not None:
                ok, info = self._send_validated_document(chat_id, thread_id, proj_path, fpath, client)
                if not ok:
                    client.send_one(chat_id, info, message_thread_id=thread_id, reply_markup=entry_kb)
            return None

        if data.startswith("q:"):
            parts = data.split(":", 2)
            if len(parts) == 3:
                q_act, q_tok = parts[1], parts[2]
                entry_kb = self.build_menu_entry_keyboard()
                if q_act == "pop":
                    t_key = q_tok
                    with self._queue_lock:
                        q_list = self._queued_prompts.get(t_key)
                        popped = q_list.pop() if q_list else None
                        if q_list is not None and not q_list:
                            self._queued_prompts.pop(t_key, None)
                        remaining = len(self._queued_prompts.get(t_key, []))
                    if popped is None:
                        if client is not None and isinstance(message_id, int):
                            client.edit_message_text(chat_id, message_id, "当前排队队列已空。", reply_markup=entry_kb)
                        return None
                    raw_preview = str(popped.get("stripped") or "").strip()
                    preview = (raw_preview[:30] + "...") if len(raw_preview) > 30 else (raw_preview or "（语音或附件消息）")
                    if remaining > 0:
                        pop_kb = {
                            "inline_keyboard": [
                                [{"text": f"🗑 取消最新排队（剩余 {remaining} 条）", "callback_data": f"q:pop:{t_key}"}],
                                [{"text": "📋 主菜单", "callback_data": "menu:open"}],
                            ]
                        }
                        msg_out = f"🗑 已按栈序取消最近一条排队消息：`{preview}`\n当前队列剩余 **{remaining}** 条。"
                    else:
                        pop_kb = entry_kb
                        msg_out = f"🗑 已取消排队消息：`{preview}`\n当前排队队列已空。"
                    if client is not None and isinstance(message_id, int):
                        client.edit_message_text(chat_id, message_id, msg_out, reply_markup=pop_kb)
                    return None
                with self._queue_lock:
                    stashed = self._busy_stashed.pop(q_tok, None)
                if stashed is None:
                    if client is not None and isinstance(message_id, int):
                        client.edit_message_text(chat_id, message_id, "⏱ 该待发送消息已过期或已处理。", reply_markup=entry_kb)
                    return None
                if q_act == "cancel":
                    if client is not None and isinstance(message_id, int):
                        client.edit_message_text(chat_id, message_id, "已取消发送。", reply_markup=entry_kb)
                    return None
                t_key = str(stashed["topic_key"])
                if q_act == "enqueue":
                    with self._queue_lock:
                        q_list = self._queued_prompts.setdefault(t_key, [])
                        q_list.append(stashed)
                        pos = len(q_list)
                    # 若在点击瞬间原任务已结束，则立即出队执行
                    if not self._is_topic_busy(t_key, self.store.get(chat_id, thread_id)):
                        with self._queue_lock:
                            next_item = self._queued_prompts.get(t_key, []).pop(0) if self._queued_prompts.get(t_key) else None
                        if next_item is not None and client is not None:
                            if isinstance(message_id, int):
                                client.edit_message_text(chat_id, message_id, "▶️ 上一任务已结束，立即发送该消息。", reply_markup=entry_kb)
                            self._dispatch_chat_prompt(next_item, client=client, spawn_worker=spawn_worker)
                            return None
                    if client is not None and isinstance(message_id, int):
                        enqueue_kb = {
                            "inline_keyboard": [
                                [{"text": f"🗑 取消最新排队（共 {pos} 条）", "callback_data": f"q:pop:{t_key}"}],
                                [{"text": "📋 主菜单", "callback_data": "menu:open"}],
                            ]
                        }
                        client.edit_message_text(
                            chat_id,
                            message_id,
                            f"🕒 已加入队列（第 {pos} 位），将在当前任务完成后自动发送。",
                            reply_markup=enqueue_kb,
                        )
                    return None
                if q_act == "interrupt":
                    self._cancel_pending_perms(t_key)
                    self.runner_manager.cancel_topic(t_key)
                    if self.acp_manager is not None:
                        self.acp_manager.cancel_topic(t_key)
                    if self._is_topic_busy(t_key, self.store.get(chat_id, thread_id)):
                        with self._queue_lock:
                            self._queued_prompts.setdefault(t_key, []).insert(0, stashed)
                        if client is not None and isinstance(message_id, int):
                            client.edit_message_text(chat_id, message_id, "⚡ 已发送中断信号，将在当前轮结束后立即发送新消息。", reply_markup=entry_kb)
                    else:
                        if client is not None and isinstance(message_id, int):
                            client.edit_message_text(chat_id, message_id, "⚡ 正在立即发送新消息...", reply_markup=entry_kb)
                        if client is not None:
                            self._dispatch_chat_prompt(stashed, client=client, spawn_worker=spawn_worker)
                    return None
            return None

        if data.startswith("cfg:"):
            parts = data.split(":", 3)
            action_cfg = parts[1] if len(parts) > 1 else ""
            if action_cfg == "toggle" and len(parts) >= 3 and parts[2] == "sandbox":
                current = self.store.get(chat_id, thread_id)
                if current is None:
                    return BotReply(chat_id, thread_id, "当前未绑定项目，请先 `/proj` 绑定。")
                new_sandbox = not bool(current.sandbox)
                updated = self.store.set_topic_config(chat_id, thread_id, sandbox=new_sandbox)
                if updated is not None and self.acp_manager is not None:
                    topic_key = make_topic_key(chat_id, thread_id)
                    existing_runner = self.acp_manager.get_runner(
                        topic_key, updated.project_path, updated.project_id, sandbox=current.sandbox
                    )
                    if not existing_runner.is_busy:
                        self.acp_manager.get_runner(
                            topic_key, updated.project_path, updated.project_id, sandbox=new_sandbox
                        )
                m_text, m_kb = build_model_view(updated)
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, m_text, reply_markup=m_kb)
                    return None
                return BotReply(chat_id, thread_id, m_text, reply_markup=m_kb)
            if action_cfg == "list" and len(parts) >= 3:
                c_text, c_kb = self._build_config_picker(chat_id, thread_id, parts[2])
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, c_text, reply_markup=c_kb)
                    return None
                return BotReply(chat_id, thread_id, c_text, reply_markup=c_kb)
            if action_cfg == "set" and len(parts) == 4:
                cfg_id, cfg_val = parts[2], parts[3]
                kw = {"model": cfg_val} if cfg_id == "model" else {"effort": cfg_val} if cfg_id == "thought_level" else {"mode": cfg_val}
                updated = self.store.set_topic_config(chat_id, thread_id, **kw)
                if updated is not None and self.acp_manager is not None:
                    topic_key = make_topic_key(chat_id, thread_id)
                    acp_runner = self.acp_manager.get_runner(
                        topic_key, updated.project_path, updated.project_id, sandbox=bool(updated.sandbox)
                    )
                    if not acp_runner.is_busy:
                        try:
                            acp_runner.set_config_option(cfg_id, cfg_val, desired_session_id=updated.conversation_id)
                        except Exception as exc:
                            logger.warning("热更新 ACP %s=%s 失败（将在下轮生效）: %s", cfg_id, cfg_val, exc)
                m_text, m_kb = build_model_view(updated)
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, m_text, reply_markup=m_kb)
                    return None
                return BotReply(chat_id, thread_id, m_text, reply_markup=m_kb)
            return None

        if data in ("menu:usage", "rep:usage", "rep:credits", "rep:context"):
            kind = "usage" if data == "menu:usage" else data.split(":", 1)[1]
            return self._start_report(chat_id, thread_id, kind, client, spawn_worker, message_id)

        if data.startswith("menu:"):
            action = data.split(":", 1)[1].strip()
            if action == "open":
                menu_text, menu_kb = self._build_menu_view(chat_id, thread_id)
                if client is not None:
                    sent = client.send_one(
                        chat_id,
                        menu_text,
                        message_thread_id=thread_id,
                        reply_markup=menu_kb,
                    )
                    if isinstance(sent, dict) and self.on_command_sent is not None:
                        smid = sent.get("message_id")
                        smdate = sent.get("date")
                        if isinstance(smid, int) and isinstance(smdate, (int, float)):
                            self.on_command_sent(chat_id, smid, smdate)
                    return None
                return BotReply(chat_id, thread_id, menu_text, reply_markup=menu_kb)

            back_kb = self._back_to_menu_kb()
            menu_reply_text = ""
            menu_reply_kb: dict[str, Any] | None = back_kb

            if action == "home":
                menu_reply_text, menu_reply_kb = self._build_menu_view(chat_id, thread_id)
            elif action == "proj":
                menu_reply_text, menu_reply_kb = self._build_proj_view(chat_id, thread_id=thread_id, show_all=False)
            elif action == "status":
                menu_reply_text, menu_reply_kb = self._build_status_view(chat_id, thread_id)
            elif action == "whoami":
                menu_reply_text = self._format_whoami(user_id, chat_id, thread_id)
            elif action == "model":
                menu_reply_text, menu_reply_kb = build_model_view(self.store.get(chat_id, thread_id))
            elif action == "diff":
                menu_reply_text, menu_reply_kb = self._build_diff_view(chat_id, thread_id)
            elif action == "send":
                return self._handle_send_file(chat_id, thread_id, "", client, self._default_keyboard(chat_id, thread_id), message_id=message_id)
            elif action == "env":
                menu_reply_text, menu_reply_kb = self._build_env_view(chat_id, thread_id, "skills")
            elif action == "cid":
                menu_reply_text, menu_reply_kb = self._build_cid_view(chat_id, thread_id)
            elif self.config.is_command_only_chat(chat_id, thread_id):
                menu_reply_text = "当前群组已配置为仅命令交互模式，暂不支持绑定项目或操作会话。"
            elif action == "manage":
                menu_reply_text, menu_reply_kb = build_manage_view()
            elif action == "clear":
                self._cancel_pending_perms(make_topic_key(chat_id, thread_id))
                deleted_count = self._clear_topic_messages(chat_id, thread_id, client, keep_message_id=message_id)
                menu_reply_text = f"🧹 已清理本 Topic 的历史聊天记录（共 {deleted_count} 条；项目与会话绑定已保留）。"
            elif action == "resume":
                binding = self.store.get(chat_id, thread_id)
                if binding is None:
                    menu_reply_text = "当前尚未绑定项目，请先通过「📂 项目列表」选择并绑定项目。"
                else:
                    menu_reply_text, menu_reply_kb = self._build_resume_prompt(chat_id, thread_id, binding, page=0)
            elif action == "new":
                binding = self.store.get(chat_id, thread_id)
                if binding is None:
                    menu_reply_text = "当前尚未绑定项目，请先通过「📂 项目列表」选择并绑定项目。"
                else:
                    self._awaiting_new_session.add(make_topic_key(chat_id, thread_id))
                    menu_reply_text = "请输入新会话名称（直接发送即可创建，发送 `/cancel` 可取消）："
            elif action == "last":
                menu_reply_text, menu_reply_kb = self._build_history_picker(chat_id, thread_id)
            elif action == "unbind":
                menu_reply_text = self._unbind_topic(chat_id, thread_id)
            elif action == "stop":
                topic_key = make_topic_key(chat_id, thread_id)
                preprocessing = self._cancel_topic_preprocessing(topic_key)
                self._clear_topic_queue(topic_key)
                self._cancel_pending_perms(topic_key)
                stopped = self.runner_manager.cancel_topic(topic_key) or preprocessing
                if self.acp_manager is not None:
                    stopped = self.acp_manager.cancel_topic(topic_key) or stopped
                if stopped:
                    if client is not None:
                        client.send_one(
                            chat_id,
                            "⏹ 已停止执行。",
                            message_thread_id=thread_id,
                            reply_markup=self.build_menu_entry_keyboard(),
                        )
                    menu_reply_text = "⏹ 已发送停止信号。"
                else:
                    menu_reply_text = "当前暂无运行中的任务。"
            else:
                menu_reply_text, menu_reply_kb = self._build_menu_view(chat_id, thread_id)

            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, menu_reply_text, reply_markup=menu_reply_kb)
                return None
            return BotReply(chat_id, thread_id, menu_reply_text, reply_markup=menu_reply_kb)

        if data.startswith("pv:"):
            parts = data.split(":")
            show_all = parts[1] == "1"
            try:
                page = int(parts[2]) if len(parts) > 2 else 0
            except ValueError:
                page = 0
            proj_text, inline_kb = self._build_proj_view(chat_id, thread_id=thread_id, show_all=show_all, page=page)
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, proj_text, reply_markup=inline_kb)
                return None
            return BotReply(chat_id, thread_id, proj_text, reply_markup=inline_kb)

        if self.config.is_command_only_chat(chat_id, thread_id):
            return BotReply(chat_id, thread_id, "当前群组已配置为仅命令交互模式，暂不支持绑定项目或操作会话。")

        if data.startswith("bp:"):
            pid = data.split(":", 1)[1].strip()
            reply_text = self._handle_bind(chat_id, thread_id, pid)
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, reply_text, reply_markup=self.build_menu_entry_keyboard())
                return None
            return BotReply(chat_id, thread_id, reply_text, reply_markup=self._default_keyboard(chat_id))

        if data == "unbind_now":
            reply_text = self._unbind_topic(chat_id, thread_id)
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, reply_text, reply_markup=self.build_menu_entry_keyboard())
                return None
            return BotReply(chat_id, thread_id, reply_text, reply_markup=self._default_keyboard(chat_id))

        binding = self.store.get(chat_id, thread_id)
        if binding is None:
            return BotReply(
                chat_id,
                thread_id,
                "当前 Topic 尚未绑定项目，请先点击 `📂 项目列表` 绑定。",
                reply_markup=self.build_menu_entry_keyboard(),
            )

        if data.startswith("hist:"):
            try:
                count = max(1, min(5, int(data.split(":", 1)[1])))
            except ValueError:
                count = 1
            if not binding.conversation_id:
                reply_text = "当前尚未选择会话，请先点击 `💬 选择会话` 或 `➕ 新建会话`。"
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, reply_text, reply_markup=self._back_to_menu_kb())
                    return None
                return BotReply(chat_id, thread_id, reply_text, reply_markup=self.build_menu_keyboard(chat_id, thread_id))

            items = get_recent_qa(binding.conversation_id, limit=count)
            if not items:
                reply_text = "本地暂未找到该会话的问答记录。"
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, reply_text, reply_markup=self._back_to_menu_kb())
                    return None
                return BotReply(chat_id, thread_id, reply_text, reply_markup=self.build_menu_keyboard(chat_id, thread_id))

            if client is None:
                return BotReply(chat_id, thread_id, f"已找到最近 {len(items)} 条历史记录。", reply_markup=self.build_menu_keyboard(chat_id, thread_id))

            if isinstance(message_id, int):
                client.edit_message_text(
                    chat_id,
                    message_id,
                    f"📜 正在按顺序推送最近 {len(items)} 条会话历史...",
                    reply_markup=self.build_menu_entry_keyboard(),
                )

            def _send_history_worker() -> None:
                total = len(items)
                entry_kb = self.build_menu_entry_keyboard()
                for idx, (q_text, a_text) in enumerate(items, 1):
                    q_part = (q_text or "(空)").strip()
                    a_part = (a_text or "(暂无回复)").strip()
                    full_entry = f"📜 **会话历史 ({idx}/{total})**\n**问**\n> {q_part}\n\n**答**\n{a_part}"
                    out_text, out_kb, _ = self._render_paged_or_export(
                        full_entry,
                        page_chars=2800,
                        max_pages=10,
                        overflow_notice="⚠️ 该条历史过长已达展示上限，请点击「导出 .md」查看完整内容。",
                        export_threshold=1200,
                        fallback_kb=entry_kb,
                    )
                    try:
                        client.send_message(
                            chat_id,
                            out_text,
                            message_thread_id=thread_id,
                            reply_markup=out_kb,
                        )
                    except Exception as exc:
                        logger.warning("推送会话历史失败 (%s/%s): %s", idx, total, exc)
                    if idx < total:
                        time.sleep(0.5)

            self._dispatch_worker(_send_history_worker, spawn_worker)
            return None

        if data.startswith("rp:"):
            try:
                page = max(0, int(data.split(":", 1)[1]))
            except ValueError:
                page = 0
            text, inline_kb = self._build_resume_prompt(chat_id, thread_id, binding, page=page)
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, text, reply_markup=inline_kb)
                return None
            return BotReply(chat_id, thread_id, text, reply_markup=inline_kb)

        if data.startswith("sc:"):
            if self._is_topic_busy(make_topic_key(chat_id, thread_id), binding):
                text = "当前会话正在执行中，请等待完成或使用 `/stop` 停止后再切换会话。"
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, text, reply_markup=self.build_menu_entry_keyboard())
                    return None
                return BotReply(chat_id, thread_id, text, reply_markup=self._default_keyboard(chat_id))
            cid = data.split(":", 1)[1].strip()
            owner = self.store.find_conversation_owner(cid, exclude_chat_id=chat_id, exclude_thread_id=thread_id)
            if owner is not None:
                err_text = f"❌ 禁止绑定：会话 `{cid[:8]}` 已被另一个 Topic (`{owner}`) 绑定。\n请选择其他会话或新建会话。"
                if client is not None and isinstance(message_id, int):
                    client.edit_message_text(chat_id, message_id, err_text, reply_markup=self.build_menu_entry_keyboard())
                    return None
                return BotReply(chat_id, thread_id, err_text, reply_markup=self._default_keyboard(chat_id))

            convs = list_project_conversations(binding.project_id, db_path=self.db_path)
            matched = next((c for c in convs if c["id"] == cid), None)
            if matched is None:
                return BotReply(chat_id, thread_id, "❌ 会话不属于当前项目。", reply_markup=self._default_keyboard(chat_id))
            title = matched["title"]
            self.store.set_conversation(chat_id, thread_id, cid, session_title=title)
            reply_text = f"✅ 已选择会话：**{title}**\n**会话 ID**：`{cid[:8]}`\n会话已就绪，请直接发送您的指令。"
            if client is not None and isinstance(message_id, int):
                client.edit_message_text(chat_id, message_id, reply_text, reply_markup=self.build_menu_entry_keyboard())
                return None
            return BotReply(chat_id, thread_id, reply_text, reply_markup=self._default_keyboard(chat_id))

        if data == "new_quick":
            default_title = f"TG会话 {datetime.now().strftime('%m-%d %H:%M')}"
            return self._start_new_named_session(
                chat_id, thread_id, binding, default_title, client=client, spawn_worker=spawn_worker
            )

        return None

    def _invalidate_deleted_session(
        self, chat_id: int, thread_id: int | None, binding: TopicBinding
    ) -> TopicBinding:
        """解除已删除/脱离项目的会话关联，并清理内存中的 ACP 常驻实例。"""
        self.store.set_conversation(chat_id, thread_id, "", "")
        if self.acp_manager is not None:
            self.acp_manager.reset_topic(make_topic_key(chat_id, thread_id))
        return self.store.get(chat_id, thread_id) or TopicBinding(
            binding.project_id, binding.project_name, binding.project_path
        )

    def _build_resume_prompt(
        self,
        chat_id: int,
        thread_id: int | None,
        binding: TopicBinding,
        page: int = 0,
        prefix: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        return build_resume_prompt(
            topic_key=make_topic_key(chat_id, thread_id),
            binding=binding,
            bound_map=self.store.list_bound_conversations(),
            db_path=self.db_path,
            page_size=PAGE_SIZE,
            page=page,
            prefix=prefix,
        )

    def _handle_bind(self, chat_id: int, thread_id: int | None, query: str) -> str:
        proj, real_path, err = resolve_bind_target(
            query,
            self.config.project_roots,
            projects_dir=self.projects_dir,
        )
        if err or proj is None or real_path is None:
            return err or "绑定失败。"
        topic_key = make_topic_key(chat_id, thread_id)
        self._reset_topic_runtime(topic_key)
        self.store.bind(
            chat_id,
            thread_id,
            TopicBinding(project_id=proj.id, project_name=proj.name, project_path=real_path),
        )
        return (
            f"✅ 绑定成功:\n**项目**: `{proj.name}`\n**目录**: `{real_path}`\n"
            f"请点击 `💬 选择会话` 选择历史会话，或点击 `➕ 新建会话` 创建。"
        )

    def _dispatch_worker(
        self,
        worker: Callable[[], None],
        spawn_worker: Callable[[Callable[[], None]], None] | None,
    ) -> None:
        if spawn_worker is not None:
            spawn_worker(worker)
            return

        def _wrapped() -> None:
            cur = threading.current_thread()
            try:
                worker()
            finally:
                with self._workers_lock:
                    self._workers.discard(cur)

        t = threading.Thread(target=_wrapped, daemon=True)
        with self._workers_lock:
            self._workers.add(t)
        t.start()

    @staticmethod
    def _format_whoami(user_id: int | None, chat_id: int, thread_id: int | None) -> str:
        return format_whoami(user_id, chat_id, thread_id)

    def _help_text(self, chat_id: int, thread_id: int | None = None) -> str:
        return help_text(self.config.is_command_only_chat(chat_id, thread_id))
