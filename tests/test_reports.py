from __future__ import annotations

import errno
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agy_telegram.reports import pty_runner  # noqa: E402
from agy_telegram.reports.quota_parser import (  # noqa: E402
    ContextMetrics, CreditsReport, QuotaLimit, QuotaReport, QuotaSection,
    clean_ansi, parse_context, parse_credits, parse_usage_quota,
    render_context_report, render_credits_report, render_usage_report,
)


class ReportParserTests(unittest.TestCase):
    def test_clean_ansi_preserves_text_tabs_and_newlines(self) -> None:
        raw = '\x1b]0;title\x07\x1b[31mHello\x1b[0m\r\n\t世界\x00\x08\x7f'
        self.assertEqual(clean_ansi(raw), 'Hello\n\t世界')

    def test_clean_ansi_osc_st_and_other_escapes(self) -> None:
        self.assertEqual(clean_ansi('\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\\x1b(B\x1bM'), 'link')
        self.assertEqual(clean_ansi(''), '')

    def test_usage_sections_and_last_panel(self) -> None:
        report = parse_usage_quota(
            'Models & Quota\nAccount: old@example.com\nWeekly: 1%\n'
            '\x1b[32mModels & Quota\x1b[0m\nAccount: new@example.com\n'
            'Gemini Models\nWeekly Limit Remaining: 80% Refreshes in 2 days 3 hours\n'
            '5-Hour Usage: 50% Refreshes in 2h 30m\n'
            'Claude & GPT Models\nWeekly: Disabled\n'
            'Gemini 4 Argon\nFive Hour: Quota available\n'
        )
        self.assertEqual(report.account, 'new@example.com')
        self.assertEqual(report.gemini, QuotaSection(QuotaLimit('80%', '2 days 3 hours'), QuotaLimit('50%', '2h 30m')))
        self.assertEqual(report.claude.weekly.value, 'Disabled')
        self.assertEqual(report.argon.five_hour.value, 'Quota available')
        self.assertEqual(report.general, QuotaSection())

    def test_usage_general_and_account_name(self) -> None:
        report = parse_usage_quota('Models & Quota\nUser: test_user\nWeekly: 12.5%\nFive-Hour: Disabled')
        self.assertEqual(report.account, 'test_user')
        self.assertEqual(report.general, QuotaSection(QuotaLimit('12.5%'), QuotaLimit('Disabled')))

    def test_usage_missing_limits(self) -> None:
        self.assertEqual(parse_usage_quota('Models & Quota'), QuotaReport())

    def test_invalid_reports_raise(self) -> None:
        for parser in (parse_usage_quota, parse_credits, parse_context):
            for raw in ('', 'unrelated output'):
                with self.subTest(parser=parser.__name__, raw=raw):
                    with self.assertRaises(ValueError):
                        parser(raw)

    def test_usage_pace_indicators(self) -> None:
        cases = [('50%', '2h 30m', '🟢 On track'),
                 ('45%', '2h 30m', '🟡 -5%'),
                 ('30%', '2h 30m', '🔴 -20%'),
                 ('60%', '2h 30m', '⭐ +10%'),
                 ('5%', '0m', '🔴 +5%')]
        for value, refresh, expected in cases:
            with self.subTest(value=value, refresh=refresh):
                result = render_usage_report(QuotaReport(general=QuotaSection(five_hour=QuotaLimit(value, refresh))))
                self.assertIn(' · Pace: ' + expected, result)

    def test_usage_weekly_pace_and_duration_units(self) -> None:
        for refresh in ('3 days 12 hours', '84 hrs', '5040 mins', '302400 secs'):
            with self.subTest(refresh=refresh):
                result = render_usage_report(QuotaReport(general=QuotaSection(weekly=QuotaLimit('50%', refresh))))
                self.assertIn('Pace: 🟢 On track', result)

    def test_usage_no_refresh_thresholds_and_bars(self) -> None:
        for value, indicator, bar in [('9%', '🔴', '█░░░░░░░░░'), ('10%', '🟡', '█░░░░░░░░░'), ('30%', '🟢', '███░░░░░░░'), ('105%', '🟢', '██████████')]:
            with self.subTest(value=value):
                result = render_usage_report(QuotaReport(general=QuotaSection(weekly=QuotaLimit(value))))
                self.assertIn(f'Weekly: {indicator} **{value}** `{bar}`', result)
                self.assertNotIn('Pace:', result)

    def test_usage_disabled_available_and_escaping(self) -> None:
        result = render_usage_report(QuotaReport(account='a_b', gemini=QuotaSection(QuotaLimit('Disabled', '1h'), QuotaLimit('Quota available')), claude=QuotaSection(QuotaLimit('20%')), argon=QuotaSection(QuotaLimit('40%'))))
        self.assertIn('Account: a\\_b', result)
        self.assertIn('• Weekly: ⚪ Disabled (in 1h)', result)
        self.assertIn('• 5-Hour: Quota available', result)
        for title in ('Gemini Models', 'Claude & GPT Models', 'Gemini 4 Argon'):
            self.assertIn(f'**{title}**', result)
        self.assertNotIn('Pace:', result)
        self.assertEqual(render_usage_report(QuotaReport()), '📊 **Models & Quota**')

    def test_credits_last_panel_balance_and_url(self) -> None:
        report = parse_credits('AGY Credits\nBalance: 1\nAGY Credits\nCredits Remaining: 123.45\nBuy: https://example.com/buy')
        self.assertEqual(report, CreditsReport('123.45', 'https://example.com/buy'))
        self.assertEqual(render_credits_report(report), '💳 **AGY Credits**\n• Credits Remaining: **123.45**\n• Purchase / Top-up: https://example.com/buy')

    def test_credits_alternative_formats(self) -> None:
        for raw, expected in [('Balance: $10', '$10'), ('Available credits: 42', '42'), ('You have 12.5 G1 credits', '12.5 G1 credits')]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_credits(raw).credits_remaining, expected)

    def test_credits_fallback_filters_prompt_and_escapes(self) -> None:
        report = parse_credits('AGY Credits\n/credits\n❯ ignored\n> ignored\nUnavailable *now*')
        self.assertEqual(report.fallback_lines, ('AGY Credits', 'Unavailable *now*'))
        self.assertEqual(render_credits_report(report), '💳 **AGY Credits**\nAGY Credits\nUnavailable \\*now\\*')
        self.assertEqual(render_credits_report(CreditsReport()), '💳 **AGY Credits**')

    def test_credits_url_only(self) -> None:
        report = parse_credits('Purchase credits: https://example.com/top_up')
        self.assertIsNone(report.credits_remaining)
        self.assertEqual(report.fallback_lines, ())
        self.assertIn('https://example.com/top\\_up', render_credits_report(report))

    def test_context_full_report(self) -> None:
        report = parse_context('Active Context\nmodel_a · 25k / 100k tokens (25%)\nEstimated usage: 25k\nUser messages: 2k\nAgent responses: 3k\nTool calls: 4k\nSystem prompt: 5k\nSystem tools: 6k\nSkills: 2k\nSubagents: 3k\nFree space: 75k\nCheckpoints: 1\n└ checkpoint 1: saved\n└ notes.md: 1k tokens\nRelated:\n└ ignored.txt: 2k tokens')
        self.assertEqual((report.model, report.used_tokens, report.limit_tokens, report.pct), ('model_a', 25000, 100000, 25))
        self.assertEqual(len(report.categories), 7)
        self.assertEqual(report.artifacts_count, 1)
        result = render_context_report(report)
        for expected in ('model\\_a', '25,000/100,000 tokens', '🟢 25% `███░░░░░░░`', 'Estimated usage: 25k', 'Free space: 75k', 'Checkpoints: 1', '└ checkpoint 1: saved', 'Artifacts: 1', *report.categories):
            self.assertIn(expected, result)
        self.assertNotIn('ignored', result)

    def test_context_token_formats_and_calculated_percentage(self) -> None:
        for pair in ('250,000 / 1,000,000', '250K / 1M', '0.25m / 1m'):
            with self.subTest(pair=pair):
                report = parse_context(f'Context Usage\nModel · {pair} tokens')
                self.assertEqual((report.used_tokens, report.limit_tokens, report.pct), (250000, 1000000, 25))

    def test_context_percentage_next_line_and_clamp(self) -> None:
        report = parse_context('Context Usage\nModel · 50 / 100 tokens\n│ (75.5%)')
        self.assertEqual(report.pct, 75.5)
        self.assertIn('🟡 75.5% `████████░░`', render_context_report(report))
        self.assertEqual(parse_context('Context Usage\nModel · 200 / 100 tokens').pct, 100)

    def test_context_empty_and_zero_limit(self) -> None:
        self.assertEqual(parse_context('Active Context'), ContextMetrics())
        self.assertEqual(render_context_report(ContextMetrics()), '🧠 **Active Context**')
        report = parse_context('Context Usage\nModel · 0 / 0 tokens')
        self.assertIsNone(report.pct)
        self.assertIn('0/0 tokens', render_context_report(report))

    def test_context_render_thresholds(self) -> None:
        for pct, indicator, bar in [(0, '🟢', '░░░░░░░░░░'), (70, '🟡', '███████░░░'), (90, '🔴', '█████████░'), (100, '🔴', '██████████')]:
            with self.subTest(pct=pct):
                self.assertIn(f'{indicator} {pct}% `{bar}`', render_context_report(ContextMetrics(pct=pct)))


    def test_usage_real_tui_wrapped_header_and_statusline_noise(self) -> None:
        raw = (
            "└ Models & Quota\n"
            "  Account: user@example.com\n"
            "  ↑/↓ Scroll · esc Close\n"
            "  /tmpGEMINI MODELS\n"
            "  Models within this group: Gemini 4 Neon, Gemini 4 Argon\n"
            "  Weekly Limit Remaining\n"
            "[████] 42.70%\n"
            "Refreshes in 6d 1h 58m\n"
            "  Five Hour Limit Remaining\n"
            "[████] 44.05%\n"
            "Refreshes in 2h 22m\n"
            "CLAUDE AND GPT MODELS\n"
            "  Models within this group: Claude Opus 5.5, Claude Sonnet 5.5\n"
            "  Weekly Limit Remaining\n"
            "[████] 100.00%\n"
            "Quota available\n"
            "  Five Hour Limit Remaining\n"
            "[████] 100.00%\n"
            "Quota available\n"
            "  │Within each group, models share a weekly limit\n"
            "  5h reset 2h22m · 7d reset 6d1h · 5h 44% left · weekly 43% left\n"
        )
        parsed = parse_usage_quota(raw)
        self.assertEqual(parsed.gemini.weekly.value, "42.70%")
        self.assertEqual(parsed.gemini.five_hour.value, "44.05%")
        self.assertEqual(parsed.claude.weekly.value, "100.00%")
        self.assertEqual(parsed.claude.five_hour.value, "100.00%")
        rendered = render_usage_report(parsed)
        self.assertIn("**Gemini Models**", rendered)
        self.assertNotIn("Gemini 4 Argon", rendered)
        self.assertIn("**Claude & GPT Models**", rendered)
        self.assertIn("42.70%", rendered)
        self.assertIn("44.05%", rendered)
        self.assertIn("100.00%", rendered)


class PtyRunnerTests(unittest.TestCase):
    def run_report(self, **kwargs):
        return pty_runner.run_agy_tui_report(agy_bin='/mock/agy', cwd='/mock/project', command='/usage', **kwargs)

    def test_invalid_timeouts_do_not_open_pty(self) -> None:
        with patch.object(pty_runner.pty, 'openpty') as openpty:
            for timeout in (0, -1, float('inf'), float('-inf'), float('nan')):
                with self.subTest(timeout=timeout):
                    with self.assertRaises(ValueError):
                        self.run_report(timeout_seconds=timeout)
            openpty.assert_not_called()

    def test_fork_failure_closes_both_descriptors(self) -> None:
        with patch.object(pty_runner.pty, 'openpty', return_value=(10, 11)), patch.object(pty_runner.os, 'fork', side_effect=OSError('fork failed')), patch.object(pty_runner.os, 'close') as close:
            with self.assertRaisesRegex(OSError, 'fork failed'):
                self.run_report()
            self.assertEqual([call.args for call in close.call_args_list], [(10,), (11,)])

    def test_child_environment_and_arguments(self) -> None:
        class ChildExit(BaseException):
            pass

        for conversation in (None, 'conversation-123'):
            with self.subTest(conversation=conversation), ExitStack() as stack:
                stack.enter_context(patch.dict(pty_runner.os.environ, {'TELEGRAM_BOT_TOKEN': 'secret', 'TELEGRAM_CHAT_ID': 'private', 'KEEP_ME': 'kept', 'HOME': ''}, clear=True))
                stack.enter_context(patch.object(pty_runner.pty, 'openpty', return_value=(10, 11)))
                stack.enter_context(patch.object(pty_runner.os, 'fork', return_value=0))
                for name in ('close', 'setsid', 'dup2', 'chdir', 'write'):
                    stack.enter_context(patch.object(pty_runner.os, name))
                stack.enter_context(patch.object(pty_runner.fcntl, 'ioctl'))
                stack.enter_context(patch.object(pty_runner.os.path, 'expanduser', return_value='/mock/home'))
                execvpe = stack.enter_context(patch.object(pty_runner.os, 'execvpe', side_effect=RuntimeError('mock exec stop')))
                stack.enter_context(patch.object(pty_runner.os, '_exit', side_effect=ChildExit))
                with self.assertRaises(ChildExit):
                    self.run_report(conversation_id=conversation)
                binary, argv, env = execvpe.call_args.args
                self.assertEqual(binary, '/mock/agy')
                expected = ['/mock/agy'] + (['--conversation', conversation, '--prompt-interactive', ''] if conversation else [])
                self.assertEqual(argv, expected)
                self.assertFalse(any(key.startswith('TELEGRAM_') for key in env))
                self.assertEqual(env['KEEP_ME'], 'kept')
                self.assertEqual((env['TERM'], env['NO_COLOR'], env['HOME']), ('xterm-256color', '0', '/mock/home'))
                self.assertEqual(pty_runner.os.environ['TELEGRAM_BOT_TOKEN'], 'secret')

    def parent_mocks(self, stack):
        stack.enter_context(patch.object(pty_runner.pty, 'openpty', return_value=(10, 11)))
        stack.enter_context(patch.object(pty_runner.os, 'fork', return_value=12345))
        mocks = {}
        for name in ('close', 'set_blocking', 'killpg', 'kill', 'waitpid', 'read'):
            mocks[name] = stack.enter_context(patch.object(pty_runner.os, name))
        stack.enter_context(patch.object(pty_runner.select, 'select', return_value=([10], [], [])))
        stack.enter_context(patch.object(pty_runner.time, 'monotonic', return_value=0))
        return mocks

    def test_parent_empty_eof_and_eio(self) -> None:
        for error in (False, True):
            with self.subTest(eio=error), ExitStack() as stack:
                mocks = self.parent_mocks(stack)
                mocks['read'].side_effect = OSError(errno.EIO, 'PTY closed') if error else None
                mocks['read'].return_value = b''
                self.assertEqual(self.run_report(), 'AGY returned no output.')
                mocks['killpg'].assert_called_once_with(12345, pty_runner.signal.SIGKILL)
                mocks['waitpid'].assert_called_once_with(12345, 0)
                self.assertEqual([c.args for c in mocks['close'].call_args_list], [(11,), (10,)])

    def test_parent_login_required(self) -> None:
        with ExitStack() as stack:
            mocks = self.parent_mocks(stack)
            mocks['read'].return_value = b'Select login method\nUse arrow keys'
            self.assertEqual(self.run_report(), 'Error: AGY CLI is not signed in. Please authenticate AGY on the server.')
            mocks['waitpid'].assert_called_once()

    def test_parent_cleans_output_and_handles_cleanup_races(self) -> None:
        with ExitStack() as stack:
            mocks = self.parent_mocks(stack)
            mocks['read'].side_effect = [b'\x1b[32mhello\x1b[0m\r\n', b'']
            mocks['killpg'].side_effect = ProcessLookupError
            mocks['kill'].side_effect = ProcessLookupError
            mocks['waitpid'].side_effect = [InterruptedError, ChildProcessError]
            self.assertEqual(self.run_report(), 'hello')
            mocks['kill'].assert_called_once_with(12345, pty_runner.signal.SIGKILL)
            self.assertEqual(mocks['waitpid'].call_count, 2)

    def test_parent_timeout_still_cleans_up(self) -> None:
        with ExitStack() as stack:
            mocks = self.parent_mocks(stack)
            stack.enter_context(patch.object(pty_runner.time, 'monotonic', side_effect=[0, 0, 26]))
            with self.assertRaisesRegex(TimeoutError, 'PTY /usage 超时'):
                self.run_report()
            mocks['killpg'].assert_called_once()
            mocks['waitpid'].assert_called_once()

    def test_parent_unexpected_read_error_propagates(self) -> None:
        with ExitStack() as stack:
            mocks = self.parent_mocks(stack)
            mocks['read'].side_effect = OSError(errno.EBADF, 'bad descriptor')
            with self.assertRaises(OSError) as caught:
                self.run_report()
            self.assertEqual(caught.exception.errno, errno.EBADF)
            mocks['waitpid'].assert_called_once()


class PersistentTuiSessionTests(unittest.TestCase):
    def test_persistent_session_reuses_process_and_recovers_on_error(self) -> None:
        session = pty_runner.PersistentTuiSession(agy_bin='/mock/agy', cwd='/tmp')
        with (
            patch.object(pty_runner, '_spawn_pty_process', side_effect=[(100, 10), (200, 20)]) as spawn_mock,
            patch.object(pty_runner, '_wait_until_prompt_ready', return_value=None),
            patch.object(pty_runner, '_drain_nonblocking'),
            patch.object(pty_runner, '_write_all'),
            patch.object(pty_runner, '_pause_until'),
            patch.object(pty_runner, '_kill_and_reap') as kill_mock,
            patch.object(pty_runner.os, 'waitpid', return_value=(0, 0)),
            patch.object(pty_runner.select, 'select', return_value=([10], [], [])),
            patch.object(pty_runner.os, 'read', return_value=b'? for shortcuts'),
            patch.object(
                pty_runner,
                '_send_command_and_collect',
                side_effect=['quota-1', RuntimeError('broken pipe'), 'quota-2'],
            ),
        ):
            self.assertEqual(session.query('/usage'), 'quota-1')
            # 第二次先遇到异常，自动 killpg 后重建进程 200 重试成功
            self.assertEqual(session.query('/usage'), 'quota-2')
            self.assertEqual(spawn_mock.call_count, 2)
            kill_mock.assert_called_with(100, 10)

            session.close()
            kill_mock.assert_called_with(200, 20)
            with self.assertRaisesRegex(RuntimeError, '常驻 TUI 已关闭'):
                session.query('/usage')

    def test_context_blocked_when_acp_busy(self) -> None:
        from unittest.mock import Mock
        from agy_telegram.bot import BotRouter
        from agy_telegram.config import BotConfig
        from agy_telegram.topic_store import TopicBinding

        cfg = Mock(spec=BotConfig)
        cfg.is_command_only_chat.return_value = False
        store = Mock()
        store.get.return_value = TopicBinding('p1', 'proj', '/tmp', 'conv-1', '会话')
        runner_mgr = Mock()
        runner_mgr.get_runner.return_value.is_busy = False
        acp_mgr = Mock()
        acp_mgr.get_runner.return_value.is_busy = True

        router = BotRouter(cfg, store, runner_manager=runner_mgr, acp_manager=acp_mgr)
        client = Mock()
        res = router._start_report(-100, 1, 'context', client, None, message_id=99)
        self.assertIsNone(res)
        client.edit_message_text.assert_called_once()
        self.assertIn('避免抢占冲突', client.edit_message_text.call_args.args[2])
        router.close()


if __name__ == '__main__':
    unittest.main()
