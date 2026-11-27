"""agy acp (JSON-RPC 2.0 over stdio) 客户端与按 Topic 隔离的进程管理。"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Callable

from .agy_runner import _StderrTail
from .logger import get_logger

logger = get_logger(__name__)


def _resolve_agy_bin() -> str:
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("agy")
    if found:
        return found
    raise FileNotFoundError("未找到 agy 可执行文件。")


class AcpTopicRunner:
    """单个 Topic 对应的常驻 agy acp 子进程封装。"""

    def __init__(
        self,
        project_path: str,
        project_id: str = "",
        cmd: list[str] | None = None,
        sandbox: bool = False,
    ) -> None:
        self.project_path = project_path
        self.project_id = project_id
        self.cmd = cmd
        self.sandbox = sandbox
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_tail: _StderrTail | None = None
        self._next_id = 1
        self._closed = False
        self._lifecycle_lock = threading.RLock()
        self._initialized = False
        self.session_id = ""
        self.config_options: list[dict[str, Any]] = []
        self._applied_config: dict[str, str] = {}
        self._busy_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._busy = False
        self.last_meta: dict[str, Any] = {}

    @property
    def is_busy(self) -> bool:
        return self._busy

    def _ensure_started(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("ACP runner 已关闭。")
            self._start_process()

    def _start_process(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if self.cmd:
            cmd = list(self.cmd)
        else:
            cmd = [_resolve_agy_bin(), "acp"]
            if self.sandbox:
                cmd.append("--sandbox")
        env = dict(os.environ)
        env["AGY_LAUNCH_CWD"] = self.project_path
        if hasattr(self, "project_id") and getattr(self, "project_id"):
            env["AGY_LAUNCH_PROJECT_ID"] = str(getattr(self, "project_id"))
        self._proc = subprocess.Popen(
            cmd,
            cwd=self.project_path,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self._stderr_tail = _StderrTail(self._proc.stderr)
        self._initialized = False
        self.session_id = ""

    def _send(self, msg: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("ACP 进程未启动。")
        with self._io_lock:
            self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()

    def _next_req_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    def _read_until_response(
        self,
        req_id: int,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        on_permission: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise RuntimeError("ACP 进程未启动。")

        deadline = (time.monotonic() + timeout) if (timeout is not None and timeout > 0) else None
        try:
            fd = proc.stdout.fileno()
        except Exception:
            fd = -1

        while True:
            if deadline is not None and fd >= 0:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self._close_process()
                    raise TimeoutError(f"ACP 响应超时（>{timeout}s），已重置子进程。")
                rlist, _, _ = select.select([fd], [], [], min(rem, 1.0))
                if not rlist:
                    if proc.poll() is not None and self._proc is None:
                        return {"stopReason": "cancelled"}
                    continue
            try:
                line = proc.stdout.readline()
            except ValueError:
                if self._proc is None:
                    return {"stopReason": "cancelled"}
                raise
            if not line:
                if self._proc is None:
                    return {"stopReason": "cancelled"}
                stderr_tail = self._stderr_tail.finish() if self._stderr_tail else ""
                raise RuntimeError(f"agy acp 进程意外退出。{stderr_tail}".strip())

            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                if "error" in msg:
                    err = msg["error"]
                    raise RuntimeError(f"ACP 错误 ({err.get('code')}): {err.get('message')}")
                return msg.get("result") or {}

            method = msg.get("method")
            if method == "session/update" and on_update is not None:
                try:
                    on_update(msg.get("params") or {})
                except Exception as exc:
                    logger.warning("处理 ACP session/update 回调异常（已忽略继续读取）: %s", exc)
            elif msg.get("id") is not None and method == "session/request_permission":
                params = msg.get("params") or {}
                if on_permission is not None:
                    try:
                        perm_res = on_permission(params)
                    except Exception:
                        perm_res = {"outcome": {"outcome": "cancelled"}}
                    self._send({"jsonrpc": "2.0", "id": msg["id"], "result": perm_res})
                else:
                    self._reject_permission(msg["id"], params)

    def _reject_permission(self, rpc_id: Any, params: dict[str, Any]) -> None:
        """Phase 2 安全默认策略：暂不自动放行未知权限请求，安全拒绝并等待 Phase 3 按钮审批。"""
        options = params.get("options") or []
        reject_id = ""
        for opt in options:
            if isinstance(opt, dict) and str(opt.get("kind") or "").startswith("reject"):
                reject_id = str(opt.get("optionId") or "")
                break
        if reject_id:
            result: dict[str, Any] = {"outcome": {"outcome": "selected", "optionId": reject_id}}
        else:
            result = {"outcome": {"outcome": "cancelled"}}
        self._send({"jsonrpc": "2.0", "id": rpc_id, "result": result})

    def _ensure_session(self, desired_session_id: str = "") -> str:
        self._ensure_started()
        if not self._initialized:
            rid = self._next_req_id()
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": "initialize",
                    "params": {"protocolVersion": 1, "clientCapabilities": {}},
                }
            )
            self._read_until_response(rid)
            self._initialized = True

        if self.session_id and (not desired_session_id or self.session_id == desired_session_id):
            return self.session_id

        if desired_session_id:
            for method in ("session/resume", "session/load"):
                try:
                    rid = self._next_req_id()
                    self._send(
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "method": method,
                            "params": {
                                "sessionId": desired_session_id,
                                "cwd": self.project_path,
                                "mcpServers": [],
                            },
                        }
                    )
                    res = self._read_until_response(rid, timeout=15.0)
                    self.session_id = str(res.get("sessionId") or desired_session_id)
                    if isinstance(res.get("configOptions"), list):
                        self.config_options = list(res["configOptions"])
                        self._applied_config = {
                            str(opt.get("id")): str(opt.get("currentValue") or "")
                            for opt in self.config_options
                            if isinstance(opt, dict) and opt.get("id")
                        }
                    return self.session_id
                except Exception:
                    continue
            raise RuntimeError(f"无法恢复 ACP 会话: {desired_session_id}")

        rid = self._next_req_id()
        self._send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "method": "session/new",
                "params": {"cwd": self.project_path, "mcpServers": []},
            }
        )
        res = self._read_until_response(rid, timeout=15.0)
        self.session_id = str(res.get("sessionId") or "")
        if isinstance(res.get("configOptions"), list):
            self.config_options = list(res["configOptions"])
            self._applied_config = {
                str(opt.get("id")): str(opt.get("currentValue") or "")
                for opt in self.config_options
                if isinstance(opt, dict) and opt.get("id")
            }
        return self.session_id

    def _set_config_option_locked(self, sid: str, config_id: str, value: str) -> list[dict[str, Any]]:
        if not value or self._applied_config.get(config_id) == value:
            return self.config_options
        rid = self._next_req_id()
        self._send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "method": "session/set_config_option",
                "params": {"sessionId": sid, "configId": config_id, "value": value},
            }
        )
        res = self._read_until_response(rid, timeout=15.0)
        if isinstance(res.get("configOptions"), list):
            self.config_options = list(res["configOptions"])
            self._applied_config = {
                str(opt.get("id")): str(opt.get("currentValue") or "")
                for opt in self.config_options
                if isinstance(opt, dict) and opt.get("id")
            }
        else:
            self._applied_config[config_id] = value
        return self.config_options

    def get_config_options(self, desired_session_id: str = "") -> list[dict[str, Any]]:
        """获取当前会话的可选模型、思考强度与执行模式列表。"""
        if not self._busy_lock.acquire(blocking=False):
            return list(self.config_options)
        try:
            self._ensure_session(desired_session_id)
            return list(self.config_options)
        finally:
            self._busy_lock.release()

    def set_config_option(
        self,
        config_id: str,
        value: str,
        desired_session_id: str = "",
    ) -> list[dict[str, Any]]:
        """动态切换 ACP 会话的 model / thought_level / mode。"""
        if not self._busy_lock.acquire(blocking=False):
            raise RuntimeError("BUSY")
        try:
            sid = self._ensure_session(desired_session_id)
            return self._set_config_option_locked(sid, config_id, value)
        finally:
            self._busy_lock.release()

    def run_prompt(
        self,
        text: str,
        desired_session_id: str = "",
        on_text: Callable[[str], None] | None = None,
        on_permission: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        on_progress: Callable[[str], None] | None = None,
        on_plan: Callable[[list[dict[str, Any]]], None] | None = None,
        on_tool: Callable[[str, str, str], None] | None = None,
        on_thought: Callable[[str], None] | None = None,
        images: list[tuple[str, str]] | None = None,
        model: str = "",
        effort: str = "",
        mode: str = "",
    ) -> tuple[str, str, str]:
        """执行一次 prompt，返回 (完整回复文本, session_id, stop_reason)。"""
        if not self._busy_lock.acquire(blocking=False):
            raise RuntimeError("BUSY")

        self._busy = True
        self.last_meta = {}
        try:
            sid = self._ensure_session(desired_session_id)
            supported_cfg_ids = {
                str(opt.get("id"))
                for opt in self.config_options
                if isinstance(opt, dict) and opt.get("id")
            }
            for cfg_id, cfg_val in (("model", model), ("thought_level", effort), ("mode", mode or "auto")):
                if cfg_val and cfg_id in supported_cfg_ids:
                    try:
                        self._set_config_option_locked(sid, cfg_id, cfg_val)
                    except Exception as exc:
                        if cfg_id != "mode" or mode:
                            raise RuntimeError(f"同步 ACP 配置 {cfg_id}={cfg_val} 失败: {exc}") from exc
                        logger.warning("同步 ACP 配置 %s=%s 失败: %s", cfg_id, cfg_val, exc)
            chunks: list[str] = []
            thought_chunks: list[str] = []

            def _on_update(params: dict[str, Any]) -> None:
                update = params.get("update") or {}
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk":
                    content = update.get("content") or {}
                    delta = content.get("text") if isinstance(content, dict) else ""
                    if isinstance(delta, str) and delta:
                        chunks.append(delta)
                        if on_text is not None:
                            on_text("".join(chunks))
                elif kind == "agent_thought_chunk":
                    content = update.get("content") or {}
                    delta = content.get("text") if isinstance(content, dict) else ""
                    if isinstance(delta, str) and delta:
                        thought_chunks.append(delta)
                        if on_thought is not None:
                            on_thought("".join(thought_chunks))
                elif kind == "plan" and on_plan is not None:
                    entries = update.get("entries")
                    if isinstance(entries, list):
                        on_plan([e for e in entries if isinstance(e, dict)])
                elif kind in ("tool_call", "tool_call_update"):
                    title = str(update.get("title") or update.get("name") or "").strip()
                    status = str(update.get("status") or "").strip().lower()
                    call_id = str(update.get("toolCallId") or title or "").strip()
                    if title:
                        short = title if len(title) <= 64 else title[:61] + "..."
                        if on_tool is not None and call_id:
                            on_tool(call_id, short, status or "in_progress")
                        if on_progress is not None and status in ("", "pending", "in_progress", "running"):
                            on_progress(f"🔧 {short}")

            prompt_blocks: list[dict[str, Any]] = [{"type": "text", "text": text}]
            for b64_data, mime_type in images or []:
                if b64_data and mime_type:
                    prompt_blocks.append({"type": "image", "data": b64_data, "mimeType": mime_type})
            rid = self._next_req_id()
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": sid,
                        "prompt": prompt_blocks,
                    },
                }
            )
            res = self._read_until_response(
                rid,
                on_update=_on_update,
                on_permission=on_permission,
            )
            full_text = "".join(chunks).strip()
            stop_reason = str(res.get("stopReason") or "end_turn")
            return full_text, sid, stop_reason
        except Exception as exc:
            # 读循环或会话执行异常时强制重置 ACP 子进程，防止管道残余数据污染下一轮对话
            logger.warning("ACP 执行异常，已重置子进程以防止脏流串台: project=%s", self.project_path)
            self.close()
            tail = self._stderr_tail.finish() if self._stderr_tail else ""
            if tail:
                exc.add_note(f"stderr: {tail}")
            raise
        finally:
            self._busy = False
            self._busy_lock.release()

    def cancel(self) -> bool:
        """向当前会话发送取消通知，管道或进程操作异常时回退到关闭。"""
        if self._proc is None or self._proc.poll() is not None:
            return False
        if self.session_id:
            try:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": self.session_id},
                    }
                )
                try:
                    self._proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    # 取消只结束当前轮次，常驻 ACP 进程无需退出。
                    pass
                return True
            except Exception:
                pass
        self.close()
        return True

    def close(self) -> None:
        with self._lifecycle_lock:
            self._closed = True
            self._close_process()

    def _close_process(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        self._initialized = False
        self.session_id = ""
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=1)
                except Exception:
                    pass
        if self._stderr_tail is not None:
            self._stderr_tail.finish()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is proc.stderr and self._stderr_tail is not None and self._stderr_tail.thread.is_alive():
                continue
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass


class AcpManager:
    """按 Topic 键维护独立的 AcpTopicRunner。"""

    def __init__(self, runner_factory: Callable[..., AcpTopicRunner] | None = None) -> None:
        self._runners: dict[str, AcpTopicRunner] = {}
        self._lock = threading.Lock()
        self._runner_factory = runner_factory

    def _create_runner(self, project_path: str, project_id: str, sandbox: bool) -> AcpTopicRunner:
        if self._runner_factory is not None:
            try:
                return self._runner_factory(project_path, project_id, sandbox=sandbox)
            except TypeError:
                return self._runner_factory(project_path, project_id)
        return AcpTopicRunner(project_path, project_id=project_id, sandbox=sandbox)

    def get_runner(
        self,
        topic_key: str,
        project_path: str,
        project_id: str = "",
        sandbox: bool = False,
    ) -> AcpTopicRunner:
        with self._lock:
            existing = self._runners.get(topic_key)
            if existing is not None and (
                existing.project_path != project_path
                or existing.project_id != project_id
                or getattr(existing, "sandbox", False) != sandbox
                or getattr(existing, "_closed", False)
            ):
                if existing.is_busy and not getattr(existing, "_closed", False):
                    logger.warning(
                        "Topic %s 的 ACP 进程正在执行中，暂保留当前实例避免误杀。",
                        topic_key,
                    )
                    return existing
                existing.close()
                existing = None
            if existing is None:
                existing = self._create_runner(project_path, project_id, sandbox)
                self._runners[topic_key] = existing
            return existing

    def reset_topic(self, topic_key: str) -> None:
        with self._lock:
            runner = self._runners.pop(topic_key, None)
        if runner is not None:
            runner.close()

    def cancel_topic(self, topic_key: str) -> bool:
        with self._lock:
            runner = self._runners.get(topic_key)
        if runner is None or not runner.is_busy:
            return False
        return runner.cancel()

    def close_all(self) -> None:
        with self._lock:
            runners = list(self._runners.values())
            self._runners.clear()
        for runner in runners:
            runner.close()
