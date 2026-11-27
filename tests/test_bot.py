"""agy-telegram-bot Phase 1 & 鉴权/绑定/仅命令群组单元测试。"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agy_telegram.bot import BotRouter  # noqa: E402
from agy_telegram.config import BotConfig, load_config  # noqa: E402
from agy_telegram.formatter import split_markdown_chunks as split_message  # noqa: E402
from agy_telegram.topic_store import TopicStore  # noqa: E402


def _make_update(text: str, user_id: int = 1001, chat_id: int = -10099, thread_id: int | None = 42) -> dict:
    msg: dict = {
        "text": text,
        "chat": {"id": chat_id},
        "from": {"id": user_id},
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {"update_id": 1, "message": msg}


class TestBotPhase1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.projects_root = self.tmp_path / "Projects"
        (self.projects_root / "agy-cli").mkdir(parents=True)
        (self.tmp_path / "outside").mkdir(parents=True)

        self.projects_dir = self.tmp_path / "projects_cfg"
        self.projects_dir.mkdir()
        (self.projects_dir / "p1.json").write_text(
            json.dumps(
                {
                    "id": "proj-1",
                    "name": "agy-cli",
                    "projectResources": {
                        "resources": [{"folderUri": (self.projects_root / "agy-cli").as_uri()}]
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.projects_dir / "p2.json").write_text(
            json.dumps(
                {
                    "id": "proj-2",
                    "name": "outside",
                    "projectResources": {
                        "resources": [{"folderUri": (self.tmp_path / "outside").as_uri()}]
                    },
                }
            ),
            encoding="utf-8",
        )

        self.state_file = self.tmp_path / "topics.json"
        self.db_path = self.tmp_path / "conv.db"
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT,
                title TEXT,
                step_count INTEGER,
                project_id TEXT,
                workspace_uris TEXT,
                last_modified_time TEXT,
                raw_summary BLOB,
                parent_conversation_id TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("c1", "有效会话", 5, "proj-1", "[]", "2026-11-26T12:00:00Z", b"", ""),
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("c2", "空会话", 0, "proj-1", "[]", "2026-11-26T12:01:00Z", b"", ""),
        )
        conn.commit()
        conn.close()

        self.config = BotConfig(
            bot_token="123:ABC",
            allow_user_ids=frozenset({1001}),
            allowed_chat_ids=frozenset({-10099, -1005968583346}),
            command_only_targets=frozenset({"-1005968583346:0", "-1005968583346:1"}),
            project_roots=(str(self.projects_root),),
            state_file=self.state_file,
        )
        self.store = TopicStore(self.state_file)
        self.router = BotRouter(
            self.config,
            self.store,
            projects_dir=self.projects_dir,
            db_path=self.db_path,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_auth_blocks_unauthorized_user_and_chat(self) -> None:
        self.assertIsNone(self.router.handle_update(_make_update("/help", user_id=9999)))
        self.assertIsNone(self.router.handle_update(_make_update("/help", chat_id=-1)))
        res = self.router.handle_update(_make_update("/help"))
        self.assertIsNotNone(res)
        self.assertIn("使用说明", res.text)
        self.assertIn("inline_keyboard", res.reply_markup or {})
        flat_cbs = [btn["callback_data"] for row in res.reply_markup["inline_keyboard"] for btn in row]
        self.assertNotIn("menu:ping", flat_cbs)
        self.assertNotIn("menu:stop", flat_cbs)
        self.assertNotIn("menu:unbind", flat_cbs)
        self.assertIn("menu:manage", flat_cbs)
        self.assertIn("menu:diff", flat_cbs)

    def test_empty_allowlist_only_allows_whoami(self) -> None:
        open_cfg = BotConfig(bot_token="123:ABC", project_roots=(str(self.projects_root),), state_file=self.state_file)
        router = BotRouter(open_cfg, self.store, projects_dir=self.projects_dir)
        self.assertIsNone(router.handle_update(_make_update("/help")))
        res = router.handle_update(_make_update("/whoami"))
        self.assertIsNotNone(res)
        self.assertIn("`1001`", res.text)

    def test_command_only_chat_blocks_bind_and_chat(self) -> None:
        cmd_chat = -1005968583346
        self.assertIn("仅命令交互模式", self.router.handle_update(_make_update("/help", chat_id=cmd_chat, thread_id=None)).text)
        self.assertIn("`1001`", self.router.handle_update(_make_update("🆔 我的信息", chat_id=cmd_chat, thread_id=None)).text)
        r_proj = self.router.handle_update(_make_update("📂 项目列表", chat_id=cmd_chat, thread_id=None))
        self.assertIn("agy-cli", r_proj.text)
        # 仅命令群组允许 pv:1 只读内联按钮，但不应有 📌 绑定按钮
        flat_cb = [btn["callback_data"] for row in r_proj.reply_markup["inline_keyboard"] for btn in row]
        self.assertIn("pv:1", flat_cb)
        self.assertFalse(any(cb.startswith("bp:") for cb in flat_cb))

        r_pv = self.router.handle_update(
            {
                "update_id": 99,
                "callback_query": {
                    "id": "cb-ro",
                    "from": {"id": 1001},
                    "data": "pv:1",
                    "message": {"message_id": 55, "chat": {"id": cmd_chat}},
                },
            }
        )
        self.assertIn("空会话", r_pv.text)

        self.assertIn("仅命令交互模式", self.router.handle_update(_make_update("/bind agy-cli", chat_id=cmd_chat, thread_id=None)).text)
        self.assertIn("仅命令交互模式", self.router.handle_update(_make_update("你好", chat_id=cmd_chat, thread_id=None)).text)

        # 同一群组下的其他 Topic (thread_id=3) 应可以正常绑定项目
        r_topic3 = self.router.handle_update(_make_update("/bind agy-cli", chat_id=cmd_chat, thread_id=3))
        self.assertIn("绑定成功", r_topic3.text)

    def test_bind_proj_and_topic_isolation(self) -> None:
        r_unbound = self.router.handle_update(_make_update("hello", thread_id=10))
        self.assertIn("尚未绑定项目", r_unbound.text)

        r_bad = self.router.handle_update(_make_update("/bind outside", thread_id=10))
        self.assertIn("不在受控 projectRoots 下", r_bad.text)

        r_ok = self.router.handle_update(_make_update("/bind agy-cli", thread_id=10))
        self.assertIn("绑定成功", r_ok.text)

        # 已绑定但未选会话时，普通消息应拦截并给出内联会话选择按钮
        r_need_sess = self.router.handle_update(_make_update("hello", thread_id=10))
        self.assertIn("当前无会话", r_need_sess.text)
        self.assertIn("inline_keyboard", r_need_sess.reply_markup or {})

        # 另一个 Topic 仍未绑定
        r_other = self.router.handle_update(_make_update("hello", thread_id=20))
        self.assertIn("尚未绑定项目", r_other.text)

        reloaded = TopicStore(self.state_file)
        self.assertEqual(reloaded.get(-10099, 10).project_name, "agy-cli")

    def test_split_message(self) -> None:
        long_text = ("a" * 2000) + "\n\n" + ("b" * 2000) + "\n\n" + ("c" * 500)
        parts = split_message(long_text, limit=3800)
        self.assertGreaterEqual(len(parts), 2)
        self.assertTrue(all(len(p) <= 3800 for p in parts))

    def test_load_config_validation(self) -> None:
        cfg_file = self.tmp_path / "cfg.json"
        cfg_file.write_text(json.dumps({"botToken": "YOUR_TELEGRAM_BOT_TOKEN"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(cfg_file)

    def test_proj_tree_output_and_all_flag (self) -> None:
        res_default = self.router.handle_update(_make_update("/proj agy-cli"))
        text_default = res_default.text
        self.assertIn("📁 **agy-cli**  `proj-1`", text_default)
        self.assertIn("├── ", text_default)
        self.assertIn("└── 有效会话", text_default)
        self.assertNotIn("空会话", text_default)

        res_all = self.router.handle_update(_make_update("/proj -a agy-cli"))
        self.assertIn("空会话", res_all.text)

    def test_manage_submenu_and_proto_renamed_title(self) -> None:
        from agy_telegram.agy_ro import _extract_proto_title
        from agy_telegram.ui.views import build_manage_view

        text, kb = build_manage_view()
        self.assertIn("高危操作", text)
        cbs = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
        self.assertEqual(cbs, ["menu:stop", "menu:unbind", "menu:clear", "menu:home"])

        # field 1 = "旧首句", field 15 -> sub-field 1 = "手动重命名"
        old_bytes = "旧首句".encode("utf-8")
        new_bytes = "手动重命名".encode("utf-8")
        sub = bytes([0x0A, len(new_bytes)]) + new_bytes
        blob = bytes([0x0A, len(old_bytes)]) + old_bytes + bytes([0x7A, len(sub)]) + sub
        self.assertEqual(_extract_proto_title(blob), "手动重命名")

    def test_deleted_or_detached_session_blocked_and_resets_acp(self) -> None:
        from agy_telegram.agy_ro import conversation_exists
        from agy_telegram.topic_store import TopicBinding

        conv_dir = self.tmp_path / "conversations"
        conv_dir.mkdir()
        c1_db = conv_dir / "c1.db"
        acp_manager = Mock()
        router = BotRouter(
            self.config, self.store, acp_manager=acp_manager,
            projects_dir=self.projects_dir, db_path=self.db_path,
        )
        client, submit = Mock(), Mock()
        for state, project_id in (("deleted", "proj-1"), ("empty", ""),
                                  ("null", None), ("mismatched", "proj-2")):
            with self.subTest(state=state):
                c1_db.write_bytes(b"")
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute("UPDATE conversation_summaries SET project_id = ? WHERE conversation_id = ?",
                                 ("proj-1", "c1"))
                self.assertTrue(conversation_exists("c1", db_path=self.db_path, project_id="proj-1"))
                if state == "deleted":
                    c1_db.unlink()
                else:
                    with sqlite3.connect(self.db_path) as conn:
                        conn.execute("UPDATE conversation_summaries SET project_id = ? WHERE conversation_id = ?",
                                     (project_id, "c1"))
                self.assertFalse(conversation_exists("c1", db_path=self.db_path, project_id="proj-1"))
                self.store.bind(-10099, 10, TopicBinding(
                    project_id="proj-1", project_name="agy-cli",
                    project_path=str(self.projects_root / "agy-cli"),
                    conversation_id="c1", session_title="有效会话",
                ))
                acp_manager.reset_mock()
                reply = router.handle_update(_make_update("hello", thread_id=10),
                                             client=client, spawn_worker=submit)
                self.assertIsNotNone(reply)
                self.assertIn("新建会话", reply.text)
                binding = self.store.get(-10099, 10)
                self.assertEqual(binding.project_id, "proj-1")
                self.assertEqual(binding.conversation_id, "")
                self.assertEqual(binding.session_title, "")
                acp_manager.reset_topic.assert_called_once_with("-10099:10")
                acp_manager.get_runner.assert_not_called()
                submit.assert_not_called()
                persisted = TopicStore(self.state_file).get(-10099, 10)
                self.assertEqual(persisted.conversation_id, "")

    def test_reconcile_valid_conversations_by_project(self) -> None:
        from agy_telegram.topic_store import TopicBinding

        self.store.bind(
            -10099,
            30,
            TopicBinding(
                project_id="proj-1",
                project_name="agy-cli",
                project_path=str(self.projects_root / "agy-cli"),
                conversation_id="c1",
                session_title="bot开发",
            ),
        )
        # c1 不在 proj-1 有效会话中（例如已被移至 No Workspace 或已删除 .db）
        notices = self.store.reconcile_with_notices(
            valid_project_ids={"proj-1"},
            valid_conversation_ids={"c1"},
            valid_conversations_by_project={"proj-1": set(), "proj-2": {"c1"}},
        )
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].topic_key, "-10099:30")
        binding = TopicStore(self.state_file).get(-10099, 30)
        self.assertEqual(binding.project_id, "proj-1")
        self.assertEqual(binding.conversation_id, "")
        self.assertEqual(binding.session_title, "")
        self.assertEqual(self.store.reconcile_with_notices(
            {"proj-1"}, {"c1"}, valid_conversations_by_project={"proj-1": set()},
        ), [])


if __name__ == "__main__":
    unittest.main()
