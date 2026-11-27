"""agy-telegram-bot Phase 2 (--project stream-json / /new <会话名> / 交互式选会话) 单元测试。"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agy_telegram.acp_client import AcpManager, AcpTopicRunner  # noqa: E402
from agy_telegram.agy_ro import get_last_qa, get_recent_qa  # noqa: E402
from agy_telegram.agy_runner import AgyTopicRunner, RunnerManager  # noqa: E402
from agy_telegram.auto_delete import TopicMessageTracker  # noqa: E402
from agy_telegram.bot import BotRouter, _is_project_rw_permission  # noqa: E402
from agy_telegram.config import BotConfig  # noqa: E402
from agy_telegram.formatter import format_status_footer, markdown_to_tg_html, split_markdown_chunks  # noqa: E402
from agy_telegram.topic_store import TopicBinding, TopicStore  # noqa: E402

MOCK_STREAM_SCRIPT = r"""
import json, sys

args = sys.argv[1:]
project_id = ""
conv_id = ""
prompt = ""
i = 0
while i < len(args):
    a = args[i]
    if a == "--project" and i + 1 < len(args):
        project_id = args[i + 1]
        i += 2
    elif a == "-r" and i + 1 < len(args):
        conv_id = args[i + 1]
        i += 2
    elif a == "-p" and i + 1 < len(args):
        prompt = args[i + 1]
        i += 2
    else:
        i += 1

if not conv_id:
    conv_id = "new-sess-uuid-1234"

print(json.dumps({"event": "init", "conversation_id": conv_id, "init": {"cwd": "/work/Projects/agy-cli"}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 0, "state": "DONE", "step_type": "user_input"}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "收到[" + project_id + "]: "}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": prompt}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "收到[" + project_id + "]: " + prompt}}), flush=True)
"""


class FakeTgClient:
    def __init__(self) -> None:
        self.messages: dict[int, str] = {}
        self._next_mid = 100
        self.answered_cbs: list[str] = []

    def send_one(
        self,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        reply_markup: dict | None = None,
        use_html: bool = True,
    ) -> dict:
        mid = self._next_mid
        self._next_mid += 1
        self.messages[mid] = text
        if not hasattr(self, "markups"):
            self.markups = {}
        self.markups[mid] = reply_markup
        return {"message_id": mid, "date": 1700000000}

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict | None = None,
        use_html: bool = True,
    ) -> dict:
        if not hasattr(self, "markups"):
            self.markups = {}
        self.markups[message_id] = reply_markup
        self.messages[message_id] = text
        return {"message_id": message_id}

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        self.answered_cbs.append(callback_query_id)

    def send_message(self, chat_id, text, message_thread_id=None, **kwargs):
        return [self.send_one(chat_id, text, message_thread_id, **kwargs)]

    def get_file(self, file_id: str) -> dict:
        return {"file_id": file_id, "file_path": f"photos/{file_id}.jpg"}

    def download_file(self, file_path: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"FAKEJPEG")
        return dest


class TestBotPhase2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.proj_dir = self.tmp_path / "Projects" / "agy-cli"
        self.proj_dir.mkdir(parents=True)
        self.mock_py = self.tmp_path / "mock_agy.py"
        self.mock_py.write_text(MOCK_STREAM_SCRIPT, encoding="utf-8")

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
            ("old-conv-1111", "历史会话A", 12, "proj-1", "[]", "2026-11-26T12:00:00Z", b"", ""),
        )
        conn.commit()
        conn.close()

        self.state_file = self.tmp_path / "topics.json"
        self.store = TopicStore(self.state_file)
        self.store.bind(
            -10099,
            10,
            TopicBinding(project_id="proj-1", project_name="agy-cli", project_path=str(self.proj_dir)),
        )
        self.cfg = BotConfig(
            bot_token="123:ABC",
            allow_user_ids=frozenset({1001}),
            allowed_chat_ids=frozenset({-10099}),
            project_roots=(str(self.tmp_path / "Projects"),),
            state_file=self.state_file,
        )
        self.mgr = RunnerManager(
            runner_factory=lambda pid, path: AgyTopicRunner(
                project_id=pid,
                project_path=path,
                cmd_prefix=[sys.executable, "-B", str(self.mock_py)],
            )
        )
        self.router = BotRouter(
            self.cfg,
            self.store,
            runner_manager=self.mgr,
            db_path=self.db_path,
        )

    def tearDown(self) -> None:
        self.mgr.close_all()
        self.tmp.cleanup()

    def test_markdown_code_fence_split(self) -> None:
        code_body = "\n".join(f"print({i})" for i in range(400))
        text = f"说明:\n\n```python\n{code_body}\n```\n\n结束"
        parts = split_markdown_chunks(text, limit=600)
        self.assertGreater(len(parts), 2)
        for p in parts:
            self.assertLessEqual(len(p), 600)
            self.assertEqual(p.count("```") % 2, 0, f"未闭合代码块:\n{p}")

    def test_new_named_session_and_stream_chat(self) -> None:
        client = FakeTgClient()

        # 未给会话名时进入直接输入会话名模式（无需 ForceReply 引用），输入普通文本直接创建
        r_no_arg = self.router.handle_update(
            {"update_id": 1, "message": {"text": "/new", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}}
        )
        self.assertIn("请输入新会话名称", r_no_arg.text)
        self.assertNotIn("force_reply", r_no_arg.reply_markup or {})

        # 随后直接发送名称（不带 reply_to 引用）也能直接触发创建并清空等待态
        r_direct_name = self.router.handle_update(
            {"update_id": 101, "message": {"text": "直接输入名", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}},
            client=client,  # type: ignore[arg-type]
            spawn_worker=lambda fn: fn(),
        )
        self.assertIsNone(r_direct_name)
        self.assertEqual(self.store.get(-10099, 10).session_title, "直接输入名")

        # /new 修复登录校验 -> 先创建会话并命名后提示开始
        r_new = self.router.handle_update(
            {"update_id": 2, "message": {"text": "/new 修复登录校验", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}},
            client=client,  # type: ignore[arg-type]
            spawn_worker=lambda fn: fn(),
        )
        self.assertIsNone(r_new)
        binding = self.store.get(-10099, 10)
        self.assertEqual(binding.conversation_id, "new-sess-uuid-1234")
        self.assertEqual(binding.session_title, "修复登录校验")
        last_msg = list(client.messages.values())[-1]
        self.assertIn("会话已创建并就绪", last_msg)
        self.assertIn("修复登录校验", last_msg)

        # 模拟 agy 已将新会话写入本地数据库
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("new-sess-uuid-1234", "修复登录校验", 1, "proj-1", "[]", "2026-11-26T12:01:00Z", b"", ""),
        )
        conn.commit()
        conn.close()

        # 发送普通消息，携带 --project proj-1 和 -r new-sess-uuid-1234
        r_chat = self.router.handle_update(
            {"update_id": 3, "message": {"text": "你好", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}},
            client=client,  # type: ignore[arg-type]
            spawn_worker=lambda fn: fn(),
        )
        self.assertIsNone(r_chat)
        final_reply = list(client.messages.values())[-1]
        self.assertEqual(final_reply, "收到[proj-1]: 你好")

    def test_interactive_resume_callback_selects_conversation(self) -> None:
        client = FakeTgClient()
        # /resume 或 常驻按钮 💬 选择会话
        r_res = self.router.handle_update(
            {"update_id": 4, "message": {"text": "💬 选择会话", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}}
        )
        buttons = r_res.reply_markup["inline_keyboard"]
        self.assertEqual(buttons[0][0]["callback_data"], "sc:old-conv-1111")

        # 模拟用户点击按钮
        cb_upd = {
            "update_id": 5,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": 1001},
                "data": "sc:old-conv-1111",
                "message": {"message_id": 100, "chat": {"id": -10099}, "message_thread_id": 10},
            },
        }
        self.router.handle_update(cb_upd, client=client)  # type: ignore[arg-type]
        self.assertEqual(client.answered_cbs, ["cb-1"])
        binding = self.store.get(-10099, 10)
        self.assertEqual(binding.conversation_id, "old-conv-1111")
        self.assertEqual(binding.session_title, "历史会话A")

        # 另一个 Topic (thread_id=20) 绑定同一项目后，禁止再选择 old-conv-1111
        self.store.bind(
            -10099,
            20,
            TopicBinding(project_id="proj-1", project_name="agy-cli", project_path=str(self.proj_dir)),
        )
        r_res2 = self.router.handle_update(
            {"update_id": 6, "message": {"text": "/resume", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 20}}
        )
        self.assertIn("🔒 ", r_res2.reply_markup["inline_keyboard"][0][0]["text"])

        cb_dup = {
            "update_id": 7,
            "callback_query": {
                "id": "cb-2",
                "from": {"id": 1001},
                "data": "sc:old-conv-1111",
                "message": {"message_id": 101, "chat": {"id": -10099}, "message_thread_id": 20},
            },
        }
        self.router.handle_update(cb_dup, client=client)  # type: ignore[arg-type]
        self.assertIn("禁止绑定", client.messages[101])
        self.assertEqual(self.store.get(-10099, 20).conversation_id, "")

    def test_markdown_to_tg_html(self) -> None:
        raw = (
            "### 标题\n"
            "> 引用内容\n"
            "- 列表项 *斜体* 和 ~~删除~~\n"
            "测试 **加粗** 与 `a < b` 以及 [官网](https://example.com):\n"
            "```python\nx = 1 & 2\n```"
        )
        rendered = markdown_to_tg_html(raw)
        self.assertIn("<b>标题</b>", rendered)
        self.assertIn("<blockquote>引用内容</blockquote>", rendered)
        self.assertIn("• 列表项 <i>斜体</i> 和 <s>删除</s>", rendered)
        self.assertIn('<a href="https://example.com">官网</a>', rendered)
        self.assertIn("<b>加粗</b>", rendered)
        self.assertIn("<code>a &lt; b</code>", rendered)
        self.assertIn('<pre><code class="language-python">x = 1 &amp; 2</code></pre>', rendered)

        # 含 * 的链接和交叉 * 不应破坏 HTML 标签配对
        tricky = markdown_to_tg_html("看 [链接](https://example.com/?a=*1*&b=2) 和 *a **b* c**")
        self.assertIn('href="https://example.com/?a=*1*&amp;b=2"', tricky)
        self.assertEqual(tricky.count("<b>"), tricky.count("</b>"))
        self.assertEqual(tricky.count("<i>"), tricky.count("</i>"))

    def test_format_status_footer(self) -> None:
        footer = format_status_footer(
            "agy-cli",
            {
                "quota": {
                    "gemini-5h": {"reset_in_seconds": 3600, "remaining_pct": 85},
                    "gemini-weekly": {"reset_in_seconds": 86400 * 2, "remaining_pct": 60},
                },
                "model": "gemini-3-pro",
                "effort": "high",
            },
        )
        self.assertEqual(
            footer,
            "agy-cli · 5h reset 1h0m · 7d reset 2d0h · 5h 85% · weekly 60% · gemini-3-pro · high",
        )

    def test_deleted_conversation_auto_unbind_and_reject_chat(self) -> None:
        self.store.bind(
            -10099,
            30,
            TopicBinding(
                project_id="proj-1",
                project_name="agy-cli",
                project_path=str(self.proj_dir),
                conversation_id="missing-conv-9999",
                session_title="已删除会话",
            ),
        )
        client = FakeTgClient()
        res = self.router.handle_update(
            {
                "update_id": 8,
                "message": {
                    "text": "继续聊",
                    "chat": {"id": -10099},
                    "from": {"id": 1001},
                    "message_thread_id": 30,
                },
            },
            client=client,  # type: ignore[arg-type]
        )
        self.assertIsNotNone(res)
        self.assertIn("已在本地删除", res.text)
        self.assertIn("拒绝发送", res.text)
        self.assertFalse(res.track_command_delete)
        updated = self.store.get(-10099, 30)
        self.assertIsNotNone(updated)
        self.assertEqual(updated.conversation_id, "")
        self.assertEqual(updated.session_title, "")

    def test_stop_reply_skips_command_auto_delete(self) -> None:
        class BusyMgr(RunnerManager):
            def cancel_topic(self, topic_key: str) -> bool:
                return True

        router = BotRouter(self.cfg, self.store, runner_manager=BusyMgr(), db_path=self.db_path)
        res = router.handle_update(
            {"update_id": 9, "message": {"text": "/stop", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}}
        )
        self.assertIsNotNone(res)
        self.assertTrue(res.text.startswith("⏹ 已停止执行。"))
        self.assertFalse(res.track_command_delete)

    def test_get_last_qa_from_transcript(self) -> None:
        brain_root = self.tmp_path / "brain"
        log_dir = brain_root / "conv-123" / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        (log_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n第一个问题\n</USER_REQUEST>"}),
                    json.dumps({"type": "PLANNER_RESPONSE", "content": "第一个回复"}),
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n最新问题\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"}),
                    json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]}),
                    json.dumps({"type": "PLANNER_RESPONSE", "content": "最新回复内容"}),
                ]
            ),
            encoding="utf-8",
        )
        qa = get_last_qa("conv-123", brain_roots=(brain_root,))
        self.assertEqual(qa, ("最新问题", "最新回复内容"))
        recent = get_recent_qa("conv-123", limit=2, brain_roots=(brain_root,))
        self.assertEqual(recent, [("第一个问题", "第一个回复"), ("最新问题", "最新回复内容")])

        self.store.bind(
            -10099,
            60,
            TopicBinding("proj-1", "agy-cli", str(self.proj_dir), "conv-123", "历史测试"),
        )
        r_hist = self.router.handle_update(
            {"update_id": 60, "message": {"text": "/last", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 60}}
        )
        self.assertIsNotNone(r_hist)
        cbs = [b["callback_data"] for row in (r_hist.reply_markup or {}).get("inline_keyboard", []) for b in row]
        for n in range(1, 6):
            self.assertIn(f"hist:{n}", cbs)

    def test_acp_permission_inline_button_approval(self) -> None:
        mock_acp = self.tmp_path / "mock_acp.py"
        mock_acp.write_text(
            """
import json, sys
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    m = req.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif m in ("session/resume", "session/load"):
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": req["params"]["sessionId"]}}), flush=True)
    elif m == "session/prompt":
        sid = req["params"]["sessionId"]
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {
                "toolCall": {"title": "执行测试命令", "kind": "execute", "rawInput": {"command": "echo ok"}},
                "options": [
                    {"optionId": "allow_once", "name": "允许一次", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "拒绝", "kind": "reject_once"},
                ],
            },
        }), flush=True)
        resp_line = sys.stdin.readline().strip()
        perm_resp = json.loads(resp_line)
        opt = perm_resp.get("result", {}).get("outcome", {}).get("optionId", "")
        text = "授权通过并执行成功" if opt == "allow_once" else f"被拒绝:{opt}"
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}},
        }), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
""",
            encoding="utf-8",
        )
        self.store.bind(
            -10099,
            40,
            TopicBinding(
                project_id="proj-1",
                project_name="agy-cli",
                project_path=str(self.proj_dir),
                conversation_id="old-conv-1111",
                session_title="历史会话A",
            ),
        )
        acp_mgr = AcpManager(
            runner_factory=lambda path, pid: AcpTopicRunner(
                path,
                project_id=pid,
                cmd=[sys.executable, "-B", str(mock_acp)],
            )
        )
        router = BotRouter(
            self.cfg,
            self.store,
            runner_manager=self.mgr,
            db_path=self.db_path,
            acp_manager=acp_mgr,
        )
        client = FakeTgClient()
        try:
            res = router.handle_update(
                {"update_id": 20, "message": {"text": "跑测试", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 40}},
                client=client,  # type: ignore[arg-type]
            )
            self.assertIsNone(res)

            perm_mid = None
            allow_cb = ""
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                for mid, text in list(client.messages.items()):
                    if "需要授权确认" in text:
                        perm_mid = mid
                        kb = client.markups.get(mid) or {}
                        allow_cb = kb["inline_keyboard"][0][0]["callback_data"]
                        break
                if perm_mid is not None:
                    break
                time.sleep(0.05)

            self.assertIsNotNone(perm_mid)
            self.assertTrue(allow_cb.startswith("pm:"))
            flat_btns = [btn for row in (client.markups.get(perm_mid) or {}).get("inline_keyboard", []) for btn in row]
            self.assertEqual(len(flat_btns), 3)
            self.assertTrue(any(b["text"] == "🔓 本会话自动通过" and b["callback_data"].endswith(":auto") for b in flat_btns))

            router.handle_update(
                {
                    "update_id": 21,
                    "callback_query": {
                        "id": "cb-perm-1",
                        "from": {"id": 1001},
                        "data": allow_cb,
                        "message": {"message_id": perm_mid, "chat": {"id": -10099}, "message_thread_id": 40},
                    },
                },
                client=client,  # type: ignore[arg-type]
            )
            router.wait_workers(timeout=5.0)
            self.assertIn("已授权选择：**允许一次**", client.messages[perm_mid])
            all_texts = "\n".join(client.messages.values())
            self.assertIn("授权通过并执行成功", all_texts)
        finally:
            acp_mgr.close_all()

    def test_clear_command_clears_topic_history_and_keeps_binding(self) -> None:
        tracker = TopicMessageTracker(self.tmp_path / "topic_msgs.json")
        tracker.record(-10099, 50, 701)
        tracker.record(-10099, 50, 702)
        tracker.record(-10099, 50, 703)

        class DelClient(FakeTgClient):
            def __init__(self) -> None:
                super().__init__()
                self.deleted: list[tuple[int, int]] = []

            def delete_message(self, chat_id: int, message_id: int) -> bool:
                self.deleted.append((chat_id, message_id))
                return True

        router = BotRouter(
            self.cfg,
            self.store,
            runner_manager=self.mgr,
            db_path=self.db_path,
            topic_tracker=tracker,
        )
        self.store.bind(
            -10099,
            50,
            TopicBinding(
                project_id="proj-1",
                project_name="agy-cli",
                project_path=str(self.proj_dir),
                conversation_id="old-conv-1111",
                session_title="历史会话A",
            ),
        )
        dc = DelClient()
        res = router.handle_update(
            {"update_id": 30, "message": {"message_id": 703, "text": "/clear", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 50}},
            client=dc,  # type: ignore[arg-type]
        )
        self.assertIsNotNone(res)
        self.assertIn("共 3 条", res.text)
        self.assertIn("inline_keyboard", res.reply_markup or {})
        self.assertEqual(dc.deleted, [(-10099, 703), (-10099, 702), (-10099, 701)])
        b = self.store.get(-10099, 50)
        self.assertIsNotNone(b)
        self.assertEqual(b.project_id, "proj-1")
        self.assertEqual(b.conversation_id, "old-conv-1111")
        self.assertEqual(b.session_title, "历史会话A")

    def test_photo_message_downloads_and_forwards_path(self) -> None:
        self.store.bind(
            -10099,
            51,
            TopicBinding(
                project_id="proj-1",
                project_name="agy-cli",
                project_path=str(self.proj_dir),
                conversation_id="old-conv-1111",
                session_title="历史会话A",
            ),
        )
        client = FakeTgClient()
        res = self.router.handle_update(
            {
                "update_id": 31,
                "message": {
                    "photo": [{"file_id": "small_1"}, {"file_id": "big_photo_999"}],
                    "caption": "看看这张图",
                    "chat": {"id": -10099},
                    "from": {"id": 1001},
                    "message_thread_id": 51,
                },
            },
            client=client,  # type: ignore[arg-type]
            spawn_worker=lambda fn: fn(),
        )
        self.assertIsNone(res)
        all_texts = "\n".join(client.messages.values())
        self.assertIn("看看这张图", all_texts)
        self.assertIn(".agy-telegram-bot-uploads", all_texts)
        uploads = list((self.proj_dir / ".agy-telegram-bot-uploads").glob("*big_phot*.jpg"))
        self.assertEqual(len(uploads), 1)

    def test_document_attachment_and_model_usage_commands(self) -> None:
        self.store.bind(
            -10099,
            52,
            TopicBinding(
                project_id="proj-1",
                project_name="agy-cli",
                project_path=str(self.proj_dir),
                conversation_id="old-conv-1111",
                session_title="历史会话A",
            ),
        )
        client = FakeTgClient()
        res_doc = self.router.handle_update(
            {
                "update_id": 32,
                "message": {
                    "document": {
                        "file_id": "doc_abc123",
                        "file_name": "../report.md",
                        "mime_type": "text/markdown",
                        "file_size": 1024,
                    },
                    "caption": "总结文档",
                    "chat": {"id": -10099},
                    "from": {"id": 1001},
                    "message_thread_id": 52,
                },
            },
            client=client,  # type: ignore[arg-type]
            spawn_worker=lambda fn: fn(),
        )
        self.assertIsNone(res_doc)
        all_texts = "\n".join(client.messages.values())
        self.assertIn("总结文档", all_texts)
        doc_uploads = list((self.proj_dir / ".agy-telegram-bot-uploads").glob("*_report.md"))
        self.assertEqual(len(doc_uploads), 1)

        r_model = self.router.handle_update(
            {"update_id": 33, "message": {"text": "/model", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 52}}
        )
        r_usage = self.router.handle_update(
            {"update_id": 34, "message": {"text": "/usage", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 52}}
        )
        self.assertIn("模型与模式设置", r_model.text)
        self.assertIn("正在查询", r_usage.text)

    def test_inline_menu_panel_navigation(self) -> None:
        client = FakeTgClient()
        r_menu = self.router.handle_update(
            {"update_id": 40, "message": {"text": "/menu", "chat": {"id": -10099}, "from": {"id": 1001}, "message_thread_id": 10}}
        )
        self.assertIsNotNone(r_menu)
        kb_rows = (r_menu.reply_markup or {}).get("inline_keyboard") or []
        cbs = [b["callback_data"] for row in kb_rows for b in row]
        self.assertIn("menu:proj", cbs)
        self.assertIn("menu:resume", cbs)
        self.assertIn("menu:new", cbs)

        self.router.handle_update(
            {
                "update_id": 41,
                "callback_query": {
                    "id": "cb-menu-1",
                    "from": {"id": 1001},
                    "data": "menu:whoami",
                    "message": {"message_id": 300, "chat": {"id": -10099}, "message_thread_id": 10},
                },
            },
            client=client,  # type: ignore[arg-type]
        )
        self.assertIn("`1001`", client.messages[300])

        self.router.handle_update(
            {
                "update_id": 42,
                "callback_query": {
                    "id": "cb-menu-2",
                    "from": {"id": 1001},
                    "data": "menu:home",
                    "message": {"message_id": 300, "chat": {"id": -10099}, "message_thread_id": 10},
                },
            },
            client=client,  # type: ignore[arg-type]
        )
        self.assertIn("- `/proj`", client.messages[300])

        # 点击普通消息下方的紧凑入口 menu:open 时，应新发独立主菜单消息而不覆盖原消息 300
        before_cnt = len(client.messages)
        self.router.handle_update(
            {
                "update_id": 43,
                "callback_query": {
                    "id": "cb-menu-open",
                    "from": {"id": 1001},
                    "data": "menu:open",
                    "message": {"message_id": 300, "chat": {"id": -10099}, "message_thread_id": 10},
                },
            },
            client=client,  # type: ignore[arg-type]
        )
        self.assertEqual(len(client.messages), before_cnt + 1)

    def test_report_panels_run_in_worker(self) -> None:
        client = FakeTgClient()
        jobs = []
        self.store.set_conversation(-10099, 10, "old-conv-1111")
        with patch("agy_telegram.bot.run_agy_tui_report", return_value="Credits remaining: 42") as report:
            for data in ("menu:usage", "rep:usage", "rep:credits", "rep:context"):
                self.router.handle_update({"callback_query": {
                    "id": data, "data": data, "from": {"id": 1001},
                    "message": {"message_id": 300, "chat": {"id": -10099}, "message_thread_id": 10},
                }}, client=client, spawn_worker=jobs.append)
                self.assertIn("正在查询", client.messages[300])
                before = report.call_count
                jobs.pop()()
                self.assertEqual(report.call_count, before + 1)
                buttons = [b["callback_data"] for row in client.markups[300]["inline_keyboard"] for b in row]
                self.assertEqual(buttons, ["rep:usage", "rep:credits", "rep:context", "menu:home"])
            self.assertEqual(report.call_args.kwargs["conversation_id"], "old-conv-1111")
        with patch("agy_telegram.bot.run_agy_tui_report", side_effect=TimeoutError("timeout")):
            self.router._start_report(-10099, 10, "usage", client, lambda fn: fn())
        self.assertIn("查询失败", list(client.messages.values())[-1])

    def test_diff_command_and_menu_require_binding(self) -> None:
        with patch("agy_telegram.bot.run_git_diff_raw", return_value=(True, "变更摘要")) as diff:
            for thread in (10, 999):
                reply = self.router.handle_update({"message": {"text": "/diff", "chat": {"id": -10099},
                    "from": {"id": 1001}, "message_thread_id": thread}})
                self.assertIn("变更摘要" if thread == 10 else "尚未绑定", reply.text)
            self.assertEqual(diff.call_count, 1)
            reply = self.router.handle_update({"callback_query": {"data": "menu:diff", "from": {"id": 1001},
                "message": {"chat": {"id": -10099}, "message_thread_id": 10}}})
            self.assertIn("变更摘要", reply.text)

    def test_voice_prompt_and_generated_images(self) -> None:
        self.store.set_conversation(-10099, 10, "old-conv-1111")
        client = FakeTgClient()
        images = [self.proj_dir / "one.png", self.proj_dir / "two.png"]
        from unittest.mock import Mock
        client.send_photo = Mock(side_effect=[RuntimeError("upload failed"), {}])
        with patch("agy_telegram.bot.transcribe_audio_with_agy", return_value="画一只猫") as stt, patch(
            "agy_telegram.bot.find_safe_local_images", return_value=images
        ), self.assertLogs("agy_telegram.bot", level="WARNING"):
            self.router.handle_update({"message": {"voice": {"file_id": "voice123"}, "chat": {"id": -10099},
                "from": {"id": 1001}, "message_thread_id": 10}}, client=client, spawn_worker=lambda fn: fn())
        self.assertIn(".agy-telegram-bot-uploads", str(stt.call_args.args[0]))
        text = "\n".join(client.messages.values())
        self.assertIn("识别结果", text)
        self.assertIn("收到[proj-1]: 画一只猫", text)
        self.assertEqual(client.send_photo.call_count, 2)
        self.assertEqual(client.send_photo.call_args.kwargs["message_thread_id"], 10)

    def test_send_photo_multipart_retry_and_tracking(self) -> None:
        import httpx
        from agy_telegram.tg_client import TelegramClient
        calls = []
        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(429, json={"parameters": {"retry_after": 0}})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 7, "date": 123}})
        sent = []
        client = TelegramClient("test", on_sent=lambda *args: sent.append(args))
        client._client.close()
        client._client = httpx.Client(transport=httpx.MockTransport(handler))
        image = self.proj_dir / "output.png"
        image.write_bytes(b"image-content")
        try:
            client.send_photo(-10099, image, caption="test", message_thread_id=10)
            self.assertEqual(len(calls), 2)
            self.assertIn(b"image-content", calls[-1].content)
            self.assertIn(b'name="message_thread_id"', calls[-1].content)
            self.assertEqual(sent, [(-10099, 7, 123, 10)])
        finally:
            client.close()

    def test_project_rw_permission_helper(self) -> None:
        proj = str(self.proj_dir)
        in_proj = {
            "toolCall": {
                "kind": "edit",
                "name": "edit_file",
                "locations": [{"path": str(self.proj_dir / "src" / "a.py")}],
            }
        }
        outside_proj = {
            "toolCall": {
                "kind": "edit",
                "name": "edit_file",
                "locations": [{"path": "/etc/passwd"}],
            }
        }
        exec_cmd = {
            "toolCall": {
                "kind": "execute",
                "name": "run_command",
                "rawInput": {"CommandLine": "ls"},
            }
        }
        self.assertTrue(_is_project_rw_permission(in_proj, proj))
        self.assertFalse(_is_project_rw_permission(outside_proj, proj))
        self.assertFalse(_is_project_rw_permission(exec_cmd, proj))

    def test_stream_writer_recovers_deleted_message(self) -> None:
        import httpx
        from agy_telegram.tg_client import StreamMessageWriter

        class FlakyClient(FakeTgClient):
            def __init__(self) -> None:
                super().__init__()
                self.edit_failed_once = False

            def edit_message_text(
                self,
                chat_id: int,
                message_id: int,
                text: str,
                reply_markup: dict | None = None,
                use_html: bool = True,
            ) -> dict:
                if not self.edit_failed_once:
                    self.edit_failed_once = True
                    req = httpx.Request("POST", "https://api.telegram.org/botx/editMessageText")
                    resp = httpx.Response(400, json={"ok": False, "description": "Bad Request: message to edit not found"}, request=req)
                    raise httpx.HTTPStatusError("400", request=req, response=resp)
                return super().edit_message_text(chat_id, message_id, text, reply_markup=reply_markup, use_html=use_html)

        fc = FlakyClient()
        writer = StreamMessageWriter(fc, -10099, 10, throttle_seconds=0.0)  # type: ignore[arg-type]
        writer.update("思考中...", final=True)
        old_mid = writer._msg_ids[0]
        writer.update("最终正文内容", final=True, reply_markup={"inline_keyboard": [[{"text": "📋 主菜单", "callback_data": "menu:open"}]]})
        self.assertNotEqual(writer._msg_ids[0], old_mid)
        self.assertEqual(fc.messages[writer._msg_ids[0]], "最终正文内容")

    def test_acp_close_during_read_no_nonetype_error(self) -> None:
        import io
        runner = AcpTopicRunner(str(self.proj_dir))

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = io.StringIO("")
                self.stderr = io.StringIO("")

        fp = FakeProc()
        runner._proc = fp  # type: ignore[assignment]
        # 模拟 close() 在读取 EOF 前已将 self._proc 置 None
        orig_readline = fp.stdout.readline

        def _eof_after_close() -> str:
            runner._proc = None
            return orig_readline()

        fp.stdout.readline = _eof_after_close  # type: ignore[method-assign]
        res = runner._read_until_response(1)
        self.assertEqual(res.get("stopReason"), "cancelled")


if __name__ == "__main__":
    unittest.main()
