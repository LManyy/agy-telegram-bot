"""只读读取桌面端默认模型及权限白名单，异常时默认拒绝。"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS_PATH = Path.home() / ".gemini/antigravity-cli/settings.json"
_RULE = re.compile(r"(command|read_file|write_file|mcp)\(([^\n\r]+)\)")
_UNSAFE_COMMAND = re.compile(r"[;&|`$<>\n\r\x00(){}]|\\\n")
_MODELS = {
    "gemini 4 hydrogen": "gemini-4-hydrogen",
    "gemini 4 neon": "gemini-4-neon",
    "gemini 4 carbon": "gemini-4-carbon",
    "gemini 4 argon": "gemini-4-argon",
    "gemini 3.8 flash": "gemini-3.8-flash",
    "claude opus 5.5": "claude-opus-5-5",
    "claude sonnet 5.5": "claude-sonnet-5-5",
    "gpt-oss 120b": "gpt-oss-120b-medium",
}


def _read_settings(settings_path: str | Path) -> dict[str, Any]:
    """仅读取 JSON 对象，文件缺失、损坏或无法读取时返回空对象。"""
    try:
        with Path(settings_path).expanduser().open(encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RuntimeError, RecursionError):
        return {}


def parse_pc_default_model(settings_path: str | Path = DEFAULT_SETTINGS_PATH) -> tuple[str, str]:
    """将桌面端模型显示名称映射为 ACP 模型及思考强度。"""
    value = _read_settings(settings_path).get("model")
    if not isinstance(value, str):
        return "", ""
    match = re.fullmatch(r"\s*(.*?)\s*\((low|medium|high|xhigh|extra)\)\s*", value, re.I)
    if not match:
        return "", ""
    model = _MODELS.get(match[1].strip().lower(), "")
    level = match[2].lower()
    return (model, "xhigh" if level == "extra" else level) if model else ("", "")


def load_allowed_permissions(settings_path: str | Path = DEFAULT_SETTINGS_PATH) -> list[str]:
    """读取权限允许列表，仅保留格式正确的字符串规则。"""
    settings = _read_settings(settings_path)
    permissions = settings.get("permissions", {})
    rules = permissions.get("allow", []) if isinstance(permissions, dict) else []
    rules = settings.get("allowedPermissions", rules)
    if not isinstance(rules, list):
        return []
    return [rule for rule in rules if isinstance(rule, str) and _RULE.fullmatch(rule)]


def _command_tokens(command: str) -> list[str]:
    """拒绝 shell 控制符后进行命令分词。"""
    if _UNSAFE_COMMAND.search(command):
        return []
    try:
        return shlex.split(command)
    except ValueError:
        return []


def is_permission_allowed_by_settings(params: dict[str, Any], rules: list[str]) -> bool:
    """严格匹配命令、文件路径或 MCP 规则，无法确认时拒绝。"""
    tool = params.get("toolCall")
    if not isinstance(tool, dict):
        return False
    name = tool.get("name", "")
    kind = tool.get("kind", "")
    sources = [tool[key] for key in ("rawInput", "args") if isinstance(tool.get(key), dict)]
    commands: list[str] = []
    paths: list[str] = []
    execution_keys = {"command", "commands", "cmd", "shell", "script", "executable", "argv", "commandline", "command_line"}

    def collect(value: Any) -> bool:
        """拒绝嵌套执行字段，收集明确的命令与路径。"""
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key).lower() in execution_keys:
                    if key not in ("command", "Command", "cmd") or not isinstance(item, str):
                        return False
                    commands.append(item)
                elif key in ("Path", "path", "TargetFile", "AbsolutePath", "SearchPath", "DirectoryPath", "file_path", "directory"):
                    if not isinstance(item, str) or not item.strip():
                        return False
                    paths.append(item)
                elif isinstance(item, (dict, list)) and not collect(item):
                    return False
        elif isinstance(value, list):
            return all(collect(item) for item in value)
        return True

    if not all(collect(source) for source in sources):
        return False
    locations = tool.get("locations", [])
    if not isinstance(locations, list):
        return False
    for location in locations:
        if not isinstance(location, dict) or not isinstance(location.get("path"), str):
            return False
        paths.append(location["path"])
    parsed = [match for rule in rules if isinstance(rule, str) and (match := _RULE.fullmatch(rule))]
    if commands:
        if kind not in ("", "execute") or name not in ("", "command", "run_command", "run_shell_command", "execute_command", "shell"):
            return False
        prefixes = [_command_tokens(match[2]) for match in parsed if match[1] == "command"]
        return all(tokens and any(prefix and tokens[:len(prefix)] == prefix for prefix in prefixes)
                   for command in commands for tokens in [_command_tokens(command)])
    read_names = {"read_file", "view_file", "list_dir", "find_by_name", "grep_search"}
    write_names = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content"}
    category = "read_file" if name in read_names else "write_file" if name in write_names else ""
    if category:
        if kind and kind not in ({"read"} if category == "read_file" else {"edit", "write"}):
            return False
        if not paths:
            return False
        try:
            roots = [Path(os.path.realpath(Path(match[2]).expanduser())) for match in parsed
                     if match[1] == category and Path(match[2]).expanduser().is_absolute()]
            targets = [Path(os.path.realpath(Path(path).expanduser())) for path in paths
                       if path and Path(path).expanduser().is_absolute()]
            return len(targets) == len(paths) and all(any(target == root or root in target.parents for root in roots) for target in targets)
        except (OSError, ValueError, RuntimeError):
            return False
    if kind not in ("", "other") or paths:
        return False
    server = tool.get("server") or tool.get("serverName")
    mcp_tool = tool.get("tool") or tool.get("toolName")
    identity = f"{server}/{mcp_tool}" if isinstance(server, str) and isinstance(mcp_tool, str) else name
    return isinstance(identity, str) and "/" in identity and any(match[1] == "mcp" and match[2] == identity for match in parsed)
