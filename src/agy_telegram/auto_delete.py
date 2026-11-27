"""按 chat_id 配置的消息定时自动删除队列（支持持久化与上线补删）。"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Protocol

from .logger import get_logger

logger = get_logger(__name__)


class MessageDeleter(Protocol):
    def delete_message(self, chat_id: int, message_id: int) -> bool: ...


class AutoDeleteManager:
    """记录配置群组的消息到期时间并定期调用 Telegram deleteMessage 清理。"""

    def __init__(
        self,
        state_file: Path,
        chat_ttls: dict[str | int, int],
        check_interval: float = 5.0,
    ) -> None:
        self.state_file = state_file
        self.chat_ttls: dict[str, int] = {str(k): int(v) for k, v in chat_ttls.items()}
        self.check_interval = check_interval
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # key: "chat_id:message_id" -> {"chat_id": int, "message_id": int, "delete_at": float}
        self._in_flight: set[str] = set()
        self._items: dict[str, dict] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if not isinstance(raw, list):
                return
            for item in raw:
                try:
                    if not isinstance(item, dict):
                        raise ValueError("记录必须为对象")
                    cid = item["chat_id"]
                    mid = item["message_id"]
                    if type(cid) is not int or type(mid) is not int:
                        raise ValueError("chat_id 和 message_id 必须为整数")
                    delete_at = float(item["delete_at"])
                    if not math.isfinite(delete_at):
                        raise ValueError("delete_at 必须为有限浮点数")
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    logger.warning("跳过损坏的自动删除记录: %s", exc)
                    continue
                self._items[f"{cid}:{mid}"] = {
                    "chat_id": cid,
                    "message_id": mid,
                    "delete_at": delete_at,
                }
        except Exception as exc:
            logger.warning("加载自动删除队列失败: %s", exc)

    def _save_locked(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_file.with_suffix(".tmp")
        ordered = sorted(self._items.values(), key=lambda x: x["delete_at"])
        with open(tmp_path, "w", encoding="utf-8") as fp:
            json.dump(ordered, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
        os.replace(tmp_path, self.state_file)
        self._dirty = False

    def _resolve_ttl(self, chat_id: int, thread_id: int | None = None) -> int:
        topic_key = f"{chat_id}:{thread_id if thread_id is not None else 0}"
        if topic_key in self.chat_ttls:
            return self.chat_ttls[topic_key]
        return self.chat_ttls.get(str(chat_id), 0)

    def is_expired_message(
        self,
        chat_id: int,
        message_date: int | float,
        now: float | None = None,
        thread_id: int | None = None,
    ) -> bool:
        """判断消息按其原始发送时间是否已经超过该群组/Topic 的 TTL。"""
        ttl = self._resolve_ttl(chat_id, thread_id)
        if not ttl:
            return False
        cur = time.time() if now is None else now
        return cur >= float(message_date) + ttl

    def track(
        self,
        chat_id: int,
        message_id: int,
        message_date: int | float,
        thread_id: int | None = None,
    ) -> bool:
        """若该群组/Topic 启用了全量自动删除，按 message_date + ttl 加入持久化队列。"""
        ttl = self._resolve_ttl(chat_id, thread_id)
        if not ttl:
            return False
        return self.track_with_ttl(chat_id, message_id, message_date, ttl)

    def track_with_ttl(
        self,
        chat_id: int,
        message_id: int,
        message_date: int | float,
        ttl_seconds: int,
    ) -> bool:
        """按指定 ttl_seconds 将消息加入持久化清理队列。"""
        if ttl_seconds <= 0 or message_id <= 0:
            return False
        key = f"{chat_id}:{message_id}"
        delete_at = float(message_date) + ttl_seconds
        with self._lock:
            if key in self._items:
                return False
            self._items[key] = {
                "chat_id": chat_id,
                "message_id": message_id,
                "delete_at": delete_at,
            }
            self._save_locked()
        return True

    def flush_due(self, deleter: MessageDeleter, now: float | None = None) -> int:
        """清理所有已到期的消息，返回本次移除处理的条数。"""
        cur = time.time() if now is None else now
        with self._lock:
            due = [
                (k, dict(v))
                for k, v in self._items.items()
                if v["delete_at"] <= cur and k not in self._in_flight
            ]
            self._in_flight.update(k for k, _ in due)

        removed_keys: list[str] = []
        for key, item in due:
            try:
                ok = deleter.delete_message(item["chat_id"], item["message_id"])
                removed_keys.append(key)
                logger.info("定时删除完成 (%s): ok=%s", key, ok)
            except Exception as exc:
                # 临时网络或限流异常保留在队列，下次巡检重试，但记录日志便于排查
                logger.warning("自动删除消息失败 (%s:%s): %s", item["chat_id"], item["message_id"], exc)
                continue
            finally:
                with self._lock:
                    if key in removed_keys:
                        self._items.pop(key, None)
                        self._dirty = True
                    self._in_flight.discard(key)

        with self._lock:
            if self._dirty:
                try:
                    self._save_locked()
                except Exception as exc:
                    # 保留未保存标记，即使没有到期消息，下次巡检也继续保存
                    logger.warning("保存自动删除队列失败: %s", exc)
        return len(removed_keys)

    def untrack_many(self, chat_id: int, message_ids: list[int]) -> None:
        """从定时删除队列中批量移除指定消息（如已被 /clear 手动删除）。"""
        if not message_ids:
            return
        with self._lock:
            changed = False
            for mid in message_ids:
                if self._items.pop(f"{chat_id}:{mid}", None) is not None:
                    changed = True
            if changed:
                self._save_locked()

    def start(self, deleter: MessageDeleter) -> None:
        # 上线时立即执行一次检查，清理离线期间已到期的消息
        self.flush_due(deleter)
        if self._thread is not None:
            return

        def _loop() -> None:
            while not self._stop_event.wait(self.check_interval):
                try:
                    self.flush_due(deleter)
                except Exception as exc:
                    logger.warning("自动删除后台巡检失败: %s", exc)

        self._stop_event.clear()
        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None


class TopicMessageTracker:
    """持久化记录各 Topic 内已收发的消息 ID，用于 /clear 清空当前 Topic 聊天记录。"""

    def __init__(self, state_file: Path, max_per_topic: int = 500) -> None:
        self.state_file = state_file
        self.max_per_topic = max_per_topic
        self._lock = threading.Lock()
        self._topics: dict[str, list[int]] = {}
        self._load()

    @staticmethod
    def _key(chat_id: int, thread_id: int | None) -> str:
        return f"{chat_id}:{thread_id if thread_id is not None else 0}"

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, list):
                        self._topics[str(k)] = [int(x) for x in v if isinstance(x, int)]
        except Exception:
            pass

    def _save_locked(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(self._topics, fp, ensure_ascii=False)
            fp.write("\n")
        os.replace(tmp, self.state_file)

    def record(self, chat_id: int, thread_id: int | None, message_id: int) -> None:
        if message_id <= 0:
            return
        key = self._key(chat_id, thread_id)
        with self._lock:
            lst = self._topics.setdefault(key, [])
            if message_id in lst:
                return
            lst.append(message_id)
            if len(lst) > self.max_per_topic:
                del lst[: len(lst) - self.max_per_topic]
            self._save_locked()

    def pop_all(self, chat_id: int, thread_id: int | None) -> list[int]:
        key = self._key(chat_id, thread_id)
        with self._lock:
            items = self._topics.pop(key, [])
            if items:
                self._save_locked()
            return items
