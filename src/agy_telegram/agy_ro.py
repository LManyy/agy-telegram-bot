"""对 agy 本地项目配置与会话数据库的只读访问与 projectRoots 校验。"""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

PROJECTS_DIR = Path.home() / ".gemini" / "config" / "projects"
CLI_DB_PATH = Path.home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
LEGACY_DB_PATH = Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"
DB_PATH = CLI_DB_PATH if CLI_DB_PATH.is_file() else LEGACY_DB_PATH
SETTINGS_PATH = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
DEFAULT_PROJECT_ID = "default-cli-project"

_MODEL_NAME_MAP: dict[str, str] = {
    "gemini 4 neon": "gemini-4-neon",
    "gemini 4 carbon": "gemini-4-carbon",
    "gemini 4 argon": "gemini-4-argon",
    "gemini 4 hydrogen": "gemini-4-hydrogen",
    "orchestrator (neon)": "gemini-pro-orchestrator-neon",
    "orchestrator (carbon)": "gemini-pro-orchestrator",
    "orchestrator (argon)": "gemini-pro-orchestrator-argon",
    "gemini 3.8 flash": "gemini-3.8-flash",
    "claude opus 5.5": "claude-opus-5-5",
    "claude sonnet 5.5": "claude-sonnet-5-5",
    "gpt-oss 120b (medium)": "gpt-oss-120b-medium",
}


def load_agy_settings(settings_path: Path = SETTINGS_PATH) -> dict:
    """只读读取本地 agy settings.json；不存在或格式异常时返回空字典。"""
    if not settings_path.is_file():
        return {}
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def parse_pc_default_model(model_display: str) -> tuple[str, str]:
    """将 PC 端 settings.json 模型名称（如 'Gemini 4 Hydrogen (Medium)'）映射为 (model_id, thought_level)。"""
    raw = (model_display or "").strip()
    if not raw:
        return "", ""
    low = raw.lower()
    if low in _MODEL_NAME_MAP:
        return _MODEL_NAME_MAP[low], ""
    effort = ""
    base = raw
    for suffix, lvl in ((" (Extra)", "xhigh"), (" (XHigh)", "xhigh"), (" (High)", "high"), (" (Medium)", "medium"), (" (Low)", "low")):
        if low.endswith(suffix.lower()):
            effort = lvl
            base = raw[: -len(suffix)].strip()
            break
    model_id = _MODEL_NAME_MAP.get(base.lower(), "")
    if not model_id and re.match(r"^[a-z0-9][a-z0-9._-]+$", base, re.I):
        model_id = base.lower()
    return model_id, effort


def load_allow_rules(settings_path: Path = SETTINGS_PATH) -> list[str]:
    """只读读取 settings.json 中的 permissions.allow 白名单规则列表。"""
    data = load_agy_settings(settings_path)
    perms = data.get("permissions")
    if not isinstance(perms, dict):
        return []
    allow = perms.get("allow")
    if not isinstance(allow, list):
        return []
    return [str(item).strip() for item in allow if isinstance(item, str) and item.strip()]


@dataclass(frozen=True)
class AgyProject:
    id: str
    name: str
    paths: tuple[str, ...]


def _parse_file_uri(uri: str) -> str:
    if not uri.startswith("file://"):
        return uri
    return unquote(urlparse(uri).path)


def load_projects(projects_dir: Path = PROJECTS_DIR) -> dict[str, AgyProject]:
    """只读加载所有本地 agy 项目配置。"""
    result: dict[str, AgyProject] = {}
    if not projects_dir.is_dir():
        return result

    for file_path in sorted(glob.glob(str(projects_dir / "*.json"))):
        try:
            with open(file_path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except Exception:
            continue
        pid = str(data.get("id") or Path(file_path).stem)
        name = str(data.get("name") or pid)
        resources = (data.get("projectResources") or {}).get("resources") or []
        paths = tuple(
            _parse_file_uri(str(r.get("folderUri", "")))
            for r in resources
            if isinstance(r, dict) and r.get("folderUri")
        )
        result[pid] = AgyProject(id=pid, name=name, paths=paths)
    return result


def _read_varint(buf: bytes, idx: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while idx < len(buf):
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
    return val, idx


def _parse_proto_bytes_fields(raw: bytes) -> dict[int, list[bytes]]:
    """只读解析 protobuf 字节字段（wire type 2）。"""
    fields: dict[int, list[bytes]] = {}
    idx = 0
    length = len(raw)
    while idx < length:
        tag, idx = _read_varint(raw, idx)
        field = tag >> 3
        wire = tag & 7
        if wire == 0:
            _, idx = _read_varint(raw, idx)
        elif wire == 2:
            ln, idx = _read_varint(raw, idx)
            if ln < 0 or idx + ln > length:
                break
            fields.setdefault(field, []).append(raw[idx : idx + ln])
            idx += ln
        elif wire == 1:
            idx += 8
        elif wire == 5:
            idx += 4
        else:
            break
    return fields


def _extract_proto_title(raw: bytes | None) -> str:
    """从 raw_summary protobuf 提取标题（优先用户手动重命名 field 15->1，再回退 field 1）。"""
    if not raw:
        return ""
    fields = _parse_proto_bytes_fields(raw)
    for sub_blob in fields.get(15, []):
        sub_fields = _parse_proto_bytes_fields(sub_blob)
        for val in sub_fields.get(1, []):
            text = val.decode("utf-8", errors="replace").strip()
            if text:
                return text
    for val in fields.get(1, []):
        text = val.decode("utf-8", errors="replace").strip()
        if text:
            return text
    return ""


def _normalize_display_title(raw_title: str, max_title_len: int = 36) -> str:
    display = " ".join((raw_title or "").strip().splitlines()).strip()
    if not display:
        return "(无标题)"
    if "会话主题为「" in display and "」" in display:
        display = display.split("「", 1)[1].split("」", 1)[0].strip() or display
    if len(display) > max_title_len:
        display = display[: max_title_len - 3] + "..."
    return display


def _load_fts_titles(conn: sqlite3.Connection) -> dict[str, str]:
    """只读从 conversations_fts 读取索引标题（若表存在）。"""
    titles: dict[str, str] = {}
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE name = 'conversations_fts' LIMIT 1")
        if cur.fetchone() is None:
            return titles
        for cid, title in cur.execute("SELECT conversation_id, title FROM conversations_fts WHERE title != ''"):
            if cid and title:
                titles[str(cid)] = str(title).strip()
    except Exception:
        pass
    return titles


def get_conversation_title(
    conversation_id: str,
    db_path: Path = DB_PATH,
    max_title_len: int = 48,
) -> str:
    """只读获取单个会话的最新真实标题（无匹配返回空字符串）。"""
    if not conversation_id or not db_path.is_file():
        return ""
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT title, raw_summary FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (conversation_id,),
            )
            row = cur.fetchone()
            if not row:
                return ""
            title, raw = row
            cand = (title or "").strip()
            if not cand:
                fts_titles = _load_fts_titles(conn)
                cand = fts_titles.get(conversation_id, "")
            if not cand:
                cand = _extract_proto_title(raw)
            if not cand:
                return ""
            return _normalize_display_title(cand, max_title_len=max_title_len)
    except Exception:
        return ""


def _format_local_time(ts_str: str) -> str:
    if not ts_str or ts_str.startswith("0001-01-01"):
        return "未知时间"
    try:
        s = ts_str.replace("Z", "+00:00")
        if "." in s:
            head, tail = s.split(".", 1)
            tz_pos = next((i for i, c in enumerate(tail) if c in "+-"), len(tail))
            frac = tail[:tz_pos][:6].ljust(6, "0")
            s = f"{head}.{frac}{tail[tz_pos:]}"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ts_str[:16]


def load_conversations(
    db_path: Path = DB_PATH,
    max_title_len: int = 36,
) -> tuple[dict[str, list[dict]], str | None]:
    """按 project_id 分组只读加载所有顶层会话。"""
    grouped: dict[str, list[dict]] = {}
    if not db_path.is_file():
        return grouped, "会话数据库不存在"

    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            fts_titles = _load_fts_titles(conn)
            cur = conn.cursor()
            cur.execute(
                """
                SELECT conversation_id, title, step_count, project_id,
                       workspace_uris, last_modified_time, raw_summary
                FROM conversation_summaries
                WHERE parent_conversation_id = ''
                ORDER BY last_modified_time DESC
                """
            )
            for cid, title, steps, pid, ws_json, mtime, raw in cur.fetchall():
                raw_title = (title or "").strip() or fts_titles.get(cid, "") or _extract_proto_title(raw)
                display_title = _normalize_display_title(raw_title, max_title_len=max_title_len)

                workspaces: list[str] = []
                try:
                    for uri_item in json.loads(ws_json or "[]"):
                        workspaces.append(_parse_file_uri(str(uri_item)))
                except Exception:
                    pass

                grouped.setdefault(pid or "", []).append(
                    {
                        "id": cid,
                        "title": display_title,
                        "steps": int(steps or 0),
                        "time": _format_local_time(mtime or ""),
                        "workspaces": workspaces,
                    }
                )
        return grouped, None
    except Exception as exc:
        return grouped, f"读取会话数据库失败: {exc}"


def list_bindable_projects(
    project_roots: tuple[str, ...],
    projects_dir: Path = PROJECTS_DIR,
) -> list[AgyProject]:
    """返回所有位于受控 projectRoots 下的可绑定项目（按名称排序）。"""
    projects = load_projects(projects_dir)
    items: list[AgyProject] = []
    for pid, proj in projects.items():
        if pid == DEFAULT_PROJECT_ID or not proj.paths:
            continue
        if any(
            is_valid_project_root(p, project_roots) and Path(os.path.realpath(p)).name == proj.name
            for p in proj.paths
        ):
            items.append(proj)
    return sorted(items, key=lambda p: p.name.lower())


def list_project_conversations(
    project_id: str,
    db_path: Path = DB_PATH,
    include_empty: bool = False,
) -> list[dict]:
    """只读返回指定项目下的会话列表（按最近修改时间倒序）。"""
    grouped, _ = load_conversations(db_path=db_path, max_title_len=32)
    items = grouped.get(project_id, [])
    if include_empty:
        return items
    return [c for c in items if c["steps"] > 0]


def conversation_db_exists(conversation_id: str, db_path: Path = DB_PATH) -> bool | None:
    """检查 conversations/<cid>.db 是否存在；若 conversations 目录不存在则返回 None。"""
    if not conversation_id:
        return None
    conv_dir = db_path.parent / "conversations"
    if not conv_dir.is_dir():
        return None
    return (conv_dir / f"{conversation_id}.db").is_file()


def conversation_exists(
    conversation_id: str,
    db_path: Path = DB_PATH,
    project_id: str | None = None,
) -> bool | None:
    """只读检查指定会话是否仍存在于本地数据库且归属有效；无法读取时返回 None。"""
    if not conversation_id or not db_path.is_file():
        return None
    if conversation_db_exists(conversation_id, db_path=db_path) is False:
        return False
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    for attempt in range(2):
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT project_id FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                    (conversation_id,),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                if project_id:
                    return str(row[0] or "") == project_id
                return True
        except sqlite3.OperationalError:
            if attempt == 0:
                time.sleep(0.05)
                continue
            return None
        except Exception:
            return None
    return None


def _clean_user_transcript_text(raw: str) -> str:
    text = raw.strip()
    start_tag = "<USER_REQUEST>"
    end_tag = "</USER_REQUEST>"
    if start_tag in text and end_tag in text:
        text = text.split(start_tag, 1)[1].split(end_tag, 1)[0].strip()
    return text


def get_recent_qa(
    conversation_id: str,
    limit: int = 5,
    brain_roots: tuple[Path, ...] | None = None,
) -> list[tuple[str, str]]:
    """只读从本地 transcript.jsonl 提取最近 limit 轮（正序）用户问题与助手回复。"""
    if not conversation_id or limit <= 0:
        return []
    roots = brain_roots or (
        Path.home() / ".gemini" / "antigravity-cli" / "brain",
        Path.home() / ".gemini" / "antigravity" / "brain",
    )
    transcript_path: Path | None = None
    for root in roots:
        cand = root / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
        if cand.is_file():
            transcript_path = cand
            break
    if transcript_path is None:
        return []

    full_records: dict[int, dict] | None = None

    def restore_content(obj: dict, line_number: int) -> dict:
        nonlocal full_records
        if "truncated_fields" not in obj and "<truncated " not in str(obj.get("content") or ""):
            return obj
        if full_records is None:
            full_records = {}
            try:
                with transcript_path.with_name("transcript_full.jsonl").open(
                    "r", encoding="utf-8", errors="replace"
                ) as full_fp:
                    for number, raw in enumerate(full_fp, 1):
                        try:
                            record = json.loads(raw)
                        except (ValueError, TypeError):
                            continue
                        if isinstance(record, dict):
                            full_records[number] = record
            except OSError:
                pass
        candidate = full_records.get(line_number)
        # 有稳定标识时优先匹配，避免两份日志行数不一致时串入其他回复。
        for key in ("id", "step_id", "step_index", "index", "timestamp"):
            if obj.get(key) is not None:
                matches = [record for record in full_records.values()
                           if record.get(key) == obj[key] and record.get("type") == obj.get("type")]
                if len(matches) == 1:
                    candidate = matches[0]
                    break
                if candidate is not None and candidate.get(key) != obj[key]:
                    candidate = None
        if (candidate is not None and candidate.get("type") == obj.get("type")
                and isinstance(candidate.get("content"), str)
                and "<truncated " not in candidate["content"]):
            return {**obj, "content": candidate["content"]}
        return obj

    qa_list: list[list[str]] = []
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fp:
            for line_number, line in enumerate(fp, 1):
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                obj = restore_content(obj, line_number)
                etype = obj.get("type")
                if etype == "USER_INPUT":
                    content = str(obj.get("content") or "").strip()
                    if content:
                        qa_list.append([_clean_user_transcript_text(content), ""])
                elif etype == "PLANNER_RESPONSE":
                    content = str(obj.get("content") or "").strip()
                    if content:
                        if not qa_list:
                            qa_list.append(["", content])
                        else:
                            qa_list[-1][1] = content
    except Exception:
        return []

    return [(q, a) for q, a in qa_list[-limit:]]


def get_last_qa(
    conversation_id: str,
    brain_roots: tuple[Path, ...] | None = None,
) -> tuple[str, str] | None:
    """只读从本地 transcript.jsonl 提取最近一轮用户问题与助手回复（不经过模型）。"""
    items = get_recent_qa(conversation_id, limit=1, brain_roots=brain_roots)
    return items[0] if items else None


def is_valid_project_root(path_str: str, project_roots: tuple[str, ...]) -> bool:
    """校验路径位于 projectRoots 下且不是根目录本身。"""
    if not path_str:
        return False
    real_path = Path(os.path.realpath(path_str))
    for raw_root in project_roots:
        real_root = Path(os.path.realpath(os.path.expanduser(raw_root)))
        if real_root in real_path.parents:
            return True
    return False


def resolve_bind_target(
    query: str,
    project_roots: tuple[str, ...],
    projects_dir: Path = PROJECTS_DIR,
) -> tuple[AgyProject | None, str | None, str | None]:
    """按项目名/ID/路径查找可绑定项目，返回 (项目, 真实物理路径, 错误信息)。"""
    q = query.strip()
    if not q:
        return None, None, "请提供项目名、ID 或目录路径，例如 `/bind agy-cli`。"

    projects = load_projects(projects_dir)
    candidates = [p for pid, p in projects.items() if pid != DEFAULT_PROJECT_ID]

    matched: AgyProject | None = None
    q_low = q.lower()
    real_q = os.path.realpath(os.path.expanduser(q)) if ("/" in q or q.startswith("~")) else ""

    for proj in candidates:
        if proj.id == q or proj.name.lower() == q_low:
            matched = proj
            break
        if real_q and any(os.path.realpath(p) == real_q for p in proj.paths):
            matched = proj
            break

    if matched is None:
        return None, None, f"未找到匹配项目 `{q}`，请发送 `/proj` 查看可用项目。"

    if not matched.paths:
        return None, None, f"项目 `{matched.name}` 未绑定任何本地路径，无法用于 Topic 绑定。"

    valid_paths = [
        os.path.realpath(p)
        for p in matched.paths
        if is_valid_project_root(p, project_roots) and Path(os.path.realpath(p)).name == matched.name
    ]
    if not valid_paths:
        return (
            None,
            None,
            f"项目 `{matched.name}` 的绑定路径不在受控 projectRoots 下或目录名不匹配：{', '.join(matched.paths)}",
        )

    return matched, valid_paths[0], None


def _group_cli_convs_by_workspace(convs: list[dict]) -> list[tuple[str, str, list[dict]]]:
    groups: dict[str, dict] = {}
    for conv in convs:
        ws_path = conv["workspaces"][0] if conv["workspaces"] else ""
        if ws_path:
            real_ws = os.path.realpath(ws_path)
            label = Path(real_ws).name or real_ws
        else:
            real_ws = ""
            label = "(未知工作区)"
        if real_ws not in groups:
            groups[real_ws] = {"label": label, "path": real_ws, "convs": []}
        groups[real_ws]["convs"].append(conv)

    home_str = os.path.realpath(Path.home())
    ordered = sorted(
        groups.values(),
        key=lambda g: (g["path"] != home_str, g["path"] == "", g["label"].lower()),
    )
    return [(g["label"], g["path"], g["convs"]) for g in ordered]


def _append_cli_project_lines(lines: list[str], convs: list[dict], show_all: bool) -> None:
    groups = _group_cli_convs_by_workspace(convs)
    visible: list[tuple[str, str, list[dict]]] = []
    for label, path, g_convs in groups:
        filtered = g_convs if show_all else [c for c in g_convs if c["steps"] > 0]
        if filtered:
            visible.append((label, path, filtered))

    if not visible:
        lines.append("└── (无有效会话)")
        return

    for g_idx, (label, path, g_convs) in enumerate(visible):
        is_last = g_idx == len(visible) - 1
        g_branch = "└── " if is_last else "├── "
        child_prefix = "    " if is_last else "│   "
        missing = "" if (not path or os.path.isdir(path)) else " [不存在]"
        path_part = f" ({path})" if path else ""
        lines.append(f"{g_branch}{label}{path_part}{missing}")
        for c_idx, conv in enumerate(g_convs):
            c_branch = "└── " if c_idx == len(g_convs) - 1 else "├── "
            lines.append(f"{child_prefix}{c_branch}{conv['title']}  {conv['time']}")


def format_projects_text(
    keyword: str = "",
    show_all: bool = False,
    projects_dir: Path = PROJECTS_DIR,
    db_path: Path = DB_PATH,
) -> str:
    """以纯文本树状结构格式化项目、路径与关联会话。"""
    projects = load_projects(projects_dir)
    convs_by_proj, db_err = load_conversations(db_path=db_path)

    if not projects and not convs_by_proj:
        return "未找到任何项目配置或会话记录。"

    ordered_pids = sorted(
        projects.keys(),
        key=lambda k: (k == DEFAULT_PROJECT_ID, projects[k].name.lower()),
    )
    orphan_pids = sorted(pid for pid in convs_by_proj if pid not in projects)
    all_pids = ordered_pids + orphan_pids

    if keyword:
        kw = keyword.lower()
        all_pids = [
            pid
            for pid in all_pids
            if kw in pid.lower() or (pid in projects and kw in projects[pid].name.lower())
        ]
        if not all_pids:
            return f"未找到匹配 `{keyword}` 的项目。"

    lines: list[str] = []
    if db_err:
        lines.append(f"[提示] {db_err}")
        lines.append("")

    for idx, pid in enumerate(all_pids):
        if idx > 0:
            lines.append("")

        all_convs = convs_by_proj.get(pid, [])
        valid_convs = [c for c in all_convs if c["steps"] > 0]

        if pid in projects:
            proj = projects[pid]
            lines.append(f"{proj.name}  {proj.id}")
            path_items = list(proj.paths) or ["(无绑定路径)"]
        else:
            lines.append(f"(未找到配置的项目)  {pid or '(空项目ID)'}")
            path_items = []

        if pid == DEFAULT_PROJECT_ID:
            _append_cli_project_lines(lines, all_convs, show_all=show_all)
            continue

        visible_convs = all_convs if show_all else valid_convs
        nodes = [("path", p) for p in path_items] + [("conv", c) for c in visible_convs]
        if not nodes:
            lines.append("└── (无内容)")
            continue

        for n_idx, (kind, payload) in enumerate(nodes):
            branch = "└── " if n_idx == len(nodes) - 1 else "├── "
            if kind == "path":
                if payload == "(无绑定路径)":
                    lines.append(f"{branch}{payload}")
                else:
                    exists = os.path.isdir(os.path.realpath(payload))
                    missing = "" if exists else " [不存在]"
                    lines.append(f"{branch}{payload}{missing}")
            else:
                lines.append(f"{branch}{payload['title']}  {payload['time']}")

    lines.append("")
    lines.append("使用 `/bind <项目名>` 绑定当前 Topic。")
    return "\n".join(lines)
