from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agy_telegram.agy_ro import parse_pc_default_model  # noqa: E402
from agy_telegram.permissions import is_settings_allowed_permission  # noqa: E402
from agy_telegram.tg_client import StreamMessageWriter  # noqa: E402
from agy_telegram.topic_store import TopicBinding, TopicStore  # noqa: E402
from agy_telegram.ui.pagination import PageCache, paginate_text  # noqa: E402


class UiFeaturesTests(unittest.TestCase):
    def test_paginate_text_max_pages_and_cache_persistence(self) -> None:
        body = "\n".join(f"diff --git a/f{i}.py b/f{i}.py\n+line {i} " + ("x" * 120) for i in range(120))
        pages = paginate_text(body, header="📝 **Git 变更摘要**", page_chars=800, max_pages=4, code_lang="diff")
        self.assertEqual(len(pages), 4)
        self.assertIn("第 1/4 页", pages[0])
        self.assertIn("```diff\n", pages[0])
        self.assertIn("已达手机端展示上限", pages[-1])

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "pages_cache.json"
            c1 = PageCache(cache_file)
            token = c1.put(pages, back_cb="menu:home")
            c2 = PageCache(cache_file)
            page2 = c2.get(token, 1)
            self.assertIsNotNone(page2)
            txt, kb = page2
            self.assertIn("第 2/4 页", txt)
            cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
            self.assertIn(f"pg:{token}:0", cbs)
            self.assertIn(f"pg:{token}:2", cbs)

    def test_topic_store_persists_config_and_auto_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            s1 = TopicStore(state)
            s1.bind(-100, 1, TopicBinding("p1", "proj", tmp, "conv-1", "标题"))
            s1.set_topic_config(-100, 1, model="gemini-4-neon", effort="high", mode="auto")
            s1.set_auto_approve(-100, 1, "conv-1")

            s2 = TopicStore(state)
            b = s2.get(-100, 1)
            self.assertIsNotNone(b)
            self.assertEqual((b.model, b.effort, b.mode, b.auto_approve_cid), ("gemini-4-neon", "high", "auto", "conv-1"))

            # 切换会话时，旧会话的 auto_approve_cid 自动失效
            s2.set_conversation(-100, 1, "conv-2", "新会话")
            b2 = s2.get(-100, 1)
            self.assertEqual(b2.auto_approve_cid, "")
            self.assertEqual(b2.mode, "auto")

    def test_pc_default_model_mapping_and_settings_allow_rules(self) -> None:
        self.assertEqual(parse_pc_default_model("Gemini 4 Hydrogen (Medium)"), ("gemini-4-hydrogen", "medium"))
        self.assertEqual(parse_pc_default_model("Claude Opus 5.5 (High)"), ("claude-opus-5-5", "high"))
        self.assertEqual(parse_pc_default_model("Orchestrator (Neon)"), ("gemini-pro-orchestrator-neon", ""))

        rules = [
            "command(/work/Projects/agy-cli/install.sh)",
            "write_file(/tmp/safe_dir)",
            "mcp(codex/codex_run)",
        ]
        # 安全命中
        self.assertTrue(is_settings_allowed_permission(
            {"toolCall": {"kind": "execute", "name": "run_command", "rawInput": {"CommandLine": "/work/Projects/agy-cli/install.sh --with-telegram"}}},
            rules,
        ))
        # 含链式符号拒绝自动放行
        self.assertFalse(is_settings_allowed_permission(
            {"toolCall": {"kind": "execute", "name": "run_command", "rawInput": {"CommandLine": "/work/Projects/agy-cli/install.sh && rm -rf /"}}},
            rules,
        ))
        # write_file 路径命中与越界拒绝
        self.assertTrue(is_settings_allowed_permission(
            {"toolCall": {"kind": "edit", "name": "edit_file", "locations": [{"path": "/tmp/safe_dir/a.txt"}]}},
            rules,
        ))
        self.assertFalse(is_settings_allowed_permission(
            {"toolCall": {"kind": "edit", "name": "edit_file", "locations": [{"path": "/etc/passwd"}]}},
            rules,
        ))
        # mcp 规则命中
        self.assertTrue(is_settings_allowed_permission(
            {"toolCall": {"name": "call_mcp_tool", "rawInput": {"ServerName": "codex", "ToolName": "codex_run"}}},
            rules,
        ))

    def test_stream_writer_finalize_paged_deletes_tail_and_updates_first(self) -> None:
        client = Mock()
        client.send_one.side_effect = [{"message_id": 10}, {"message_id": 11}]
        writer = StreamMessageWriter(client, -100, 5, throttle_seconds=0)
        with __import__("unittest.mock").mock.patch("agy_telegram.tg_client.split_markdown_chunks", return_value=["p1", "p2"]):
            writer.update("p1\np2")
        self.assertEqual(writer._msg_ids, [10, 11])
        kb = {"inline_keyboard": [[{"text": "1/2", "callback_data": "pg:noop"}]]}
        writer.finalize_paged("第1页正文", reply_markup=kb)
        client.edit_message_text.assert_called_once_with(-100, 10, "第1页正文", reply_markup=kb, use_html=True)
        client.delete_message.assert_called_once_with(-100, 11)
        self.assertEqual(writer._msg_ids, [10])

    def test_btw_runs_concurrently_even_when_main_session_busy(self) -> None:
        from unittest.mock import patch
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(bot_token="123:ABC", project_roots=(tmp,), allow_user_ids=(1001,), state_file=Path(tmp) / "state.json")
            proj = Path(tmp) / "demo"
            proj.mkdir()
            store = TopicStore(Path(tmp) / "state.json")
            store.bind(-100, 1, TopicBinding("p1", "demo", str(proj), "conv-1", "主会话"))
            acp_mgr = Mock()
            acp_mgr.get_runner.return_value.is_busy = True
            router = BotRouter(cfg, store, acp_manager=acp_mgr)
            client = Mock()
            client.send_one.return_value = {"message_id": 88}

            with patch("agy_telegram.bot.run_btw_question", return_value="旁路答案OK") as btw_mock:
                res = router.handle_update(
                    {"message": {"text": "/btw 这是啥", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                    client=client,
                    spawn_worker=lambda fn: fn(),
                )
            self.assertIsNone(res)
            btw_mock.assert_called_once()
            self.assertIn("旁路答案OK", client.edit_message_text.call_args.args[2])
            router.close()

    def test_export_md_and_env_panels(self) -> None:
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig
        from agy_telegram.commands.extras import list_agents_summary

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(bot_token="123:ABC", project_roots=(tmp,), allow_user_ids=(1001,), state_file=Path(tmp) / "state.json")
            proj = Path(tmp) / "demo"
            (proj / ".agents" / "agents").mkdir(parents=True)
            (proj / ".agents" / "agents" / "reviewer.md").write_text("# Reviewer\n代码审查专家\n", encoding="utf-8")
            store = TopicStore(Path(tmp) / "state.json")
            store.bind(-100, 1, TopicBinding("p1", "demo", str(proj), "conv-1", "主会话"))
            router = BotRouter(cfg, store)
            client = Mock()

            # 1. 环境面板 /agents 与 env:mcp 回调（仅列名称不含长描述）
            agent_txt = list_agents_summary(str(proj))
            self.assertIn("reviewer", agent_txt)
            self.assertNotIn("代码审查专家", agent_txt)
            r1 = router.handle_update(
                {"message": {"text": "/agents", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIsNotNone(r1)
            self.assertIn("reviewer", r1.text)
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb1",
                        "data": "env:mcp",
                        "from": {"id": 1001},
                        "message": {"message_id": 50, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
            )
            mcp_out = client.edit_message_text.call_args.args[2]
            self.assertTrue(len(mcp_out.strip()) > 0)
            self.assertNotIn("click.json", mcp_out)

            # 2. pg:export:<token> 导出 .md 文档
            token = router._page_cache.put(["第1页", "第2页"], back_cb="menu:home", raw_body="# 完整报告\n详细内容")
            _, kb = router._page_cache.get(token, 0)
            cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
            self.assertIn(f"pg:export:{token}", cbs)
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb2",
                        "data": f"pg:export:{token}",
                        "from": {"id": 1001},
                        "message": {"message_id": 51, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
            )
            client.send_document.assert_called_once()
            self.assertEqual(client.send_document.call_args.args[1], f"agy-export-{token}.md")
            self.assertIn(b"# \xe5\xae\x8c\xe6\x95\xb4\xe6\x8a\xa5\xe5\x91\x8a", client.send_document.call_args.args[2])
            router.close()

    def test_sandbox_toggle_and_acp_manager_rebuild(self) -> None:
        from agy_telegram.acp_client import AcpManager
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(bot_token="123:ABC", project_roots=(tmp,), allow_user_ids=(1001,), state_file=Path(tmp) / "state.json")
            proj = Path(tmp) / "demo"
            proj.mkdir()
            store = TopicStore(Path(tmp) / "state.json")
            store.bind(-100, 1, TopicBinding("p1", "demo", str(proj), "conv-1", "主会话"))
            acp_mgr = AcpManager()
            router = BotRouter(cfg, store, acp_manager=acp_mgr)
            client = Mock()

            r_init = acp_mgr.get_runner("-100:1", str(proj), "p1", sandbox=False)
            self.assertFalse(r_init.sandbox)

            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb_sb",
                        "data": "cfg:toggle:sandbox",
                        "from": {"id": 1001},
                        "message": {"message_id": 60, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
            )
            updated = store.get(-100, 1)
            self.assertTrue(updated.sandbox)
            r_new = acp_mgr.get_runner("-100:1", str(proj), "p1", sandbox=True)
            self.assertIsNot(r_init, r_new)
            self.assertTrue(r_new.sandbox)
            self.assertIn("开启", client.edit_message_text.call_args.args[2])
            acp_mgr.close_all()
            router.close()

    def test_acp_runner_sends_image_blocks_and_thought_callback(self) -> None:
        from agy_telegram.acp_client import AcpTopicRunner

        runner = AcpTopicRunner("/tmp")
        sent_payloads: list[dict] = []
        runner._ensure_session = lambda desired="": "sid-1"
        runner._send = lambda msg: sent_payloads.append(msg)

        def fake_read(rid, on_update=None, on_permission=None):
            if on_update:
                on_update({"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "先检查架构"}}})
                on_update({"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "已完成分析"}}})
            return {"stopReason": "end_turn"}

        runner._read_until_response = fake_read
        thoughts: list[str] = []
        full, sid, stop = runner.run_prompt(
            "看图",
            desired_session_id="sid-1",
            on_thought=thoughts.append,
            images=[("QUJD", "image/png")],
        )
        self.assertEqual((full, sid, stop), ("已完成分析", "sid-1", "end_turn"))
        self.assertEqual(thoughts, ["先检查架构"])
        prompt_items = sent_payloads[-1]["params"]["prompt"]
        self.assertEqual(prompt_items[0], {"type": "text", "text": "看图"})
        self.assertEqual(prompt_items[1], {"type": "image", "data": "QUJD", "mimeType": "image/png"})

    def test_busy_prompt_queue_and_title_session_ops(self) -> None:
        from unittest.mock import patch
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(bot_token="123:ABC", project_roots=(tmp,), allow_user_ids=(1001,), state_file=Path(tmp) / "state.json")
            proj = Path(tmp) / "demo"
            proj.mkdir()
            store = TopicStore(Path(tmp) / "state.json")
            store.bind(-100, 1, TopicBinding("p1", "demo", str(proj), "conv-1", "旧标题"))
            acp_mgr = Mock()
            acp_runner = acp_mgr.get_runner.return_value
            acp_runner.is_busy = True
            acp_runner.run_prompt.return_value = ("排队的回复", "conv-1", "end_turn")
            router = BotRouter(cfg, store, acp_manager=acp_mgr, db_path=Path(tmp) / "missing.db")
            client = Mock()
            client.send_one.return_value = {"message_id": 77}

            # /title 修改标题
            r_title = router.handle_update(
                {"message": {"text": "/title 新任务标题", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIn("新任务标题", r_title.text)
            self.assertEqual(store.get(-100, 1).session_title, "新任务标题")

            # 忙碌时发 /compact 应拦截
            r_cmp = router.handle_update(
                {"message": {"text": "/compact", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIn("正在执行中", r_cmp.text)

            # 忙碌时发普通消息应弹出 [⚡ 中断并发送 | 🕒 完成后发送]
            r_busy = router.handle_update(
                {"message": {"text": "第二条任务", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            cbs = [b["callback_data"] for row in r_busy.reply_markup["inline_keyboard"] for b in row]
            enqueue_cb = next(c for c in cbs if c.startswith("q:enqueue:"))

            # 点击完成后发送（仍忙碌则入队）
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb_q",
                        "data": enqueue_cb,
                        "from": {"id": 1001},
                        "message": {"message_id": 78, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
                spawn_worker=lambda fn: fn(),
            )
            self.assertIn("第 1 位", client.edit_message_text.call_args.args[2])
            self.assertEqual(len(router._queued_prompts["-100:1"]), 1)

            # 再入队第二条任务，然后通过 q:pop 按栈顺序（LIFO）逐一取消
            r_busy2 = router.handle_update(
                {"message": {"text": "第三条任务", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            cbs2 = [b["callback_data"] for row in r_busy2.reply_markup["inline_keyboard"] for b in row]
            enqueue_cb2 = next(c for c in cbs2 if c.startswith("q:enqueue:"))
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb_q2",
                        "data": enqueue_cb2,
                        "from": {"id": 1001},
                        "message": {"message_id": 79, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
                spawn_worker=lambda fn: fn(),
            )
            self.assertEqual(len(router._queued_prompts["-100:1"]), 2)
            # 确认返回键盘包含 q:pop:-100:1
            enq_kb = client.edit_message_text.call_args.kwargs["reply_markup"]
            pop_cb = next(
                b["callback_data"] for row in enq_kb["inline_keyboard"] for b in row if b["callback_data"].startswith("q:pop:")
            )
            # 第一次 pop：弹出最后入队的“第三条任务”，保留“第二条任务”
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb_pop1",
                        "data": pop_cb,
                        "from": {"id": 1001},
                        "message": {"message_id": 79, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
            )
            self.assertIn("第三条任务", client.edit_message_text.call_args.args[2])
            self.assertEqual(len(router._queued_prompts["-100:1"]), 1)
            self.assertEqual(router._queued_prompts["-100:1"][0]["stripped"], "第二条任务")
            # 第二次 pop：弹出“第二条任务”，队列清空
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb_pop2",
                        "data": pop_cb,
                        "from": {"id": 1001},
                        "message": {"message_id": 79, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
            )
            self.assertIn("第二条任务", client.edit_message_text.call_args.args[2])
            self.assertIn("队列已空", client.edit_message_text.call_args.args[2])
            self.assertNotIn("-100:1", router._queued_prompts)

            # 测试空闲时 /compact 回退到 ACP 摘要
            acp_runner.is_busy = False
            with patch("agy_telegram.bot.run_pty_session_command", return_value=(False, "no tty")):
                router.handle_update(
                    {"message": {"text": "/compact", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                    client=client,
                    spawn_worker=lambda fn: fn(),
                )
            self.assertIn("上下文摘要", client.edit_message_text.call_args.args[2])
            router.close()

    def test_hist_pagination_default_model_and_command_consistency(self) -> None:
        from unittest.mock import patch
        import re
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig
        from agy_telegram.ui.views import build_model_text, help_text

        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(bot_token="123:ABC", project_roots=(tmp,), allow_user_ids=(1001,), state_file=Path(tmp) / "state.json")
            proj = Path(tmp) / "demo"
            proj.mkdir()
            store = TopicStore(Path(tmp) / "state.json")
            store.bind(-100, 1, TopicBinding("p1", "demo", str(proj), "conv-1", "测试"))
            acp_mgr = Mock()
            acp_mgr.get_runner.return_value.get_config_options.return_value = [
                {"id": "model", "currentValue": "gemini-4-neon", "options": [
                    {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                    {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
                ]}
            ]
            router = BotRouter(cfg, store, acp_manager=acp_mgr, db_path=Path(tmp) / "missing.db")
            client = Mock()

            # 1. 未手动设置时使用 PC 默认模型（氢）
            with patch("agy_telegram.bot.load_agy_settings", return_value={"model": "Gemini 4 Hydrogen (Medium)"}), \
                 patch("agy_telegram.ui.views.load_agy_settings", return_value={"model": "Gemini 4 Hydrogen (Medium)"}):
                c_text, _ = router._build_config_picker(-100, 1, "model")
                self.assertIn("gemini-4-hydrogen", c_text)
                self.assertIn("gemini-4-hydrogen", build_model_text(store.get(-100, 1)))

            # 2. /last 长历史走分页且带导出按钮
            long_ans = "\n".join(f"第{i}行 " + ("x" * 100) for i in range(60))
            with patch("agy_telegram.bot.get_recent_qa", return_value=[("问一个很长的问题", long_ans)]):
                router.handle_update(
                    {
                        "callback_query": {
                            "id": "cb_hist",
                            "data": "hist:1",
                            "from": {"id": 1001},
                            "message": {"message_id": 88, "chat": {"id": -100}, "message_thread_id": 1},
                        }
                    },
                    client=client,
                    spawn_worker=lambda fn: fn(),
                )
            sent_kb = client.send_message.call_args.kwargs["reply_markup"]
            cbs = [b["callback_data"] for row in sent_kb["inline_keyboard"] for b in row]
            self.assertTrue(any(c.startswith("pg:export:") for c in cbs))
            self.assertTrue(any(c.startswith("pg:") and c.endswith(":1") for c in cbs))

            # 3. 命令提示（set_my_commands）与 help_text 包含 /cancel 等关键命令
            main_src = (ROOT / "src" / "agy_telegram" / "main.py").read_text(encoding="utf-8")
            registered = set(re.findall(r'\{"command":\s*"([a-z0-9_]+)"', main_src))
            self.assertIn("cancel", registered)
            self.assertIn("cid", registered)
            self.assertIn("skills", registered)
            self.assertIn("compact", registered)
            ht = help_text(False)
            for cmd_name in registered:
                self.assertIn(f"/{cmd_name}", ht)

            # 4. /cid 与 menu:cid 返回完整会话 ID 与读取说明
            r_cid = router.handle_update(
                {"message": {"text": "/cid", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIn("conv-1", r_cid.text)
            self.assertIn("transcript.jsonl", r_cid.text)
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb_cid",
                        "data": "menu:cid",
                        "from": {"id": 1001},
                        "message": {"message_id": 89, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
            )
            self.assertIn("conv-1", client.edit_message_text.call_args.args[2])
            router.close()

    def test_robustness_atomic_acquire_sandbox_preserve_and_shutdown(self) -> None:
        import threading
        from agy_telegram.acp_client import AcpManager, AcpTopicRunner
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig
        from agy_telegram.permissions import _PendingPermission

        with tempfile.TemporaryDirectory() as tmp:
            # 1. 损坏的 state.json 应备份而非静默丢弃
            state_path = Path(tmp) / "state.json"
            state_path.write_text("{broken json", encoding="utf-8")
            store = TopicStore(state_path)
            self.assertEqual(len(list(Path(tmp).glob("state.corrupt.*"))), 1)

            cfg = BotConfig(bot_token="123:ABC", project_roots=(tmp,), allow_user_ids=(1001,), state_file=state_path)
            proj = Path(tmp) / "demo"
            proj.mkdir()
            store.bind(-100, 1, TopicBinding("p1", "demo", str(proj), "conv-1", "测试", sandbox=True))

            # 2. AcpManager 在 runner.is_busy=True 时不得因为 sandbox 差异误杀进程
            acp_mgr = AcpManager()
            r_busy = acp_mgr.get_runner("-100:1", str(proj), "p1", sandbox=True)
            r_busy._busy = True
            self.assertIs(acp_mgr.get_runner("-100:1", str(proj), "p1", sandbox=False), r_busy)
            r_busy._busy = False
            acp_mgr.close_all()

            # 3. 原子占用锁：第一条刚进入 worker（还未调用 run_prompt），第二条立刻到达也应走排队而非 BUSY
            entered = threading.Event()
            release = threading.Event()

            class FakeAcpMgr:
                def __init__(self) -> None:
                    self.runner = Mock()
                    self.runner.is_busy = False

                    def slow_prompt(*args, **kwargs):
                        entered.set()
                        release.wait(timeout=3.0)
                        return ("完成1", "conv-1", "end_turn")

                    self.runner.run_prompt.side_effect = slow_prompt

                def get_runner(self, *args, **kwargs):
                    return self.runner

                def reset_topic(self, *args, **kwargs):
                    pass

                def cancel_topic(self, *args, **kwargs):
                    return False

            router = BotRouter(cfg, store, acp_manager=FakeAcpMgr(), db_path=Path(tmp) / "missing.db")
            client = Mock()
            client.send_one.return_value = {"message_id": 100}

            t1 = threading.Thread(
                target=lambda: router.handle_update(
                    {"message": {"text": "第一条", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                    client=client,
                    spawn_worker=lambda fn: threading.Thread(target=fn, daemon=True).start(),
                )
            )
            t1.start()
            self.assertTrue(entered.wait(timeout=2.0))
            # 此时 runner.is_busy 为 False，但 _active_topics 已原子占用，第二条应弹出排队提示
            r2 = router.handle_update(
                {"message": {"text": "第二条", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIsNotNone(r2)
            self.assertIn("当前任务正在执行中", r2.text)
            release.set()
            t1.join(timeout=2.0)
            router.wait_workers(timeout=2.0)

            # 4. router.close() 应清空队列并唤醒阻塞的权限请求
            pending = _PendingPermission("-100:1", -100, 1, "conv-1", [])
            with router._perm_lock:
                router._pending_perms["tok1"] = pending
            router._queued_prompts["-100:1"] = [{"topic_key": "-100:1"}]
            router.close()
            self.assertTrue(pending.event.is_set())
            self.assertEqual(pending.selected_outcome, {"outcome": {"outcome": "cancelled"}})
            self.assertEqual(router._queued_prompts, {})

    def test_send_project_file_and_security_boundaries(self) -> None:
        import os
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig
        from agy_telegram.ui.keyboards import build_menu_keyboard

        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "secret.txt"
            outside.write_text("top-secret", encoding="utf-8")
            proj = Path(tmp) / "proj"
            (proj / "logs").mkdir(parents=True)
            f1 = proj / "logs" / "app.log"
            f1.write_text("hello log", encoding="utf-8")
            f2 = proj / "logs" / "err.log"
            f2.write_text("err log", encoding="utf-8")
            empty_f = proj / "empty.txt"
            empty_f.write_text("", encoding="utf-8")
            link_f = proj / "escape.txt"
            os.symlink(outside, link_f)

            cfg = BotConfig(bot_token="123:ABC", project_roots=(tmp,), allow_user_ids=(1001,), state_file=Path(tmp) / "state.json")
            store = TopicStore(Path(tmp) / "state.json")
            store.bind(-100, 1, TopicBinding("p1", "proj", str(proj), "conv-1", "测试"))
            router = BotRouter(cfg, store, db_path=Path(tmp) / "missing.db")
            client = Mock()

            # 1. 精确路径直接发送
            r_ok = router.handle_update(
                {"message": {"text": "/send logs/app.log", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIsNone(r_ok)
            client.send_document.assert_called_once()
            self.assertEqual(client.send_document.call_args.args[1], "app.log")
            self.assertEqual(client.send_document.call_args.args[2], b"hello log")

            # 2. ../ 越权与软链接逃逸均被拒绝
            for bad_cmd in ("/send ../secret.txt", "/send escape.txt"):
                r_bad = router.handle_update(
                    {"message": {"text": bad_cmd, "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                    client=client,
                )
                self.assertIsNotNone(r_bad)
                self.assertIn("仅允许下载当前绑定项目目录内的文件", r_bad.text)

            # 3. 空文件提示
            r_empty = router.handle_update(
                {"message": {"text": "/send empty.txt", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIn("空", r_empty.text)

            # 4. 模糊匹配多文件 -> 内联按钮 -> 点击 sf:<tok> 发送
            client.send_document.reset_mock()
            r_multi = router.handle_update(
                {"message": {"text": "/send *.log", "chat": {"id": -100}, "from": {"id": 1001}, "message_thread_id": 1}},
                client=client,
            )
            self.assertIsNotNone(r_multi)
            sf_cbs = [
                b["callback_data"]
                for row in r_multi.reply_markup["inline_keyboard"]
                for b in row
                if b["callback_data"].startswith("sf:")
            ]
            self.assertEqual(len(sf_cbs), 2)
            router.handle_update(
                {
                    "callback_query": {
                        "id": "cb_sf",
                        "data": sf_cbs[0],
                        "from": {"id": 1001},
                        "message": {"message_id": 91, "chat": {"id": -100}, "message_thread_id": 1},
                    }
                },
                client=client,
            )
            client.send_document.assert_called_once()

            # 5. 主菜单按钮一致性
            menu_cbs = [b["callback_data"] for row in build_menu_keyboard(False)["inline_keyboard"] for b in row]
            self.assertIn("menu:send", menu_cbs)
            router.close()


if __name__ == "__main__":
    unittest.main()
