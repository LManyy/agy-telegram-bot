"""基于 agy --project <id> --output-format stream-json -p <prompt> 的无头执行器。"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
from typing import Any, Callable


class _StderrTail:
    """持续排空 stderr，仅保留末尾 4096 字节。"""

    def __init__(self, stream: Any) -> None:
        self._tail = b""
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._read, args=(stream,), daemon=True)
        self.thread.start()

    def _read(self, stream: Any) -> None:
        if stream is None:
            return
        source = getattr(stream, "buffer", stream)
        read = getattr(source, "read1", source.read)
        try:
            while True:
                chunk = read(4096)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", errors="replace")
                with self._lock:
                    self._tail = (self._tail + chunk)[-4096:]
        except (OSError, ValueError):
            pass

    def finish(self) -> str:
        self.thread.join(timeout=1.0)
        with self._lock:
            return self._tail.decode("utf-8", errors="replace").strip()


def _resolve_agy_bin() -> str:
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("agy")
    if found:
        return found
    raise FileNotFoundError("未找到 agy 可执行文件。")


def _extract_stream_delta(event: dict[str, Any]) -> str:
    """从 agy stream-json 事件中提取增量文本。"""
    step_upd = event.get("step_update")
    if isinstance(step_upd, dict):
        if step_upd.get("step_type") == "agent_response":
            delta = step_upd.get("text_delta")
            if isinstance(delta, str) and delta:
                return delta
        return ""

    for key in ("delta", "text", "textDelta", "content"):
        val = event.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


class AgyTopicRunner:
    """单个 Topic 对应的 agy CLI 执行器（带并发锁与整组中断能力）。"""

    def __init__(
        self,
        project_id: str,
        project_path: str,
        cmd_prefix: list[str] | None = None,
    ) -> None:
        self.project_id = project_id
        self.project_path = project_path
        self.cmd_prefix = cmd_prefix
        self._proc: subprocess.Popen[str] | None = None
        self._busy_lock = threading.Lock()
        self._busy = False
        self._cancelled = False
        self.last_meta: dict[str, Any] = {}

    @property
    def is_busy(self) -> bool:
        return self._busy

    def _base_cmd(self) -> list[str]:
        if self.cmd_prefix:
            return list(self.cmd_prefix)
        return [_resolve_agy_bin()]

    def run_prompt(
        self,
        prompt_text: str,
        conversation_id: str = "",
        on_text: Callable[[str], None] | None = None,
    ) -> tuple[str, str, bool]:
        """执行一轮对话，返回 (回复文本, conversation_id, 是否被中断)。"""
        if not self._busy_lock.acquire(blocking=False):
            raise RuntimeError("BUSY")

        self._busy = True
        self._cancelled = False
        self.last_meta = {}
        proc = None
        stderr_tail = None
        try:
            cmd = self._base_cmd() + [
                "--project",
                self.project_id,
                "--output-format",
                "stream-json",
            ]
            if conversation_id:
                cmd.extend(["-r", conversation_id])
            cmd.extend(["-p", prompt_text])

            env = dict(os.environ)
            env["AGY_LAUNCH_CWD"] = self.project_path
            env["AGY_LAUNCH_PROJECT_ID"] = self.project_id

            proc = subprocess.Popen(
                cmd,
                cwd=self.project_path,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            stderr_tail = _StderrTail(proc.stderr)
            self._proc = proc
            detected_cid = conversation_id
            chunks: list[str] = []
            final_response = ""
            error_msg = ""

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                cid = event.get("conversation_id") or event.get("conversationId")
                if isinstance(cid, str) and cid.strip():
                    detected_cid = cid.strip()

                for src in (event, event.get("result") if isinstance(event.get("result"), dict) else None):
                    if not isinstance(src, dict):
                        continue
                    if isinstance(src.get("quota"), dict) and src["quota"]:
                        self.last_meta["quota"] = src["quota"]
                    for mk in ("model", "modelName", "model_name"):
                        mv = src.get(mk)
                        if isinstance(mv, str) and mv.strip():
                            self.last_meta["model"] = mv.strip()
                            break
                    for ek in ("effort", "reasoningEffort", "reasoning_effort", "thinkingLevel"):
                        ev = src.get(ek)
                        if isinstance(ev, str) and ev.strip():
                            self.last_meta["effort"] = ev.strip()
                            break

                ev_name = str(event.get("event") or event.get("type") or "").lower()
                if ev_name == "result":
                    res_obj = event.get("result") if isinstance(event.get("result"), dict) else event
                    rcid = res_obj.get("conversation_id") or res_obj.get("conversationId")
                    if isinstance(rcid, str) and rcid.strip():
                        detected_cid = rcid.strip()
                    resp = res_obj.get("response")
                    if isinstance(resp, str) and resp.strip():
                        final_response = resp.strip()
                    err = res_obj.get("error")
                    if isinstance(err, str) and err.strip():
                        error_msg = err.strip()
                else:
                    delta = _extract_stream_delta(event)
                    if delta:
                        chunks.append(delta)
                        if on_text is not None:
                            on_text("".join(chunks))

            rc = proc.wait()
            stderr_text = stderr_tail.finish()

            if self._cancelled:
                partial = (final_response or "".join(chunks)).strip()
                return partial, detected_cid, True

            if error_msg:
                raise RuntimeError(f"{error_msg} {stderr_text}".strip())
            if rc != 0 and not final_response and not chunks:
                raise RuntimeError(f"agy 执行失败 (exit={rc}): {stderr_text}")

            full_text = (final_response or "".join(chunks)).strip()
            return full_text, detected_cid, False
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                self.cancel()
            tail = stderr_tail.finish() if stderr_tail is not None else ""
            if tail:
                exc.add_note(f"stderr: {tail}")
            raise
        finally:
            try:
                if proc is not None and proc.poll() is None:
                    self.cancel()
                    proc.wait()
            finally:
                if stderr_tail is not None:
                    stderr_tail.finish()
                self._proc = None
                for stream in ((proc.stdout, proc.stderr) if proc is not None else ()):
                    if stream is proc.stderr and stderr_tail is not None and stderr_tail.thread.is_alive():
                        continue
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                self._busy = False
                self._busy_lock.release()

    def create_named_session(self, title: str) -> str:
        """发起新会话并注入命名主题，返回创建出的 conversation_id。"""
        prompt = f"本次会话主题为「{title}」，请仅回复：OK"
        _, cid, cancelled = self.run_prompt(prompt, conversation_id="")
        if cancelled or not cid:
            raise RuntimeError("创建会话失败或未获取到 conversation_id。")
        return cid

    def cancel(self) -> bool:
        """终止当前运行中的 agy 进程组。"""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        self._cancelled = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            except Exception:
                pass
        return True

    def close(self) -> None:
        self.cancel()


class RunnerManager:
    """按 Topic 键维护独立的 AgyTopicRunner。"""

    def __init__(
        self,
        runner_factory: Callable[[str, str], AgyTopicRunner] | None = None,
    ) -> None:
        self._runners: dict[str, AgyTopicRunner] = {}
        self._lock = threading.Lock()
        self._runner_factory = runner_factory or (
            lambda pid, path: AgyTopicRunner(project_id=pid, project_path=path)
        )

    def get_runner(self, topic_key: str, project_id: str, project_path: str) -> AgyTopicRunner:
        with self._lock:
            existing = self._runners.get(topic_key)
            if existing is not None and (
                existing.project_id != project_id or existing.project_path != project_path
            ):
                existing.close()
                existing = None
            if existing is None:
                existing = self._runner_factory(project_id, project_path)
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
