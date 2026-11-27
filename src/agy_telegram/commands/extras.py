"""技能、MCP 的只读摘要及独立的一次性旁路问答。"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path


def _inline(value: str) -> str:
    """将本地元数据整理为单行 Markdown 文本。"""
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", " ".join(value.split()))


def _skill_metadata(path: Path) -> dict[str, str]:
    """读取 frontmatter 的简单文本字段（含 YAML 折叠/多行文本）。"""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    fields: dict[str, str] = {}
    current = ""
    for line in lines[1:]:
        if line.strip() in ("---", "..."):
            break
        if line[:1].isspace() and current:
            fields[current] += " " + line.strip()
            continue
        current = ""
        match = re.match(r"^(name|description):\s*(.*)$", line)
        if not match:
            continue
        key, value = match.groups()
        current = key
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            value = ""
        elif value.startswith('"') and value.endswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                value = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        fields[key] = value
    return fields


def list_skills_summary(project_path: str) -> str:
    """只读列举项目、插件与内置技能名称，不输出长描述。"""
    home = Path.home() / ".gemini"
    roots = (
        ("项目", Path(project_path).expanduser() / ".agents" / "skills"),
        ("插件", home / "config" / "plugins"),
        ("内置", home / "antigravity-cli" / "builtin" / "skills"),
    )
    lines: list[str] = []
    seen: set[str] = set()
    for label, root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("SKILL.md")):
            fields = _skill_metadata(path)
            name = (fields.get("name") or path.parent.name).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            lines.append(f"- **{_inline(name)}**（{label}）")
    return "\n".join(lines) or "未找到技能。"


def list_mcp_summary(project_path: str) -> str:
    """只读列举 MCP 服务名称，不输出详细工具列表或环境变量。"""
    project = Path(project_path).expanduser()
    roots = (
        ("全局", Path.home() / ".gemini" / "antigravity-cli" / "mcp"),
        ("项目", project / ".agents" / "mcp"),
        ("项目", project / ".gemini" / "mcp"),
        ("项目", project / ".gemini" / "antigravity-cli" / "mcp"),
        ("项目", project / ".gemini" / "config" / "mcp"),
    )
    lines: list[str] = []
    seen: set[Path] = set()
    for label, root in roots:
        if not root.is_dir():
            continue
        for server in sorted(root.iterdir()):
            if not server.is_dir() or server.resolve() in seen:
                continue
            seen.add(server.resolve())
            lines.append(f"- **{_inline(server.name)}**（{label}）")
    return "\n".join(lines) or "未找到 MCP 服务。"


def list_agents_summary(project_path: str) -> str:
    """只读列举项目、插件与内置自定义 Agent 名称，不输出长描述。"""
    home = Path.home() / ".gemini"
    roots = (
        ("项目", Path(project_path).expanduser() / ".agents" / "agents"),
        ("项目", Path(project_path).expanduser() / ".gemini" / "agents"),
        ("插件", home / "config" / "plugins"),
        ("内置", home / "antigravity-cli" / "builtin" / "agents"),
    )
    lines: list[str] = []
    seen: set[str] = set()
    for label, root in roots:
        if not root.is_dir():
            continue
        patterns = ("*.md", "*.yaml", "*.yml")
        files = sorted({p for pat in patterns for p in root.rglob(pat) if p.is_file() and (root.name != "plugins" or "agents" in p.parts)})
        for path in files:
            fields = _skill_metadata(path)
            name = (fields.get("name") or path.stem).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            lines.append(f"- **{_inline(name)}**（{label}）")
    return "\n".join(lines) or "未找到自定义 Agent。"


def run_btw_question(
    prompt: str,
    *,
    project_path: str,
    project_id: str,
    agy_bin: str = "agy",
    model: str = "",
    effort: str = "",
    timeout_seconds: float = 90.0,
) -> str:
    """启动独立 plan 问答；调用方可并发执行，不复用主会话。"""
    if not prompt.strip():
        return "请提供问题。"
    command = [agy_bin, "--print", prompt, "--output-format", "text",
               "--mode", "plan", "--disable-slash-commands"]
    if model:
        command.extend(["--model", model])
    if effort:
        command.extend(["--effort", effort])
    env = os.environ.copy()
    env["AGY_LAUNCH_CWD"] = str(Path(project_path).expanduser().resolve())
    env["AGY_LAUNCH_PROJECT_ID"] = project_id
    try:
        result = subprocess.run(
            command, cwd=env["AGY_LAUNCH_CWD"], env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_seconds, check=False,
        )
    except subprocess.TimeoutExpired:
        return "旁路问答超时。"
    except OSError:
        return "无法执行旁路问答，请检查 agy 路径与项目目录。"
    if result.returncode:
        return f"旁路问答失败（退出码 {result.returncode}）。"
    return result.stdout.strip() or "旁路问答未返回内容。"
