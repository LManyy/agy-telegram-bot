"""Telegram 媒体附件解析、安全路径校验与语音转写。"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

MAX_TG_FILE_BYTES = 20 * 1024 * 1024
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def sanitize_upload_filename(raw_name: str, fallback: str) -> str:
    """清理上传文件名，防止路径穿越或特殊字符污染工作区。"""
    base = Path(raw_name).name if raw_name else fallback
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in base).strip("._")
    return (cleaned or fallback)[:80]


def extract_attachment_from_message(msg: dict[str, Any]) -> tuple[str, str, bool, int] | None:
    """从 Telegram message 中提取 (file_id, 安全文件名, 是否图片, 文件字节数)。"""
    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        best = photos[-1]
        if isinstance(best, dict) and isinstance(best.get("file_id"), str) and best["file_id"]:
            fsize = int(best.get("file_size") or 0)
            return best["file_id"], f"{best['file_id'][:8]}.jpg", True, fsize
    doc = msg.get("document")
    if isinstance(doc, dict) and isinstance(doc.get("file_id"), str) and doc["file_id"]:
        mime = str(doc.get("mime_type") or "").lower()
        fname = str(doc.get("file_name") or "")
        ext = Path(fname).suffix.lower() if fname else ""
        is_img = mime.startswith("image/") or ext in IMAGE_EXTENSIONS
        default_name = f"{doc['file_id'][:8]}{ext or ('.png' if is_img else '.bin')}"
        safe_name = sanitize_upload_filename(fname, default_name)
        fsize = int(doc.get("file_size") or 0)
        return doc["file_id"], safe_name, is_img, fsize
    return None


def extract_voice_from_message(msg: dict[str, Any]) -> tuple[str, str, int] | None:
    """从 Telegram message 中提取语音/音频 (file_id, 安全文件名, 文件字节数)。"""
    voice = msg.get("voice")
    if isinstance(voice, dict) and isinstance(voice.get("file_id"), str) and voice["file_id"]:
        fsize = int(voice.get("file_size") or 0)
        return voice["file_id"], f"{voice['file_id'][:8]}.ogg", fsize
    audio = msg.get("audio")
    if isinstance(audio, dict) and isinstance(audio.get("file_id"), str) and audio["file_id"]:
        fname = str(audio.get("file_name") or "")
        ext = Path(fname).suffix.lower() if fname else ".mp3"
        safe_name = sanitize_upload_filename(fname, f"{audio['file_id'][:8]}{ext}")
        fsize = int(audio.get("file_size") or 0)
        return audio["file_id"], safe_name, fsize
    return None


def is_path_within(candidate: str | Path, root: str | Path) -> bool:
    """校验候选路径是否严格位于指定根目录之内（防路径穿越）。"""
    try:
        root_real = Path(os.path.realpath(root))
        cand_real = Path(os.path.realpath(candidate))
        return cand_real == root_real or root_real in cand_real.parents
    except OSError:
        return False


def transcribe_audio_with_agy(
    audio_path: Path,
    agy_bin: str = "agy",
    model: str = "gemini-3.8-flash-low",
    timeout_seconds: float = 45.0,
    cwd: str | None = None,
    project_id: str = "",
) -> str:
    """使用 agy 转写本地音频，空语音返回空字符串，执行失败抛出异常。"""
    audio = audio_path.expanduser().resolve(strict=True)
    if not audio.is_file():
        raise ValueError("音频路径必须为文件")
    prompt = (
        f"Transcribe the spoken language from the audio file {json.dumps(str(audio))}. "
        "Output ONLY the exact transcribed text, without introduction, explanation, "
        "formatting, or quotation marks. If no speech is audible, reply with [EMPTY]."
    )
    env = {
        key: value for key, value in os.environ.items()
        if not any(part in key.upper() for part in
                   ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "PRIVATE_KEY", "CREDENTIAL"))
        and not key.upper().startswith("TELEGRAM_")
    }
    launch_cwd = str(Path(cwd).expanduser().resolve()) if cwd and Path(cwd).expanduser().is_dir() else None
    if cwd or project_id:
        env["AGY_LAUNCH_CWD"] = launch_cwd or os.getcwd()
        env["AGY_LAUNCH_PROJECT_ID"] = project_id
    result = subprocess.run(
        [agy_bin, "--print", prompt, "--model", model, "--effort", "low",
         "--disable-slash-commands", "--mode", "auto"],
        cwd=launch_cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout_seconds,
    )
    if result.returncode:
        # 不回显子进程输出，防止错误信息泄露认证数据。
        raise RuntimeError(f"agy 语音转写失败（退出码 {result.returncode}）")
    text = result.stdout.strip().strip("\"'").strip()
    return "" if text == "[EMPTY]" else text


def find_safe_local_images(text: str, project_path: str, max_images: int = 4) -> list[Path]:
    """提取本地图片路径，解析符号链接后仅接受工作区或 brain 内的现有文件。"""
    if max_images <= 0:
        return []
    project = Path(project_path).expanduser().resolve()
    brain = Path.home() / ".gemini/antigravity-cli/brain"
    # 带引号或 Markdown 的路径允许空格，裸路径以空白结束。
    pattern = re.compile(
        r"!?(?:\[[^\]\n]*\])\(([^)\n]+)\)"
        r"|[`\"']([^`\"'\n]+)[`\"']"
        r"|((?:file://|~/|/|\./|\.\./)[^\s<>`\"'()]+)"
        r"|(?<![\w/])([\w.-]+(?:/[\w.-]+)*\.(?:png|jpe?g|webp|gif))\b",
        re.IGNORECASE,
    )
    images: list[Path] = []
    for match in pattern.finditer(text):
        raw = next(group for group in match.groups() if group is not None).strip()
        if raw.startswith("<") and raw.endswith(">"):
            raw = raw[1:-1]
        if raw.startswith("file://"):
            try:
                uri = urlsplit(raw)
            except ValueError:
                continue
            if uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
                continue
            raw = unquote(uri.path)
        elif "://" in raw:
            continue
        raw = raw.rstrip(".,;，。；")
        try:
            candidate = Path(raw).expanduser()
        except (ValueError, RuntimeError):
            continue
        if ".." in candidate.parts:
            continue
        if not candidate.is_absolute():
            candidate = project / candidate
        try:
            resolved = candidate.resolve(strict=True)
            if (resolved.suffix.lower() in IMAGE_EXTENSIONS and resolved.is_file()
                    and (is_path_within(resolved, project) or is_path_within(resolved, brain))
                    and resolved not in images):
                images.append(resolved)
        except (OSError, ValueError, RuntimeError):
            continue
        if len(images) >= max_images:
            break
    return images
