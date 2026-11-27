"""/btw 并发旁路提问：独立一次性执行，不读取也不污染主会话历史。"""

from __future__ import annotations

import os
import subprocess


def _build_btw_env(project_path: str, project_id: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not any(part in key.upper() for part in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "PRIVATE_KEY", "CREDENTIAL"))
        and not key.upper().startswith("TELEGRAM_")
    }
    env["AGY_LAUNCH_CWD"] = project_path
    if project_id:
        env["AGY_LAUNCH_PROJECT_ID"] = project_id
    return env


def run_btw_question(
    *,
    question: str,
    project_path: str,
    project_id: str = "",
    model: str = "",
    effort: str = "",
    agy_bin: str = "agy",
    timeout_seconds: float = 90.0,
) -> str:
    """启动只读一次性的 agy --print 回答旁路问题，绝不写入当前会话。"""
    q = (question or "").strip()
    if not q:
        raise ValueError("请在 `/btw` 后输入要提问的内容。")
    env = _build_btw_env(project_path, project_id)

    cmd = [
        agy_bin,
        "--print",
        q,
        "--output-format",
        "text",
        "--mode",
        "plan",
        "--disable-slash-commands",
    ]
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])

    res = subprocess.run(
        cmd,
        cwd=project_path if os.path.isdir(project_path) else None,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"旁路提问执行失败（退出码 {res.returncode}）{': ' + err[:200] if err else ''}")
    return (res.stdout or "").strip() or "(无文本输出)"
