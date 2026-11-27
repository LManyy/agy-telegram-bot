"""agy-telegram-bot 守护进程启动入口。"""

from __future__ import annotations

import argparse
import fcntl
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import agy_ro
from .acp_client import AcpManager
from .agy_runner import RunnerManager
from .auto_delete import AutoDeleteManager, TopicMessageTracker
from .bot import BotRouter, is_command_message
from .config import load_config
from .logger import get_logger, setup_logging
from .tg_client import TelegramClient
from .topic_store import TopicStore

logger = get_logger(__name__)


def _is_service_message(msg: dict) -> bool:
    """识别不应自动删除的群组服务事件（如新建/编辑 Topic 系统提示）。"""
    service_keys = (
        "forum_topic_created",
        "forum_topic_edited",
        "forum_topic_closed",
        "forum_topic_reopened",
        "general_forum_topic_hidden",
        "general_forum_topic_unhidden",
        "group_chat_created",
        "supergroup_chat_created",
        "pinned_message",
    )
    return any(k in msg for k in service_keys)


def _reconcile_and_notify(
    store: TopicStore,
    client: TelegramClient | None = None,
    router: BotRouter | None = None,
) -> None:
    db_path = router.db_path if router is not None else agy_ro.DB_PATH
    projects = agy_ro.load_projects()
    convs_by_pid, db_err = agy_ro.load_conversations(db_path=db_path)
    valid_pids = set(projects.keys()) if (projects or agy_ro.PROJECTS_DIR.is_dir()) else None
    valid_cids: set[str] | None = None
    valid_cids_by_pid: dict[str, set[str]] | None = None
    if db_err is None:
        valid_cids = set()
        valid_cids_by_pid = {}
        for pid, items in convs_by_pid.items():
            for c in items:
                cid = str(c.get("id") or "")
                if not cid:
                    continue
                if agy_ro.conversation_db_exists(cid, db_path=db_path) is False:
                    continue
                valid_cids.add(cid)
                if pid:
                    valid_cids_by_pid.setdefault(pid, set()).add(cid)

    notices = store.reconcile_with_notices(
        valid_pids,
        valid_cids,
        valid_conversations_by_project=valid_cids_by_pid,
    )
    for notice in notices:
        logger.info("状态校验变更: %s", notice.summary)
        if router is not None and router.acp_manager is not None:
            router.acp_manager.reset_topic(notice.topic_key)
        if client is not None and notice.chat_id:
            try:
                markup = router.build_menu_entry_keyboard() if router is not None else None
                client.send_message(
                    notice.chat_id,
                    notice.user_message,
                    message_thread_id=notice.thread_id,
                    reply_markup=markup,
                )
            except Exception as exc:
                logger.warning("发送会话失效提醒失败 (%s): %s", notice.topic_key, exc)


class InstanceLock:
    """基于 fcntl.flock 的单实例进程防重锁（支持读取占锁 PID 与平滑替换）。"""

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = lock_file
        self._fp: object | None = None

    def acquire(self) -> tuple[bool, int | None]:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_file, "a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fp.seek(0)
            raw_pid = fp.read().strip()
            fp.close()
            try:
                return False, int(raw_pid) if raw_pid else None
            except ValueError:
                return False, None

        fp.seek(0)
        fp.truncate()
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        self._fp = fp
        return True, None

    def release(self) -> None:
        if self._fp is None:
            return
        fp = self._fp
        self._fp = None
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            fp.close()  # type: ignore[attr-defined]
        except Exception:
            pass


def _terminate_pid(pid: int, timeout: float = 5.0) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="agy-telegram-bot 守护进程")
    parser.add_argument("--replace", action="store_true", help="若已有实例运行，先优雅中止旧实例再接管启动")
    args = parser.parse_args(argv)

    try:
        config = load_config()
    except Exception as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    setup_logging(config.state_file.parent / "bot.log")

    lock = InstanceLock(config.state_file.parent / "bot.lock")
    ok, existing_pid = lock.acquire()
    if not ok and args.replace and existing_pid and existing_pid != os.getpid():
        logger.info("检测到已有实例 (PID=%s)，正在执行平滑替换...", existing_pid)
        _terminate_pid(existing_pid, timeout=6.0)
        for _ in range(20):
            ok, existing_pid = lock.acquire()
            if ok:
                break
            time.sleep(0.1)

    if not ok:
        msg = f"已有 agy-telegram-bot 实例正在运行 (PID={existing_pid or '未知'})，已阻止重复启动。"
        logger.error(msg)
        return 1

    store = TopicStore(config.state_file)
    runner_manager = RunnerManager()
    acp_manager = AcpManager()
    auto_delete = AutoDeleteManager(config.auto_delete_file, config.auto_delete_chats)
    topic_tracker = TopicMessageTracker(config.state_file.parent / "topic_messages.json")

    def _track_command_msg(cid: int, mid: int, mdate: int | float) -> None:
        if config.command_auto_delete_seconds > 0:
            auto_delete.track_with_ttl(cid, mid, mdate, config.command_auto_delete_seconds)

    def _on_bot_sent(cid: int, mid: int, mdate: int | float, tid: int | None) -> None:
        topic_tracker.record(cid, tid, mid)
        auto_delete.track(cid, mid, mdate, thread_id=tid)

    router = BotRouter(
        config,
        store,
        runner_manager=runner_manager,
        on_command_sent=_track_command_msg,
        acp_manager=acp_manager,
        topic_tracker=topic_tracker,
        auto_delete=auto_delete,
    )
    client = TelegramClient(
        config.bot_token,
        poll_timeout=config.poll_timeout_seconds,
        on_sent=_on_bot_sent,
    )

    running = True
    stop_reconcile = threading.Event()

    def _stop(_signum: int, _frame: object) -> None:
        nonlocal running
        running = False
        stop_reconcile.set()
        client.interrupt_poll()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    reconcile_thread: threading.Thread | None = None
    try:
        me = client.get_me()
        username = me.get("username") or me.get("first_name") or "unknown"
        logger.info("agy-telegram-bot 已启动: @%s (白名单用户: %s)", username, sorted(config.allow_user_ids))
        try:
            client.set_my_commands(
                [
                    {"command": "menu", "description": "打开控制面板"},
                    {"command": "proj", "description": "查看本地项目与会话列表"},
                    {"command": "bind", "description": "绑定当前 Topic 至指定项目"},
                    {"command": "resume", "description": "选择并恢复历史会话"},
                    {"command": "new", "description": "创建新会话（/new 会话名称）"},
                    {"command": "cancel", "description": "取消新建会话输入状态"},
                    {"command": "btw", "description": "并发旁路提问（/btw 问题内容）"},
                    {"command": "last", "description": "查看最近 1～5 条会话历史"},
                    {"command": "history", "description": "同 /last，查看最近会话历史"},
                    {"command": "diff", "description": "查看当前项目 Git 变更摘要"},
                    {"command": "send", "description": "下载当前项目内文件 (/send 路径或文件名)"},
                    {"command": "skills", "description": "查看可用 Skills"},
                    {"command": "mcp", "description": "查看已配置 MCP 服务"},
                    {"command": "agents", "description": "查看可用 Agents"},
                    {"command": "title", "description": "修改当前会话标题（/title 新标题）"},
                    {"command": "cid", "description": "获取当前会话 ID 与跨 Topic 读取说明"},
                    {"command": "compact", "description": "压缩当前会话上下文"},
                    {"command": "rewind", "description": "回退当前会话至上一轮"},
                    {"command": "status", "description": "查看当前绑定与会话状态"},
                    {"command": "model", "description": "调整模型、执行模式与沙箱设置"},
                    {"command": "usage", "description": "查询配额、Credits 与上下文用量"},
                    {"command": "stop", "description": "停止当前正在运行的任务"},
                    {"command": "unbind", "description": "解除当前 Topic 的项目绑定"},
                    {"command": "clear", "description": "清空当前 Topic 聊天记录（保留绑定）"},
                    {"command": "help", "description": "查看使用说明与命令列表"},
                    {"command": "whoami", "description": "查看 user_id / chat_id / topic_id"},
                ]
            )
        except Exception as exc:
            logger.warning("注册 Telegram 命令菜单失败: %s", exc)
        if config.command_only_targets:
            logger.info("仅命令交互范围: %s", sorted(config.command_only_targets))
        if config.auto_delete_chats:
            logger.info("已启用定时删除范围: %s", config.auto_delete_chats)

        auto_delete.start(client)
        _reconcile_and_notify(store, client, router)

        def _reconcile_loop() -> None:
            err_count = 0
            while not stop_reconcile.wait(30.0):
                try:
                    _reconcile_and_notify(store, client, router)
                    err_count = 0
                except Exception as exc:
                    err_count += 1
                    if err_count <= 3 or err_count % 10 == 0:
                        logger.warning("周期状态校验失败 (第 %d 次): %s", err_count, exc)

        reconcile_thread = threading.Thread(target=_reconcile_loop, daemon=True)
        reconcile_thread.start()

        offset: int | None = None
        while running:
            try:
                updates = client.get_updates(offset=offset)
                for upd in updates:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        offset = uid + 1

                    msg = upd.get("message")
                    if isinstance(msg, dict) and not _is_service_message(msg):
                        cid = (msg.get("chat") or {}).get("id")
                        mid = msg.get("message_id")
                        mdate = msg.get("date")
                        tid = msg.get("message_thread_id")
                        if (isinstance(cid, int) and isinstance(mid, int) and isinstance(mdate, (int, float))
                                and config.is_authorized((msg.get("from") or {}).get("id"), cid)):
                            topic_tracker.record(cid, tid, mid)
                            if not auto_delete.track(cid, mid, mdate, thread_id=tid) and is_command_message(msg):
                                _track_command_msg(cid, mid, mdate)
                            if auto_delete.is_expired_message(cid, mdate, thread_id=tid):
                                auto_delete.flush_due(client)
                                continue

                    res = router.handle_update(upd, client=client)
                    if res is not None:
                        sent_list = client.send_message(
                            res.chat_id,
                            res.text,
                            message_thread_id=res.thread_id,
                            reply_markup=res.reply_markup,
                        )
                        if res.track_command_delete:
                            for sent in sent_list:
                                if isinstance(sent, dict):
                                    smid = sent.get("message_id")
                                    smdate = sent.get("date")
                                    if isinstance(smid, int) and isinstance(smdate, (int, float)):
                                        _track_command_msg(res.chat_id, smid, smdate)
            except KeyboardInterrupt:
                break
            except Exception as exc:
                logger.warning("轮询异常: %s", exc)
                time.sleep(1)
    finally:
        stop_reconcile.set()
        if reconcile_thread is not None:
            reconcile_thread.join(timeout=1.0)
        auto_delete.stop()
        router.close()
        runner_manager.close_all()
        acp_manager.close_all()
        router.wait_workers(timeout=4.0)
        client.close()
        lock.release()
        logger.info("agy-telegram-bot 已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
