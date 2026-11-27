"""配置加载与白名单鉴权（支持 chat_id 与 chat_id:topic_id 粒度规则）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agy-telegram" / "config.json"
DEFAULT_STATE_FILE = Path.home() / ".config" / "agy-telegram" / "topics.json"
DEFAULT_AUTO_DELETE_FILE = Path.home() / ".config" / "agy-telegram" / "auto_delete.json"
DEFAULT_PROJECT_ROOTS = ["/work/Projects", "/vault/Projects"]


def _normalize_scope_key(raw_key: object) -> str:
    text = str(raw_key).strip()
    if ":" in text:
        cid_str, tid_str = text.split(":", 1)
        return f"{int(cid_str)}:{int(tid_str)}"
    return str(int(text))


@dataclass(frozen=True)
class BotConfig:
    bot_token: str
    allow_user_ids: frozenset[int] = field(default_factory=frozenset)
    allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)
    command_only_targets: frozenset[str] = field(default_factory=frozenset)
    project_roots: tuple[str, ...] = tuple(DEFAULT_PROJECT_ROOTS)
    state_file: Path = DEFAULT_STATE_FILE
    auto_delete_file: Path = DEFAULT_AUTO_DELETE_FILE
    auto_delete_chats: dict[str, int] = field(default_factory=dict)
    command_auto_delete_seconds: int = 1800
    poll_timeout_seconds: int = 30

    def is_authorized(self, user_id: int | None, chat_id: int | None) -> bool:
        if user_id is None or not self.allow_user_ids:
            return False
        if user_id not in self.allow_user_ids:
            return False
        if self.allowed_chat_ids and (chat_id is None or chat_id not in self.allowed_chat_ids):
            return False
        return True

    def is_command_only_chat(self, chat_id: int | None, thread_id: int | None = None) -> bool:
        if chat_id is None:
            return False
        if str(chat_id) in self.command_only_targets:
            return True
        topic_key = f"{chat_id}:{thread_id if thread_id is not None else 0}"
        return topic_key in self.command_only_targets


def resolve_config_path(explicit: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser()
    env_path = os.environ.get("AGY_TG_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH


def load_config(path: str | Path | None = None) -> BotConfig:
    cfg_path = resolve_config_path(path)
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"未找到配置文件: {cfg_path}\n"
            f"请先复制 config.example.json 并填入 botToken 与 allowUserIds。"
        )

    with open(cfg_path, "r", encoding="utf-8") as fp:
        raw = json.load(fp)
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件根节点必须是 JSON 对象: {cfg_path}")

    token = str(raw.get("botToken") or "").strip()
    if not token or token == "YOUR_TELEGRAM_BOT_TOKEN":
        raise ValueError(f"请在 {cfg_path} 中填写有效的 botToken。")

    allow_users = frozenset(int(x) for x in (raw.get("allowUserIds") or []))
    allowed_chats = frozenset(int(x) for x in (raw.get("allowedChatIds") or []))
    command_only_targets = frozenset(
        _normalize_scope_key(x) for x in (raw.get("commandOnlyChatIds") or [])
    )
    roots_raw = raw.get("projectRoots")
    roots = (
        tuple(str(x) for x in roots_raw if x)
        if isinstance(roots_raw, list)
        else tuple(DEFAULT_PROJECT_ROOTS)
    )
    state_raw = str(raw.get("stateFile") or DEFAULT_STATE_FILE).strip()
    auto_del_raw = str(raw.get("autoDeleteFile") or DEFAULT_AUTO_DELETE_FILE).strip()
    auto_del_chats: dict[str, int] = {}
    raw_del_map = raw.get("autoDeleteChats") or {}
    if isinstance(raw_del_map, dict):
        for k, v in raw_del_map.items():
            ttl = int(v)
            if ttl > 0:
                auto_del_chats[_normalize_scope_key(k)] = ttl

    poll_timeout = max(5, min(60, int(raw.get("pollTimeoutSeconds") or 30)))
    cmd_del_raw = raw.get("commandAutoDeleteSeconds", 1800)
    command_auto_delete = max(0, int(cmd_del_raw))

    return BotConfig(
        bot_token=token,
        allow_user_ids=allow_users,
        allowed_chat_ids=allowed_chats,
        command_only_targets=command_only_targets,
        project_roots=roots,
        state_file=Path(os.path.expanduser(state_raw)),
        auto_delete_file=Path(os.path.expanduser(auto_del_raw)),
        auto_delete_chats=auto_del_chats,
        command_auto_delete_seconds=command_auto_delete,
        poll_timeout_seconds=poll_timeout,
    )
