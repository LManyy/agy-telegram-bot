"""Telegram Topic/会话与本地项目的绑定状态持久化（禁止多 Topic 绑定同一会话）。"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TopicBinding:
    project_id: str
    project_name: str
    project_path: str
    conversation_id: str = ""
    session_title: str = ""
    model: str = ""
    effort: str = ""
    mode: str = ""
    auto_approve_cid: str = ""
    sandbox: bool = False


def make_topic_key(chat_id: int, thread_id: int | None) -> str:
    return f"{chat_id}:{thread_id if thread_id is not None else 0}"


def parse_topic_key(key: str) -> tuple[int, int | None] | None:
    if ":" not in key:
        return None
    cid_raw, tid_raw = key.split(":", 1)
    try:
        cid = int(cid_raw)
        tid = int(tid_raw)
    except ValueError:
        return None
    return cid, (None if tid == 0 else tid)


@dataclass(frozen=True)
class ReconcileNotice:
    topic_key: str
    chat_id: int
    thread_id: int | None
    summary: str
    user_message: str


class TopicStore:
    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self._bindings: dict[str, TopicBinding] = {}
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if not isinstance(raw, dict):
                return
            for key, val in raw.items():
                if isinstance(val, dict) and val.get("project_id") and val.get("project_path"):
                    self._bindings[str(key)] = TopicBinding(
                        project_id=str(val["project_id"]),
                        project_name=str(val.get("project_name") or val["project_id"]),
                        project_path=str(val["project_path"]),
                        conversation_id=str(val.get("conversation_id") or ""),
                        session_title=str(val.get("session_title") or ""),
                        model=str(val.get("model") or ""),
                        effort=str(val.get("effort") or ""),
                        mode=str(val.get("mode") or ""),
                        auto_approve_cid=str(val.get("auto_approve_cid") or ""),
                        sandbox=bool(val.get("sandbox", False)),
                    )
        except Exception as exc:
            logger.exception("读取 TopicStore 状态文件失败（%s）: %s", self.state_file, exc)
            try:
                backup = self.state_file.with_suffix(f".corrupt.{int(time.time())}")
                os.replace(self.state_file, backup)
                logger.warning("已将损坏的状态文件备份至: %s", backup)
            except OSError:
                pass

    def _save_locked(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_file.with_suffix(".tmp")
        payload = {k: asdict(v) for k, v in self._bindings.items()}
        with open(tmp_path, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
        os.replace(tmp_path, self.state_file)

    def get(self, chat_id: int, thread_id: int | None) -> TopicBinding | None:
        with self._lock:
            return self._bindings.get(make_topic_key(chat_id, thread_id))

    def find_conversation_owner(
        self,
        conversation_id: str,
        exclude_chat_id: int | None = None,
        exclude_thread_id: int | None = None,
    ) -> str | None:
        """检查会话是否已被其他 Topic 绑定，若是则返回占用者的 topic_key。"""
        if not conversation_id:
            return None
        exclude_key = (
            make_topic_key(exclude_chat_id, exclude_thread_id)
            if exclude_chat_id is not None
            else ""
        )
        with self._lock:
            for key, binding in self._bindings.items():
                if key != exclude_key and binding.conversation_id == conversation_id:
                    return key
        return None

    def list_bound_conversations(self) -> dict[str, str]:
        """返回当前所有已被绑定的 {conversation_id: topic_key}。"""
        with self._lock:
            return {
                b.conversation_id: k
                for k, b in self._bindings.items()
                if b.conversation_id
            }

    def bind(self, chat_id: int, thread_id: int | None, binding: TopicBinding) -> None:
        key = make_topic_key(chat_id, thread_id)
        with self._lock:
            if binding.conversation_id:
                for other_key, other in self._bindings.items():
                    if other_key != key and other.conversation_id == binding.conversation_id:
                        raise ValueError(f"会话 {binding.conversation_id[:8]} 已被 Topic ({other_key}) 绑定。")
            self._bindings[key] = binding
            self._save_locked()

    def set_conversation(
        self,
        chat_id: int,
        thread_id: int | None,
        conversation_id: str,
        session_title: str = "",
    ) -> None:
        key = make_topic_key(chat_id, thread_id)
        with self._lock:
            cur = self._bindings.get(key)
            if cur is None:
                return
            if conversation_id:
                for other_key, other in self._bindings.items():
                    if other_key != key and other.conversation_id == conversation_id:
                        raise ValueError(f"会话 {conversation_id[:8]} 已被 Topic ({other_key}) 绑定。")
            self._bindings[key] = TopicBinding(
                project_id=cur.project_id,
                project_name=cur.project_name,
                project_path=cur.project_path,
                conversation_id=conversation_id,
                session_title=session_title,
                model=cur.model,
                effort=cur.effort,
                mode=cur.mode,
                auto_approve_cid=cur.auto_approve_cid if conversation_id and cur.auto_approve_cid == conversation_id else "",
                sandbox=cur.sandbox,
            )
            self._save_locked()

    def set_topic_config(
        self,
        chat_id: int,
        thread_id: int | None,
        *,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        sandbox: bool | None = None,
    ) -> TopicBinding | None:
        key = make_topic_key(chat_id, thread_id)
        with self._lock:
            cur = self._bindings.get(key)
            if cur is None:
                return None
            updated = TopicBinding(
                project_id=cur.project_id,
                project_name=cur.project_name,
                project_path=cur.project_path,
                conversation_id=cur.conversation_id,
                session_title=cur.session_title,
                model=cur.model if model is None else model,
                effort=cur.effort if effort is None else effort,
                mode=cur.mode if mode is None else mode,
                auto_approve_cid=cur.auto_approve_cid,
                sandbox=cur.sandbox if sandbox is None else bool(sandbox),
            )
            self._bindings[key] = updated
            self._save_locked()
            return updated

    def set_auto_approve(self, chat_id: int, thread_id: int | None, conversation_id: str) -> None:
        key = make_topic_key(chat_id, thread_id)
        with self._lock:
            cur = self._bindings.get(key)
            if cur is None:
                return
            self._bindings[key] = TopicBinding(
                project_id=cur.project_id,
                project_name=cur.project_name,
                project_path=cur.project_path,
                conversation_id=cur.conversation_id,
                session_title=cur.session_title,
                model=cur.model,
                effort=cur.effort,
                mode=cur.mode,
                auto_approve_cid=conversation_id,
                sandbox=cur.sandbox,
            )
            self._save_locked()

    def unbind(self, chat_id: int, thread_id: int | None) -> bool:
        key = make_topic_key(chat_id, thread_id)
        with self._lock:
            if key not in self._bindings:
                return False
            del self._bindings[key]
            self._save_locked()
            return True

    def reconcile_with_notices(
        self,
        valid_project_ids: set[str] | None,
        valid_conversation_ids: set[str] | None = None,
        check_project_paths: bool = True,
        valid_conversations_by_project: dict[str, set[str]] | None = None,
    ) -> list[ReconcileNotice]:
        """校验本地项目与会话是否仍存在，自动清理失效绑定并返回通知事件。"""
        notices: list[ReconcileNotice] = []
        with self._lock:
            changed = False
            for key in list(self._bindings.keys()):
                b = self._bindings[key]
                parsed = parse_topic_key(key)
                chat_id, thread_id = parsed if parsed is not None else (0, None)
                project_missing = (
                    valid_project_ids is not None and b.project_id not in valid_project_ids
                )
                path_missing = check_project_paths and not Path(b.project_path).is_dir()
                if project_missing or path_missing:
                    del self._bindings[key]
                    notices.append(
                        ReconcileNotice(
                            topic_key=key,
                            chat_id=chat_id,
                            thread_id=thread_id,
                            summary=f"{key}: 项目 {b.project_name} 已失效，已解除绑定",
                            user_message=(
                                f"⚠️ 提醒：当前绑定的项目 `{b.project_name}` 已在本地删除，"
                                "已自动解除绑定，请重新选择项目。"
                            ),
                        )
                    )
                    changed = True
                    continue

                conv_invalid = False
                if b.conversation_id:
                    if valid_conversations_by_project is not None:
                        proj_cids = valid_conversations_by_project.get(b.project_id, set())
                        if b.conversation_id not in proj_cids:
                            conv_invalid = True
                    elif valid_conversation_ids is not None and b.conversation_id not in valid_conversation_ids:
                        conv_invalid = True

                if conv_invalid:
                    sess_label = b.session_title or b.conversation_id[:8]
                    self._bindings[key] = TopicBinding(
                        project_id=b.project_id,
                        project_name=b.project_name,
                        project_path=b.project_path,
                        conversation_id="",
                        session_title="",
                        model=b.model,
                        effort=b.effort,
                        mode=b.mode,
                        sandbox=b.sandbox,
                    )
                    notices.append(
                        ReconcileNotice(
                            topic_key=key,
                            chat_id=chat_id,
                            thread_id=thread_id,
                            summary=f"{key}: 会话 {b.conversation_id[:8]} 已在本地删除，已解除会话关联",
                            user_message=(
                                f"⚠️ 提醒：当前绑定的会话 `{sess_label}` 已在本地删除，"
                                "已自动解除会话关联。请发送 `/resume` 选择或 `/new` 新建会话。"
                            ),
                        )
                    )
                    changed = True

            if changed:
                self._save_locked()
        return notices

    def reconcile(
        self,
        valid_project_ids: set[str] | None,
        valid_conversation_ids: set[str] | None = None,
        check_project_paths: bool = True,
    ) -> list[str]:
        """校验本地项目与会话是否仍存在，自动清理失效绑定并返回变更摘要。"""
        return [
            n.summary
            for n in self.reconcile_with_notices(
                valid_project_ids,
                valid_conversation_ids,
                check_project_paths=check_project_paths,
            )
        ]
