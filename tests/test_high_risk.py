"""高危路径回归测试。"""
import io
import json
import httpx
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agy_telegram.acp_client import AcpTopicRunner
from agy_telegram.agy_runner import AgyTopicRunner
from agy_telegram.agy_ro import load_conversations
from agy_telegram.auto_delete import AutoDeleteManager
from agy_telegram.bot import _is_project_rw_permission
from agy_telegram.main import InstanceLock
from agy_telegram.tg_client import TelegramClient, StreamMessageWriter
from agy_telegram.topic_store import TopicBinding, TopicStore


class HighRiskTests(unittest.TestCase):
    def test_stream_failed_frame_keeps_cache(self):
        client = Mock()
        client.send_one.return_value = {"message_id": 1}
        writer = StreamMessageWriter(client, 1, None, throttle_seconds=0)
        writer.update("old")
        client.edit_message_text.side_effect = [RuntimeError("temporary"), None]
        writer.update("new")
        self.assertEqual(writer._last_chunks, ["old"])
        writer.update("new")
        self.assertEqual(writer._last_chunks, ["new"])
        self.assertEqual(client.edit_message_text.call_count, 2)

    def test_stream_commits_each_successful_chunk(self):
        client = Mock()
        client.send_one.side_effect = [{"message_id": 1}, {"message_id": 2}]
        writer = StreamMessageWriter(client, 1, None, throttle_seconds=0)
        with patch("agy_telegram.tg_client.split_markdown_chunks", return_value=["a", "b"]):
            writer.update("first")
        client.edit_message_text.side_effect = [None, RuntimeError("temporary")]
        with patch("agy_telegram.tg_client.split_markdown_chunks", return_value=["c", "d"]):
            writer.update("second")
        self.assertEqual(writer._last_chunks, ["c", "b"])

    def test_stream_shorter_text_deletes_tail(self):
        client = Mock()
        client.send_one.side_effect = [{"message_id": i} for i in (1, 2, 3)]
        writer = StreamMessageWriter(client, 1, None, throttle_seconds=0)
        with patch("agy_telegram.tg_client.split_markdown_chunks", return_value=["a", "b", "c"]):
            writer.update("long")
        writer.update("a", final=True)
        self.assertEqual([c.args for c in client.delete_message.call_args_list], [(1, 3), (1, 2)])
        self.assertEqual(writer._msg_ids, [1])
        self.assertEqual(writer._last_chunks, ["a"])
        self.assertEqual(len(writer._last_modes), 1)

    def test_stream_render_modes_and_markup(self):
        client = Mock()
        client.send_one.return_value = {"message_id": 1}
        writer = StreamMessageWriter(client, 1, None, throttle_seconds=0)
        writer.update("same")
        client.send_one.assert_called_once_with(1, "same", message_thread_id=None, reply_markup=None, use_html=True)
        # 内容与渲染模式均未变时不再冗余编辑
        writer.update("same", final=True)
        self.assertEqual(client.edit_message_text.call_count, 0)
        markup = {"inline_keyboard": []}
        writer.update("same", final=True, reply_markup=markup)
        writer.update("same", final=True, reply_markup=markup)
        self.assertEqual(client.edit_message_text.call_count, 1)
        writer.update("same", final=True)
        self.assertEqual(client.edit_message_text.call_count, 2)

    def test_429_waits_retry_after_and_caps_at_30(self):
        for retry_after, expected in ((7, 7), (60, 30)):
            with self.subTest(retry_after=retry_after):
                client = TelegramClient.__new__(TelegramClient)
                client._closing = False
                client._lock = threading.Lock()
                client.base_url = "https://example.test"
                client._client = Mock()
                request = httpx.Request("POST", client.base_url)
                client._client.post.side_effect = [
                    httpx.Response(429, json={"parameters": {"retry_after": retry_after}}, request=request),
                    httpx.Response(200, json={"ok": True, "result": True}, request=request),
                ]
                with patch("agy_telegram.tg_client.time.sleep") as sleep:
                    self.assertTrue(client._call("sendMessage"))
                self.assertAlmostEqual(sum(c.args[0] for c in sleep.call_args_list), expected)

    def test_429_stops_waiting_when_closing(self):
        client = TelegramClient.__new__(TelegramClient)
        client._closing = False
        client._lock = threading.Lock()
        client.base_url = "https://example.test"
        client._client = Mock()
        client._client.post.return_value = httpx.Response(429, json={"parameters": {"retry_after": 20}})
        def close_during_sleep(delay):
            client._closing = True
        with patch("agy_telegram.tg_client.time.sleep", side_effect=close_during_sleep) as sleep:
            with self.assertRaisesRegex(RuntimeError, "closing"):
                client._call("sendMessage")
        sleep.assert_called_once()
        client._client.post.assert_called_once()

    def test_stderr_flood_does_not_block_runners(self):
        code = "import sys; sys.stderr.write('x' * 200000 + 'TAIL'); sys.stderr.flush(); sys.exit(1)"
        runners = [AgyTopicRunner("p", "/tmp", [sys.executable, "-c", code]),
                   AcpTopicRunner("/tmp", cmd=[sys.executable, "-c", code])]
        for runner in runners:
            with self.subTest(runner=type(runner).__name__):
                try:
                    with self.assertRaisesRegex(RuntimeError, "TAIL"):
                        runner.run_prompt("hello")
                finally:
                    runner.close()

    def test_start_failure_releases_lock(self):
        runner = AgyTopicRunner("p", "/tmp")
        for target in ("_base_cmd", "popen"):
            ctx = (patch.object(runner, "_base_cmd", side_effect=OSError("missing"))
                   if target == "_base_cmd" else
                   patch("agy_telegram.agy_runner.subprocess.Popen", side_effect=OSError("spawn")))
            with patch.object(runner, "cmd_prefix", ["agy"]), ctx:
                with self.assertRaises(OSError):
                    runner.run_prompt("hello")
            self.assertFalse(runner.is_busy)
            self.assertIsNone(runner._proc)
            self.assertTrue(runner._busy_lock.acquire(False))
            runner._busy_lock.release()

    def test_callback_failure_reaps_before_clear(self):
        runner = AgyTopicRunner("p", "/tmp", ["agy"])
        proc = Mock(stdout=io.StringIO('{"delta":"x"}\n'), stderr=io.StringIO())
        proc.poll.return_value = None
        proc.wait.side_effect = lambda *a, **kw: self.assertIs(runner._proc, proc)
        with patch("agy_telegram.agy_runner.subprocess.Popen", return_value=proc), patch("agy_telegram.agy_runner.os.killpg"):
            with self.assertRaises(ValueError):
                runner.run_prompt("hi", on_text=Mock(side_effect=ValueError("callback")))
        self.assertTrue(proc.wait.called)
        self.assertFalse(runner.is_busy)
        self.assertIsNone(runner._proc)

    def test_delete_false(self):
        client = TelegramClient.__new__(TelegramClient)
        client._call = Mock(return_value=False)
        self.assertIs(client.delete_message(1, 2), False)

    def test_closed_client_does_not_rebuild(self):
        client = TelegramClient.__new__(TelegramClient)
        client._closing = True
        client._lock = threading.Lock()
        client._client = Mock()
        client._new_api_client = Mock()
        with self.assertRaises(RuntimeError):
            client._call("sendMessage")
        client._client.post.assert_not_called()
        client._new_api_client.assert_not_called()

    def test_resume_failure_never_creates(self):
        runner = AcpTopicRunner("/tmp")
        runner._initialized = True
        with patch.object(runner, "_ensure_started"), patch.object(runner, "_send") as send, patch.object(runner, "_read_until_response", side_effect=RuntimeError("unsupported")):
            with self.assertRaisesRegex(RuntimeError, "无法恢复"):
                runner._ensure_session("existing")
        self.assertEqual([c.args[0]["method"] for c in send.call_args_list], ["session/resume", "session/load"])

    def test_closed_acp_never_starts(self):
        runner = AcpTopicRunner("/tmp")
        runner.close()
        with patch("agy_telegram.acp_client.subprocess.Popen") as spawn:
            with self.assertRaises(RuntimeError):
                runner._ensure_started()
        spawn.assert_not_called()

    def test_cancel_falls_back_to_close(self):
        runner = AcpTopicRunner("/tmp")
        runner._proc = Mock()
        runner._proc.poll.return_value = None
        runner._proc.wait.side_effect = TimeoutError()
        runner.session_id = "s"
        with patch.object(runner, "_send") as send, patch.object(runner, "close") as close:
            self.assertTrue(runner.cancel())
        self.assertEqual(send.call_args.args[0]["method"], "session/cancel")
        close.assert_called_once()

    def test_permission_conflicts_rejected(self):
        for extra in ({"kind": "execute", "name": "read_file"}, {"kind": "read", "name": "write_file"}, {"kind": "read", "name": "shell"}, {"kind": "read", "rawInput": {"nested": {"command": "rm"}}}, {"name": "read_file", "args": {"cmd": "sh"}}):
            tool = {"locations": [{"path": "/tmp/file"}], **extra}
            with self.subTest(extra=extra):
                self.assertFalse(_is_project_rw_permission({"toolCall": tool}, "/tmp"))
        self.assertTrue(_is_project_rw_permission({"toolCall": {"kind": "read", "name": "read_file", "locations": [{"path": "/tmp/file"}]}}, "/tmp"))

    def test_permissions_block_newline_ampersand_and_cross_server_mcp(self):
        from agy_telegram.permissions import is_settings_allowed_permission

        for source in ("rawInput", "args"):
            for command in ("git status", "git status --short", "git status\npwd",
                            "git status\rwhoami", "git status & whoami", "git status &",
                            "git status\n", "\ngit status"):
                with self.subTest(source=source, command=command):
                    params = {"toolCall": {"kind": "execute", "name": "run_command",
                                           source: {"command": command}}}
                    self.assertEqual(is_settings_allowed_permission(params, ["command(git status)"]),
                                     command in ("git status", "git status --short"))
        for server_key, tool_key in (("ServerName", "ToolName"), ("serverName", "toolName")):
            for server, tool, allowed in (("trusted", "search", True),
                                          ("other", "search", False),
                                          ("", "search", False),
                                          ("trusted", "write", False)):
                with self.subTest(server_key=server_key, server=server, tool=tool):
                    params = {"toolCall": {"name": "call_mcp_tool", "rawInput": {
                        server_key: server, tool_key: tool,
                    }}}
                    self.assertEqual(is_settings_allowed_permission(params, ["mcp(trusted/search)"]), allowed)

    def test_auto_delete_load_corrupt_item_and_save_error_resilience(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "delete.json"
            valid = [{"chat_id": 1, "message_id": mid, "delete_at": 0} for mid in (1, 2)]
            corrupt_items = [None, {}, {"chat_id": "bad", "message_id": 3, "delete_at": 0},
                             {"chat_id": 1, "message_id": 3, "delete_at": "bad"},
                             {"chat_id": 1, "message_id": 3, "delete_at": "inf"}]
            for corrupt in corrupt_items:
                with self.subTest(corrupt=corrupt):
                    state_file.write_text(json.dumps([valid[0], corrupt, valid[1]]), encoding="utf-8")
                    manager = AutoDeleteManager(state_file, {}, check_interval=0.01)
                    self.assertEqual(manager._items, {"1:1": valid[0], "1:2": valid[1]})

            # 启动时让消息尚未到期，保证保存异常发生在后台线程中。
            retried = threading.Event()
            original_save = manager._save_locked
            attempts = []

            def save():
                attempts.append(threading.current_thread())
                if len(attempts) == 1:
                    raise OSError("disk unavailable")
                original_save()
                retried.set()

            deleter = Mock(delete_message=Mock(return_value=True))
            try:
                with patch.object(manager, "_save_locked", side_effect=save):
                    with patch("agy_telegram.auto_delete.time.time", return_value=-1):
                        manager.start(deleter)
                    self.assertTrue(retried.wait(2))
                    self.assertTrue(manager._thread.is_alive())
                    self.assertGreaterEqual(len(attempts), 2)
                    self.assertTrue(all(thread is manager._thread for thread in attempts))
                    with manager._lock:
                        self.assertEqual(manager._items, {})
                        self.assertEqual(manager._in_flight, set())
                        self.assertFalse(manager._dirty)
                    self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), [])
                    self.assertEqual([call.args for call in deleter.delete_message.call_args_list],
                                     [(1, 1), (1, 2)])
            finally:
                manager.stop()

    def test_missing_db_preserves_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TopicStore(root / "topics.json")
            store.bind(1, None, TopicBinding("p", "project", tmp, "session"))
            grouped, err = load_conversations(root / "missing.db")
            self.assertEqual((grouped, err), ({}, "会话数据库不存在"))
            valid = None if err else {c["id"] for cs in grouped.values() for c in cs}
            self.assertEqual(store.reconcile({"p"}, valid), [])
            self.assertEqual(store.get(1, None).conversation_id, "session")

    def test_empty_queue_command_ttl_starts_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = AutoDeleteManager(Path(tmp) / "delete.json", {}, check_interval=0.01)
            deleted = threading.Event()
            deleter = Mock()
            deleter.delete_message.side_effect = lambda *a: deleted.set() or True
            manager.start(deleter)
            try:
                manager.track_with_ttl(1, 2, 0, 1)
                self.assertTrue(deleted.wait(2))
            finally:
                manager.stop()

    def test_concurrent_flush_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = AutoDeleteManager(Path(tmp) / "delete.json", {})
            manager.track_with_ttl(1, 2, 0, 1)
            entered, release = threading.Event(), threading.Event()
            def delete(*args):
                entered.set()
                release.wait(2)
                return True
            deleter = Mock(delete_message=Mock(side_effect=delete))
            thread = threading.Thread(target=manager.flush_due, args=(deleter, 2))
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(manager.flush_due(deleter, 2), 0)
            finally:
                release.set()
                thread.join(2)
            deleter.delete_message.assert_called_once_with(1, 2)
            self.assertEqual(manager._in_flight, set())

    def test_release_keeps_lock_inode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "instance.lock"
            lock = InstanceLock(path)
            self.assertTrue(lock.acquire()[0])
            inode = path.stat().st_ino
            lock.release()
            self.assertEqual(path.stat().st_ino, inode)


class RouterHighRiskTests(unittest.TestCase):
    def setUp(self):
        from test_phase2 import TestBotPhase2
        self.fixture = TestBotPhase2()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.router = self.fixture.router

    def _proj_update(self, data=None):
        message = {"text": "/proj", "chat": {"id": -10099},
                   "from": {"id": 1001}, "message_thread_id": 10, "message_id": 42}
        if data is None:
            return {"message": message}
        return {"callback_query": {"id": "cb", "from": {"id": 1001},
                                   "data": data, "message": message}}

    def test_proj_pages_keep_project_blocks(self):
        blocks = [f"project-{i}  id-{i}\n└── session-{i}  date" for i in range(12)]
        with patch("agy_telegram.bot.format_projects_text", return_value="\n\n".join(blocks)):
            first = self.router.handle_update(self._proj_update())
            self.assertEqual(first.text.count("📁"), 5)
            self.assertIn("第 1/3 页", first.text)
            self.assertNotIn("project-5", first.text)
            self.assertIn("pv:0:1", str(first.reply_markup))
            for page, count in ((0, 5), (1, 5), (2, 2)):
                reply = self.router.handle_update(self._proj_update(f"pv:1:{page}"))
                self.assertEqual(reply.text.count("📁"), count)
                self.assertLessEqual(len(reply.text), 2800)
                for i in range(page * 5, min(page * 5 + 5, 12)):
                    self.assertIn(f"project-{i}**", reply.text)
                    self.assertIn(f"session-{i}", reply.text)
                callbacks = str(reply.reply_markup)
                self.assertEqual("⬅ 上一页" in callbacks, page > 0)
                self.assertEqual("下一页 ➡" in callbacks, page < 2)
                self.assertIn(f"pv:1:{page}", callbacks)
            for data in ("pv:0", "pv:1", "pv:1:-1", "pv:1:bad"):
                reply = self.router.handle_update(self._proj_update(data))
                self.assertEqual(reply.text, first.text)
            last = self.router.handle_update(self._proj_update("pv:1:999"))
            self.assertIn("project-10", last.text)
            client = Mock()
            self.router.handle_update(self._proj_update("pv:1:1"), client=client)
            args = client.edit_message_text.call_args.args
            self.assertEqual(args[:2], (-10099, 42))
            self.assertIn("project-5", args[2])
            self.assertLessEqual(len(args[2]), 2800)

    def test_proj_character_limit_and_oversized_block(self):
        blocks = [f"project-{i}  id-{i}\n└── " + "x" * 1400 for i in range(3)]
        with patch("agy_telegram.bot.format_projects_text", return_value="\n\n".join(blocks)):
            for page in range(3):
                text, _ = self.router._build_proj_view(-10099, 10, page=page)
                self.assertEqual(text.count("📁"), 1)
                self.assertIn(f"project-{page}", text)
                self.assertLessEqual(len(text), 2800)
        oversized = "huge  id\n" + "\n".join("├── " + "x" * 200 for _ in range(30))
        with patch("agy_telegram.bot.format_projects_text", return_value=oversized + "\n\nsmall  id\n└── end"):
            text, kb = self.router._build_proj_view(-10099, 10)
            self.assertLessEqual(len(text), 2800)
            self.assertIn("已省略", text)
            text, _ = self.router._build_proj_view(-10099, 10, page=1)
            self.assertIn("small", text)
        with patch("agy_telegram.bot.format_projects_text", return_value="x" * 4000):
            text, _ = self.router._build_proj_view(-10099, 10)
            self.assertLessEqual(len(text), 2800)

    def test_new_checks_acp_busy(self):
        self.router.acp_manager = Mock()
        self.router.acp_manager.get_runner.return_value.is_busy = True
        reply = self.router.handle_update({"message": {"text": "/new", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}})
        self.assertIn("正在执行", reply.text)

    def test_worker_does_not_write_after_rebind(self):
        from test_phase2 import FakeTgClient
        binding = self.fixture.store.get(-10099, 10)
        runner = self.fixture.mgr.get_runner("-10099:10", binding.project_id, binding.project_path)
        def create(title):
            self.fixture.store.bind(-10099, 10, TopicBinding("other", "other", str(self.fixture.proj_dir)))
            return "stale-session"
        runner.create_named_session = create
        self.router._start_new_named_session(-10099, 10, binding, "title", FakeTgClient(), lambda fn: fn())
        self.assertEqual(self.fixture.store.get(-10099, 10).conversation_id, "")

    def test_foreign_session_callback_rejected(self):
        reply = self.router.handle_update({"callback_query": {"id": "cb", "from": {"id": 1001}, "data": "sc:foreign", "message": {"message_id": 1, "chat": {"id": -10099}, "message_thread_id": 10}}})
        self.assertIn("会话不属于当前项目", reply.text)
        self.assertEqual(self.fixture.store.get(-10099, 10).conversation_id, "")

    def test_unbind_variants_reset_both_managers(self):
        for data in (None, "unbind_now", "menu:unbind"):
            with self.subTest(data=data):
                self.fixture.store.bind(-10099, 10, TopicBinding("p", "p", str(self.fixture.proj_dir)))
                self.router.acp_manager = Mock()
                self.router._auto_approve_topics["-10099:10"] = "p"
                self.router._awaiting_new_session.add("-10099:10")
                from agy_telegram.bot import _PendingPermission
                pending = _PendingPermission("-10099:10", -10099, 10, "s", [])
                self.router._pending_perms["perm"] = pending
                message = {"text": "/unbind", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}
                update = ({"message": message} if data is None else {"callback_query": {"id": "cb", "from": {"id": 1001}, "data": data, "message": message}})
                with patch.object(self.fixture.mgr, "reset_topic") as reset:
                    with patch.object(self.router, "_unbind_topic", wraps=self.router._unbind_topic) as unbind:
                        reply = self.router.handle_update(update)
                    unbind.assert_called_once_with(-10099, 10)
                self.assertEqual(reply.text, "已解除当前 Topic/会话的项目绑定。")
                self.assertIsNone(self.fixture.store.get(-10099, 10))
                self.assertNotIn("-10099:10", self.router._awaiting_new_session)
                self.assertNotIn("perm", self.router._pending_perms)
                self.assertTrue(pending.event.is_set())
                self.assertEqual(pending.selected_outcome, {"outcome": {"outcome": "cancelled"}})
                reply = self.router.handle_update(update)
                self.assertEqual(reply.text, "当前 Topic/会话尚未绑定任何项目。")
                reset.assert_called_once_with("-10099:10")
                self.assertEqual(self.router.acp_manager.reset_topic.call_count, 2)
                self.router.acp_manager.reset_topic.assert_called_with("-10099:10")
                self.assertNotIn("-10099:10", self.router._auto_approve_topics)
