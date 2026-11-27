"""项目内文件安全检索与直接下载辅助（不经过 AI）。"""

from __future__ import annotations

import fnmatch
import os
import stat
from dataclasses import dataclass
from pathlib import Path

MAX_SEND_FILE_BYTES = 50 * 1024 * 1024  # Telegram Bot API sendDocument 上限 50MB
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}


@dataclass(frozen=True)
class SendLookupResult:
    status: str  # "single" | "multiple" | "empty" | "error"
    files: tuple[Path, ...] = ()
    message: str = ""


def safe_read_project_file(
    project_root: str | Path, target: Path, max_bytes: int = MAX_SEND_FILE_BYTES
) -> tuple[bool, bytes | str]:
    """通过同一文件描述符校验并有界读取项目内普通文件，避免检查与读取之间的竞态。"""
    proj_real = Path(os.path.realpath(project_root))
    resolved = _is_within_project(target, proj_real)
    if resolved is None:
        return False, "出于安全限制，仅允许下载当前绑定项目目录内的文件；如需下载项目外文件，请先让 AI 复制到项目目录内。"
    fd = None
    try:
        fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return False, "暂不支持直接下载目录或其他非普通文件，请指定具体文件路径。"
        if info.st_size <= 0:
            return False, "目标文件为空（0 字节），Telegram 不支持发送空文件。"
        if info.st_size > max_bytes:
            return False, f"文件大小超过上传上限（{max_bytes} 字节）。"
        data = bytearray()
        while len(data) <= max_bytes:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > max_bytes:
            return False, f"文件大小超过上传上限（{max_bytes} 字节）。"
        if not data:
            return False, "目标文件为空（0 字节），Telegram 不支持发送空文件。"
        return True, bytes(data)
    except OSError as exc:
        return False, f"无法读取文件：{exc}"
    finally:
        if fd is not None:
            os.close(fd)


def validate_send_file(
    project_root: str | Path, target: Path, max_bytes: int = MAX_SEND_FILE_BYTES
) -> tuple[bool, str]:
    """校验待发送文件位于项目目录内且大小符合上传限制。"""
    ok, result = safe_read_project_file(project_root, target, max_bytes)
    return ok, "" if ok else str(result)


def _is_within_project(candidate: Path, proj_real: Path) -> Path | None:
    """严格解析真实路径，防止路径穿越与软链接逃逸到项目目录之外。"""
    try:
        resolved = Path(os.path.realpath(candidate))
    except OSError:
        return None
    if resolved == proj_real or proj_real in resolved.parents:
        return resolved
    return None


def validate_project_file(project_path: str, file_path: Path) -> tuple[bool, str]:
    """校验待发送文件位于项目目录内且大小符合 Telegram 上传限制。"""
    proj_real = Path(os.path.realpath(project_path))
    resolved = _is_within_project(file_path, proj_real)
    if resolved is None:
        return False, "出于安全限制，仅允许下载当前绑定项目目录内的文件；如需下载项目外文件，请先让 AI 复制到项目目录内。"
    if resolved.is_dir():
        return False, "暂不支持直接下载目录，请指定具体文件路径（或先让 AI 打包为压缩文件后下载）。"
    if not resolved.is_file():
        return False, "目标文件不存在，请检查路径是否正确。"
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return False, f"无法读取文件信息：{exc}"
    if size <= 0:
        return False, "目标文件为空（0 字节），Telegram 不支持发送空文件。"
    if size > MAX_SEND_FILE_BYTES:
        mb = size / (1024 * 1024)
        return False, f"文件大小（{mb:.1f} MB）超过 Telegram Bot API 50 MB 上传上限。"
    return True, ""


def _iter_project_files(proj_real: Path, *, max_scan: int = 4000) -> list[tuple[float, Path]]:
    """安全遍历项目内普通文件（跳过常见构建/依赖目录与越界软链接）。"""
    found: list[tuple[float, Path]] = []
    for root, dirs, filenames in os.walk(proj_real, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        root_path = Path(root)
        for name in filenames:
            cand = root_path / name
            if cand.is_symlink():
                resolved = _is_within_project(cand, proj_real)
                if resolved is None or not resolved.is_file():
                    continue
            else:
                resolved = cand
            try:
                st = resolved.stat()
            except OSError:
                continue
            found.append((st.st_mtime, resolved))
            if len(found) >= max_scan:
                return found
    return found


def lookup_project_files(project_path: str, query: str, *, limit: int = 8) -> SendLookupResult:
    """根据用户输入路径、通配符或关键字查找当前项目内可下载文件。"""
    proj_real = Path(os.path.realpath(project_path))
    if not proj_real.is_dir():
        return SendLookupResult("error", message="当前绑定的项目目录不存在。")

    raw = query.strip().strip("`\"'")
    if not raw:
        recent = sorted(_iter_project_files(proj_real), key=lambda x: x[0], reverse=True)
        files = tuple(item[1] for item in recent[:limit])
        if not files:
            return SendLookupResult("empty", message="当前项目目录内暂未找到可下载的文件。")
        return SendLookupResult(
            "multiple",
            files=files,
            message="📥 **下载项目文件**\n用法：`/send <相对路径或文件名>`\n\n以下为项目内最近修改的文件，点击即可直接下载：",
        )

    # 1. 优先尝试作为精确路径解析（含越权检测）
    cand = Path(raw)
    if not cand.is_absolute():
        cand = proj_real / cand
    resolved = _is_within_project(cand, proj_real)
    if resolved is None:
        return SendLookupResult(
            "error",
            message="出于安全限制，仅允许下载当前绑定项目目录内的文件；如需下载项目外文件，请先让 AI 复制到项目目录内。",
        )
    if resolved.exists():
        ok, err = validate_project_file(project_path, resolved)
        if not ok:
            return SendLookupResult("error", message=err)
        return SendLookupResult("single", files=(resolved,))

    # 若用户输入包含明确路径分隔符或 .. 但不存在，直接提示不存在
    if "/" in raw or "\\" in raw or raw.startswith("."):
        if not any(ch in raw for ch in "*?[]"):
            return SendLookupResult("empty", message=f"未在当前项目内找到文件：`{raw}`")

    # 2. 关键字 / 通配符模糊匹配
    lower_q = raw.lower()
    is_glob = any(ch in raw for ch in "*?[]")
    all_files = _iter_project_files(proj_real)
    matched: list[tuple[int, float, Path]] = []
    for mtime, fpath in all_files:
        try:
            rel = fpath.relative_to(proj_real).as_posix()
        except ValueError:
            continue
        fname = fpath.name
        if is_glob:
            if fnmatch.fnmatch(rel.lower(), lower_q) or fnmatch.fnmatch(fname.lower(), lower_q):
                matched.append((0 if fname.lower() == lower_q else 1, -mtime, fpath))
        else:
            if fname.lower() == lower_q:
                matched.append((0, -mtime, fpath))
            elif lower_q in fname.lower():
                matched.append((1, -mtime, fpath))
            elif lower_q in rel.lower():
                matched.append((2, -mtime, fpath))

    matched.sort(key=lambda x: (x[0], x[1]))
    top = tuple(item[2] for item in matched[:limit])
    if not top:
        return SendLookupResult("empty", message=f"未在当前项目内找到匹配 `{raw}` 的文件。")
    if len(top) == 1:
        ok, err = validate_project_file(project_path, top[0])
        if not ok:
            return SendLookupResult("error", message=err)
        return SendLookupResult("single", files=top)
    return SendLookupResult(
        "multiple",
        files=top,
        message=f"找到 {len(top)} 个匹配 `{raw}` 的文件（仅限项目目录内），请点击下载：",
    )
