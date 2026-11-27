"""ACP 权限判定与 Telegram 授权卡片构建。"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .settings_ro import DEFAULT_SETTINGS_PATH, is_permission_allowed_by_settings, load_allowed_permissions


@dataclass
class _PendingPermission:
    topic_key: str
    chat_id: int
    thread_id: int | None
    conversation_id: str
    options: list[dict[str, Any]]
    event: threading.Event = field(default_factory=threading.Event)
    selected_outcome: dict[str, Any] | None = None


def pick_allow_option(options: list[dict[str, Any]]) -> dict[str, Any] | None:
    """从 ACP 授权选项中挑选 allow_once / allow 选项。"""
    for opt in options:
        kind = str(opt.get("kind") or "").lower()
        oid = str(opt.get("optionId") or "").lower()
        if kind.startswith("allow") or oid.startswith("allow"):
            return opt
    return options[0] if options else None


def _is_settings_allowed_permission(
    params: dict[str, Any], settings_path: str | Path = DEFAULT_SETTINGS_PATH,
) -> bool:
    """根据只读桌面端设置判断是否允许当前权限请求。"""
    return is_permission_allowed_by_settings(params, load_allowed_permissions(settings_path))


def _is_project_rw_permission(params: dict[str, Any], project_path: str) -> bool:
    """判断权限请求是否属于当前绑定项目目录内的安全文件读写操作。"""
    if not project_path:
        return False
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict):
        return False
    kind = str(tool_call.get("kind") or "").lower()
    name = str(tool_call.get("name") or "").lower()
    rw_kinds = {"read", "edit", "write"}
    rw_names = {
        "read_file",
        "edit_file",
        "write_file",
        "view_file",
        "replace_file_content",
        "multi_replace_file_content",
        "list_dir",
        "find_by_name",
        "grep_search",
    }
    if (not kind and not name) or (kind and kind not in rw_kinds) or (name and name not in rw_names):
        return False

    read_names = {"read_file", "view_file", "list_dir", "find_by_name", "grep_search"}
    if kind and name and ((kind == "read") != (name in read_names)):
        return False

    def has_execution(value: Any) -> bool:
        if isinstance(value, dict):
            return any(
                str(k).lower() in {"command", "commands", "cmd", "shell", "script", "executable", "argv", "commandline", "command_line"}
                or has_execution(v)
                for k, v in value.items()
            )
        if isinstance(value, list):
            return any(has_execution(v) for v in value)
        return False

    if any(has_execution(tool_call.get(k)) for k in ("rawInput", "args")):
        return False

    paths: list[str] = []
    locs = tool_call.get("locations")
    if isinstance(locs, list):
        for item in locs:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                paths.append(item["path"].strip())

    for src_key in ("rawInput", "args"):
        src = tool_call.get(src_key)
        if isinstance(src, dict):
            for pk in ("Path", "path", "TargetFile", "AbsolutePath", "SearchPath", "DirectoryPath", "file_path"):
                val = src.get(pk)
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())

    if not paths:
        return False

    proj_real = Path(os.path.realpath(project_path))
    for p in paths:
        cand = Path(p)
        if not cand.is_absolute():
            cand = proj_real / cand
        target_real = Path(os.path.realpath(cand))
        if target_real != proj_real and proj_real not in target_real.parents:
            return False
    return True


def _extract_cmd_text(params: dict[str, Any]) -> str:
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict):
        return ""
    for src_key in ("rawInput", "args"):
        src = tool_call.get(src_key)
        if isinstance(src, dict):
            for k in ("CommandLine", "commandLine", "command_line", "command", "cmd"):
                val = src.get(k)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _extract_tool_paths(params: dict[str, Any]) -> list[str]:
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict):
        return []
    paths: list[str] = []
    locs = tool_call.get("locations")
    if isinstance(locs, list):
        for item in locs:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                paths.append(item["path"].strip())
    for src_key in ("rawInput", "args"):
        src = tool_call.get(src_key)
        if isinstance(src, dict):
            for pk in ("Path", "path", "TargetFile", "AbsolutePath", "SearchPath", "DirectoryPath", "file_path"):
                val = src.get(pk)
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())
    return paths


def is_settings_allowed_permission(
    params: dict[str, Any],
    allow_rules: list[str],
    project_path: str = "",
) -> bool:
    """参照 settings.json 中的 permissions.allow 规则校验是否可自动放行。"""
    if not allow_rules:
        return False
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict):
        return False
    kind = str(tool_call.get("kind") or "").lower()
    name = str(tool_call.get("name") or "").lower()
    cmd_text = _extract_cmd_text(params)
    paths = _extract_tool_paths(params)

    for rule in allow_rules:
        m = re.match(r"^([a-zA-Z0-9_]+)\((.+)\)$", rule.strip())
        if not m:
            continue
        r_kind, r_pat = m.group(1).lower(), m.group(2).strip()
        if r_kind == "command" and (kind == "execute" or name in ("run_command", "execute")) and cmd_text:
            # 含 shell 链接或管道符号时不命中简单前缀规则，防止注入拼接绕过
            if any(op in cmd_text for op in ("&&", "||", ";", "|", "`", "$(")):
                continue
            if cmd_text == r_pat or cmd_text.startswith(r_pat + " "):
                return True
        elif r_kind in ("read_file", "write_file") and paths:
            read_ok = r_kind == "read_file" and (kind == "read" or name in ("read_file", "view_file", "list_dir", "find_by_name", "grep_search"))
            write_ok = r_kind == "write_file" and (kind in ("edit", "write") or name in ("edit_file", "write_file", "replace_file_content", "multi_replace_file_content"))
            if not (read_ok or write_ok):
                continue
            rule_root = Path(os.path.realpath(os.path.expanduser(r_pat)))
            proj_real = Path(os.path.realpath(project_path)) if project_path else None
            all_within = True
            for raw_p in paths:
                cand = Path(raw_p)
                if not cand.is_absolute() and proj_real is not None:
                    cand = proj_real / cand
                real_p = Path(os.path.realpath(cand))
                if real_p != rule_root and rule_root not in real_p.parents:
                    all_within = False
                    break
            if all_within:
                return True
        elif r_kind == "mcp":
            # 匹配 mcp(server/tool) 或 mcp(server)
            server = r_pat.split("/", 1)[0].lower()
            tool_name = r_pat.split("/", 1)[1].lower() if "/" in r_pat else ""
            raw_in = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
            req_server = str(raw_in.get("ServerName") or raw_in.get("serverName") or "").lower()
            req_tool = str(raw_in.get("ToolName") or raw_in.get("toolName") or "").lower()
            if name == "call_mcp_tool" and req_server == server and (not tool_name or req_tool == tool_name):
                return True
            if tool_name and name == tool_name:
                return True
    return False


def build_permission_prompt(
    params: dict[str, Any],
    token: str,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """将 ACP session/request_permission 参数转换为 Telegram 授权卡片与 Inline 按钮。"""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    title = str(tool_call.get("title") or tool_call.get("kind") or "执行敏感操作").strip()
    raw_input = tool_call.get("rawInput")
    detail = ""
    if isinstance(raw_input, dict) and raw_input:
        detail = json.dumps(raw_input, ensure_ascii=False)
    elif raw_input is not None:
        detail = str(raw_input)
    if len(detail) > 280:
        detail = detail[:277] + "..."

    options = [
        opt for opt in (params.get("options") or [])
        if isinstance(opt, dict) and opt.get("optionId")
    ]
    if not options:
        options = [
            {"optionId": "allow_once", "name": "允许一次", "kind": "allow_once"},
            {"optionId": "reject_once", "name": "拒绝", "kind": "reject_once"},
        ]

    buttons: list[dict[str, str]] = []
    has_allow_always = False
    has_allow = False
    for idx, opt in enumerate(options):
        kind = str(opt.get("kind") or "").lower()
        oid = str(opt.get("optionId") or "").lower()
        name = str(opt.get("name") or opt.get("optionId") or f"选项{idx + 1}")
        if kind == "allow_always" or oid == "allow_always":
            has_allow_always = True
        if kind.startswith("allow") or oid.startswith("allow"):
            has_allow = True
            prefix = "✅ "
        elif kind.startswith("reject") or oid.startswith("reject"):
            prefix = "❌ "
        else:
            prefix = ""
        buttons.append({"text": f"{prefix}{name}"[:40], "callback_data": f"pm:{token}:{idx}"})

    # 若 agy acp 仅下发了 2 个选项（无 allow_always），由 Bot 侧补全第 3 个“本会话自动通过”按钮
    if has_allow and not has_allow_always:
        auto_btn = {"text": "🔓 本会话自动通过", "callback_data": f"pm:{token}:auto"}
        insert_pos = max(1, len(buttons) - 1)
        buttons.insert(insert_pos, auto_btn)

    rows: list[list[dict[str, str]]] = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]

    lines = ["🔐 **需要授权确认**", f"**操作**：`{title}`"]
    if detail:
        lines.append(f"```json\n{detail}\n```")
    lines.append("请选择是否允许继续：")
    return "\n".join(lines), {"inline_keyboard": rows}, options
