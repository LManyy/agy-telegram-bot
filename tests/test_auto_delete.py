"""自动定时删除消息模块单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agy_telegram.auto_delete import AutoDeleteManager  # noqa: E402
from agy_telegram.bot import NEW_SESSION_FORCE_PROMPT, is_command_message  # noqa: E402
from agy_telegram.config import load_config  # noqa: E402
from agy_telegram.logger import get_logger, setup_logging  # noqa: E402
from agy_telegram.main import InstanceLock  # noqa: E402
from agy_telegram.topic_store import TopicBinding, TopicStore  # noqa: E402


class FakeDeleter:
    def __init__(self, fail_ids: set[int] | None = None) -> None:
        self.deleted: list[tuple[int, int]] = []
        self.fail_ids = fail_ids or set()

    def delete_message(self, chat_id: int, message_id: int) -> bool:
        if message_id in self.fail_ids:
            raise RuntimeError("temporary network error")
        self.deleted.append((chat_id, message_id))
        return True


class TestAutoDelete(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.state_file = self.tmp_path / "auto_delete.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_track_persist_and_flush_on_startup(self) -> None:
        target_chat = -1005968583346
        other_chat = -100111111
        mgr = AutoDeleteManager(self.state_file, {target_chat: 1800})

        # 未配置群组不追踪
        self.assertFalse(mgr.track(other_chat, 1, 1000))
        # 配置群组按 message_date + 1800 追踪
        self.assertTrue(mgr.track(target_chat, 10, 1000))
        self.assertTrue(mgr.track(target_chat, 11, 2000))

        # 模拟重启：重新加载持久化队列并在 t=2800 时上线检查
        mgr2 = AutoDeleteManager(self.state_file, {target_chat: 1800})
        deleter = FakeDeleter()
        removed = mgr2.flush_due(deleter, now=2800)
        self.assertEqual(removed, 1)
        self.assertEqual(deleter.deleted, [(target_chat, 10)])

        # 未到期的 msg 11 (2000+1800=3800) 仍在队列中，t=3800 时删除
        removed2 = mgr2.flush_due(deleter, now=3800)
        self.assertEqual(removed2, 1)
        self.assertEqual(deleter.deleted, [(target_chat, 10), (target_chat, 11)])

    def test_retry_retained_on_temporary_failure(self) -> None:
        target_chat = -1005968583346
        mgr = AutoDeleteManager(self.state_file, {target_chat: 1800})
        mgr.track(target_chat, 99, 1000)

        deleter = FakeDeleter(fail_ids={99})
        self.assertEqual(mgr.flush_due(deleter, now=3000), 0)

        deleter.fail_ids.clear()
        self.assertEqual(mgr.flush_due(deleter, now=3000), 1)
        self.assertEqual(deleter.deleted, [(target_chat, 99)])

    def test_load_config_auto_delete_chats(self) -> None:
        cfg_file = self.tmp_path / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "botToken": "123:ABC",
                    "allowUserIds": [1],
                    "autoDeleteChats": {"-1005968583346": 1800},
                }
            ),
            encoding="utf-8",
        )
        cfg = load_config(cfg_file)
        self.assertEqual(cfg.auto_delete_chats, {"-1005968583346": 1800})
        self.assertEqual(cfg.command_auto_delete_seconds, 1800)

    def test_command_message_detection_and_track_with_ttl(self) -> None:
        self.assertTrue(is_command_message({"text": "/proj"}))
        self.assertTrue(is_command_message({"text": "📂 项目列表"}))
        self.assertTrue(
            is_command_message({"text": "我的新会话", "reply_to_message": {"text": NEW_SESSION_FORCE_PROMPT}})
        )
        self.assertFalse(is_command_message({"text": "帮我分析一下这个文件"}))

        mgr = AutoDeleteManager(self.state_file, {})
        self.assertTrue(mgr.track_with_ttl(-10099, 501, 1000, 1800))
        deleter = FakeDeleter()
        self.assertEqual(mgr.flush_due(deleter, now=2799), 0)
        self.assertEqual(mgr.flush_due(deleter, now=2800), 1)
        self.assertEqual(deleter.deleted, [(-10099, 501)])

    def test_reconcile_bindings(self) -> None:
        proj_dir = self.tmp_path / "proj_a"
        proj_dir.mkdir()
        store = TopicStore(self.tmp_path / "topics.json")
        store.bind(-1001, 1, TopicBinding("p1", "proj_a", str(proj_dir), "c_ok", "正常会话"))
        store.bind(-1001, 2, TopicBinding("p1", "proj_a", str(proj_dir), "c_gone", "已删会话"))
        store.bind(-1001, 3, TopicBinding("p_gone", "proj_gone", str(self.tmp_path / "missing"), "c_x", "已删项目"))

        changes = store.reconcile(valid_project_ids={"p1"}, valid_conversation_ids={"c_ok"})
        self.assertEqual(len(changes), 2)
        self.assertEqual(store.get(-1001, 1).conversation_id, "c_ok")
        b2 = store.get(-1001, 2)
        self.assertIsNotNone(b2)
        self.assertEqual(b2.project_id, "p1")
        self.assertEqual(b2.conversation_id, "")
        self.assertEqual(b2.session_title, "")
        self.assertIsNone(store.get(-1001, 3))

        # 验证结构化通知字段
        store.bind(-1002, 5, TopicBinding("p1", "proj_a", str(proj_dir), "c_gone2", "旧会话标题"))
        notices = store.reconcile_with_notices(valid_project_ids={"p1"}, valid_conversation_ids={"c_ok"})
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].chat_id, -1002)
        self.assertEqual(notices[0].thread_id, 5)
        self.assertIn("旧会话标题", notices[0].user_message)
        self.assertIn("已在本地删除", notices[0].user_message)

    def test_setup_logging_levels(self) -> None:
        import logging
        log_file = self.tmp_path / "bot.log"
        root = setup_logging(log_file)
        sub = get_logger("agy_telegram.test")
        sub.info("普通info信息")
        sub.warning("一条警告信息")
        for h in list(root.handlers):
            h.flush()
            if isinstance(h, logging.StreamHandler) and not hasattr(h, "baseFilename"):
                self.assertEqual(h.level, logging.WARNING)
            root.removeHandler(h)
            h.close()
        content = log_file.read_text(encoding="utf-8")
        self.assertIn("普通info信息", content)
        self.assertIn("一条警告信息", content)

    def test_instance_lock_prevents_duplicate(self) -> None:
        import os
        lock_path = self.tmp_path / "bot.lock"
        lock1 = InstanceLock(lock_path)
        lock2 = InstanceLock(lock_path)
        ok1, pid1 = lock1.acquire()
        self.assertTrue(ok1)
        self.assertIsNone(pid1)

        ok2, pid2 = lock2.acquire()
        self.assertFalse(ok2)
        self.assertEqual(pid2, os.getpid())

        lock1.release()
        ok3, _ = lock2.acquire()
        self.assertTrue(ok3)
        lock2.release()


if __name__ == "__main__":
    unittest.main()
