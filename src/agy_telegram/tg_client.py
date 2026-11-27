"""基于 httpx 的轻量 Telegram Bot API 客户端（支持流式编辑、滚动分包、HTML 渲染与回调）。"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .formatter import TG_SAFE_LIMIT, markdown_to_tg_html, split_markdown_chunks, truncate_utf16, utf16_len
from .logger import get_logger

logger = get_logger(__name__)


def sanitize_tg_error(text: str) -> str:
    """隐藏 Telegram 请求路径中的 Bot Token。"""
    return re.sub(r"/bot[^/\s?]+", "/bot***", text)


class TelegramClient:
    def __init__(
        self,
        bot_token: str,
        poll_timeout: int = 30,
        on_sent: Callable[[int, int, int | float, int | None], None] | None = None,
    ) -> None:
        self.base_url = f"https://api.telegram.org/bot{bot_token}"
        self.file_base_url = f"https://api.telegram.org/file/bot{bot_token}"
        self.poll_timeout = poll_timeout
        self.on_sent = on_sent
        self._client = self._new_api_client()
        self._poll_client = self._new_poll_client()
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._closing = False

    def _new_api_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=httpx.Timeout(12.0, connect=8.0),
            limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=15.0),
        )

    def _new_poll_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=httpx.Timeout(self.poll_timeout + 5.0, connect=8.0),
            limits=httpx.Limits(max_keepalive_connections=1, keepalive_expiry=10.0),
        )

    def interrupt_poll(self) -> None:
        """立即关闭长轮询连接以打断阻塞中的 getUpdates（不影响常规发送客户端）。"""
        self._closing = True
        try:
            self._poll_client.close()
        except Exception:
            pass

    def close(self) -> None:
        self._closing = True
        with self._lock:
            self._client.close()
        try:
            self._poll_client.close()
        except Exception:
            pass

    def _call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        use_poll_client: bool = False,
    ) -> Any:
        try:
            for attempt in range(2):
                if use_poll_client and self._closing:
                    return []
                lock = self._poll_lock if use_poll_client else self._lock
                try:
                    with lock:
                        if self._closing:
                            if use_poll_client:
                                return []
                            raise RuntimeError("Telegram client is closing")
                        client = self._poll_client if use_poll_client else self._client
                        resp = client.post(f"{self.base_url}/{method}", json=payload or {})
                except (httpx.TransportError, RuntimeError) as exc:
                    if self._closing:
                        if use_poll_client:
                            return []
                        raise
                    with lock:
                        if self._closing:
                            if use_poll_client:
                                return []
                            raise
                        current = self._poll_client if use_poll_client else self._client
                        if current is not client:
                            continue
                        try:
                            client.close()
                        except Exception:
                            pass
                        if use_poll_client:
                            self._poll_client = self._new_poll_client()
                        else:
                            self._client = self._new_api_client()
                    if use_poll_client and isinstance(exc, httpx.ReadTimeout):
                        return []
                    if attempt == 0:
                        continue
                    raise
                if resp.status_code == 429 and attempt == 0:
                    try:
                        retry_after = float(resp.json().get("parameters", {}).get("retry_after", 1.5))
                    except Exception:
                        retry_after = 1.5
                    remaining = max(0.0, min(retry_after, 30.0))
                    while remaining > 0 and not self._closing:
                        delay = min(remaining, 0.25)
                        time.sleep(delay)
                        remaining -= delay
                    if self._closing:
                        if use_poll_client:
                            return []
                        raise RuntimeError("Telegram client is closing")
                    continue
                if resp.status_code == 400 and method == "editMessageText":
                    try:
                        desc = str(resp.json().get("description") or "")
                        if "message is not modified" in desc.lower():
                            return None
                    except Exception:
                        pass
                if resp.status_code in (400, 403) and method == "deleteMessage":
                    try:
                        desc = str(resp.json().get("description") or "").lower()
                        permanent_markers = (
                            "message to delete not found",
                            "message can't be deleted",
                            "message_delete_forbidden",
                            "not enough rights",
                            "chat not found",
                        )
                        if any(m in desc for m in permanent_markers):
                            if "not enough rights" in desc or "forbidden" in desc:
                                logger.warning("Telegram 拒绝删除消息（可能缺少管理员删帖权限）: %s", sanitize_tg_error(desc))
                            return False
                    except Exception:
                        pass
                resp.raise_for_status()
                data = resp.json()
                if not data.get("ok"):
                    raise RuntimeError(sanitize_tg_error(f"Telegram API error on {method}: {data}"))
                return data.get("result")
            return None
        except httpx.HTTPError as exc:
            exc.args = (sanitize_tg_error(str(exc)),)
            raise exc from None

    def _send_or_edit_with_fallback(
        self,
        method: str,
        base_payload: dict[str, Any],
        raw_text: str,
        use_html: bool = True,
    ) -> Any:
        if use_html:
            html_text = markdown_to_tg_html(raw_text)
            if utf16_len(html_text) <= 4096:
                payload = dict(base_payload, text=html_text, parse_mode="HTML")
                try:
                    res = self._call(method, payload)
                    logger.info("%s HTML 发送成功 (raw=%d, html_utf16=%d)", method, len(raw_text), utf16_len(html_text))
                    return res
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 400:
                        raise
                    try:
                        desc = exc.response.json().get("description")
                    except Exception:
                        desc = str(exc)
                    logger.warning("HTML 渲染被 Telegram 拒绝，已回退纯文本 (%s): %s", method, sanitize_tg_error(str(desc)))
            else:
                logger.warning("HTML 渲染超长 (%d > 4096 UTF-16)，已回退纯文本 (%s)", utf16_len(html_text), method)
        return self._call(method, dict(base_payload, text=truncate_utf16(raw_text, 4096)))

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        commands = [dict(item) for item in commands]
        if not any(item.get("command") == "diff" for item in commands):
            commands.append({"command": "diff", "description": "查看 Git 变更摘要"})
        res = self._call("setMyCommands", {"commands": commands})
        return bool(res)

    def _upload_multipart(
        self,
        endpoint: str,
        field_name: str,
        filename: str,
        content_bytes: bytes,
        chat_id: int,
        caption: str = "",
        message_thread_id: int | None = None,
    ) -> dict[str, Any]:
        """共用的 multipart 文件/图片上传辅助方法。"""
        try:
            payload: dict[str, Any] = {"chat_id": chat_id}
            if caption:
                payload["caption"] = truncate_utf16(caption, 1024)
            if message_thread_id is not None:
                payload["message_thread_id"] = message_thread_id
            for attempt in range(2):
                try:
                    with self._lock:
                        if self._closing:
                            raise RuntimeError("Telegram client is closing")
                        client = self._client
                        resp = client.post(
                            f"{self.base_url}/{endpoint}",
                            data=payload,
                            files={field_name: (filename, content_bytes)},
                        )
                except httpx.TransportError:
                    with self._lock:
                        if self._closing:
                            raise
                        if self._client is client:
                            client.close()
                            self._client = self._new_api_client()
                    if attempt == 0:
                        continue
                    raise
                if resp.status_code == 429 and attempt == 0:
                    try:
                        delay = float(resp.json().get("parameters", {}).get("retry_after", 1.5))
                    except (ValueError, TypeError):
                        delay = 1.5
                    remaining = max(0.0, min(delay, 30.0))
                    while remaining > 0 and not self._closing:
                        delay = min(remaining, 0.25)
                        time.sleep(delay)
                        remaining -= delay
                    continue
                resp.raise_for_status()
                data = resp.json()
                if not data.get("ok"):
                    raise RuntimeError(sanitize_tg_error(f"Telegram API error on {endpoint}: {data}"))
                result = data.get("result") or {}
                mid, msg_date = result.get("message_id"), result.get("date")
                if self.on_sent is not None and isinstance(mid, int) and isinstance(msg_date, (int, float)):
                    self.on_sent(chat_id, mid, msg_date, message_thread_id)
                return result
            raise RuntimeError(f"Telegram {endpoint} upload failed")
        except httpx.HTTPError as exc:
            exc.args = (sanitize_tg_error(str(exc)),)
            raise exc from None

    def send_photo(
        self,
        chat_id: int,
        photo_path: str | Path,
        caption: str = "",
        message_thread_id: int | None = None,
    ) -> dict[str, Any]:
        """发送图片消息。"""
        path = Path(photo_path)
        return self._upload_multipart(
            "sendPhoto",
            "photo",
            path.name,
            path.read_bytes(),
            chat_id,
            caption=caption,
            message_thread_id=message_thread_id,
        )

    def send_document(
        self,
        chat_id: int,
        filename: str,
        content_bytes: bytes,
        caption: str = "",
        message_thread_id: int | None = None,
    ) -> dict[str, Any]:
        """发送文件消息（用于导出长文本/代码为 .md 等文档）。"""
        return self._upload_multipart(
            "sendDocument",
            "document",
            filename,
            content_bytes,
            chat_id,
            caption=caption,
            message_thread_id=message_thread_id,
        )

    def get_file(self, file_id: str) -> dict[str, Any]:
        return self._call("getFile", {"file_id": file_id}) or {}

    def download_file(self, file_path: str, dest: Path) -> Path:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            url = f"{self.file_base_url}/{file_path.lstrip('/')}"
            with self._lock:
                resp = self._client.get(url)
            resp.raise_for_status()
            dest.write_bytes(resp.content)
            return dest
        except httpx.HTTPError as exc:
            exc.args = (sanitize_tg_error(str(exc)),)
            raise exc from None

    def get_updates(self, offset: int | None = None, timeout: int | None = None) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": self.poll_timeout if timeout is None else timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload, use_poll_client=True) or []

    def send_one(
        self,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
        use_html: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        res = self._send_or_edit_with_fallback("sendMessage", payload, text, use_html=use_html)
        if isinstance(res, dict) and self.on_sent is not None:
            mid = res.get("message_id")
            msg_date = res.get("date")
            if isinstance(mid, int) and isinstance(msg_date, (int, float)):
                self.on_sent(chat_id, mid, msg_date, message_thread_id)
        return res

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        use_html: bool = True,
    ) -> Any:
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._send_or_edit_with_fallback("editMessageText", payload, text, use_html=use_html)

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> Any:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        return self._call("answerCallbackQuery", payload)

    def delete_message(self, chat_id: int, message_id: int) -> bool:
        res = self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        return bool(res)

    def send_message(
        self,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
        use_html: bool = True,
    ) -> list[dict[str, Any]]:
        chunks = split_markdown_chunks(text, limit=TG_SAFE_LIMIT)
        results: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            markup = reply_markup if idx == len(chunks) - 1 else None
            results.append(
                self.send_one(
                    chat_id,
                    chunk,
                    message_thread_id=message_thread_id,
                    reply_markup=markup,
                    use_html=use_html,
                )
            )
        return results


class StreamMessageWriter:
    """将流式输出以节流方式刷新到 Telegram，并在超长时自动滚动分包。"""

    def __init__(
        self,
        client: TelegramClient,
        chat_id: int,
        thread_id: int | None,
        throttle_seconds: float = 1.2,
    ) -> None:
        self.client = client
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.throttle_seconds = throttle_seconds
        self._lock = threading.Lock()
        self._msg_ids: list[int] = []
        self._last_chunks: list[str] = []
        self._last_modes: list[tuple[bool, dict[str, Any] | None]] = []
        self._last_flush = 0.0

    def update(
        self,
        full_text: str,
        final: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        if not full_text.strip():
            return
        with self._lock:
            now = time.monotonic()
            if not final and self._msg_ids and (now - self._last_flush) < self.throttle_seconds:
                return

            chunks = split_markdown_chunks(full_text, limit=TG_SAFE_LIMIT)
            for idx, chunk in enumerate(chunks):
                markup = reply_markup if (final and idx == len(chunks) - 1) else None
                mode = (True, markup)
                if idx < len(self._msg_ids):
                    if (idx < len(self._last_chunks) and self._last_chunks[idx] == chunk
                            and idx < len(self._last_modes) and self._last_modes[idx] == mode):
                        continue
                    try:
                        self.client.edit_message_text(
                            self.chat_id,
                            self._msg_ids[idx],
                            chunk,
                            reply_markup=markup,
                            use_html=True,
                        )
                    except httpx.HTTPStatusError as exc:
                        desc = ""
                        try:
                            desc = str(exc.response.json().get("description") or "").lower()
                        except Exception:
                            desc = str(exc).lower()
                        if exc.response.status_code == 400 and "message to edit not found" in desc:
                            logger.warning("待编辑消息 (%s) 已被删除，自动重发新消息续写", self._msg_ids[idx])
                            sent = self.client.send_one(
                                self.chat_id,
                                chunk,
                                message_thread_id=self.thread_id,
                                reply_markup=markup,
                                use_html=True,
                            )
                            mid = sent.get("message_id") if isinstance(sent, dict) else None
                            if isinstance(mid, int):
                                self._msg_ids[idx] = mid
                            else:
                                raise RuntimeError("Telegram send_one 未返回 message_id")
                        elif not final:
                            logger.warning("流式中间帧编辑失败（已忽略等待下帧）: %s", exc)
                            continue
                        else:
                            raise
                    except Exception as exc:
                        if not final:
                            logger.warning("流式中间帧编辑异常（已忽略等待下帧）: %s", exc)
                            continue
                        else:
                            raise
                else:
                    sent = self.client.send_one(
                        self.chat_id,
                        chunk,
                        message_thread_id=self.thread_id,
                        reply_markup=markup,
                        use_html=True,
                    )
                    mid = sent.get("message_id") if isinstance(sent, dict) else None
                    if isinstance(mid, int):
                        self._msg_ids.append(mid)
                    else:
                        raise RuntimeError("Telegram send_one 未返回 message_id")
                # 每个分包成功后才提交缓存，保留失败位置供下一帧重试。
                if idx < len(self._last_chunks):
                    self._last_chunks[idx] = chunk
                    self._last_modes[idx] = (True, dict(markup) if markup is not None else None)
                else:
                    self._last_chunks.append(chunk)
                    self._last_modes.append((True, dict(markup) if markup is not None else None))
            while len(self._msg_ids) > len(chunks):
                self.client.delete_message(self.chat_id, self._msg_ids[-1])
                self._msg_ids.pop()
                self._last_chunks.pop()
                self._last_modes.pop()
            self._last_flush = now

    def finalize_paged(
        self,
        first_page_text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """将已输出的流式消息收敛为单条带翻页按钮的首页消息。"""
        with self._lock:
            if not self._msg_ids:
                sent = self.client.send_one(
                    self.chat_id,
                    first_page_text,
                    message_thread_id=self.thread_id,
                    reply_markup=reply_markup,
                    use_html=True,
                )
                mid = sent.get("message_id") if isinstance(sent, dict) else None
                if isinstance(mid, int):
                    self._msg_ids.append(mid)
                    self._last_chunks.append(first_page_text)
                    self._last_modes.append((True, dict(reply_markup) if reply_markup is not None else None))
                else:
                    raise RuntimeError("Telegram send_one 未返回 message_id")
                return

            first_mid = self._msg_ids[0]
            try:
                self.client.edit_message_text(
                    self.chat_id,
                    first_mid,
                    first_page_text,
                    reply_markup=reply_markup,
                    use_html=True,
                )
            except httpx.HTTPStatusError as exc:
                desc = ""
                try:
                    desc = str(exc.response.json().get("description") or "").lower()
                except Exception:
                    desc = str(exc).lower()
                if exc.response.status_code == 400 and "message to edit not found" in desc:
                    sent = self.client.send_one(
                        self.chat_id,
                        first_page_text,
                        message_thread_id=self.thread_id,
                        reply_markup=reply_markup,
                        use_html=True,
                    )
                    mid = sent.get("message_id") if isinstance(sent, dict) else None
                    if isinstance(mid, int):
                        self._msg_ids[0] = mid
                    else:
                        raise RuntimeError("Telegram send_one 未返回 message_id")
                else:
                    raise
            while len(self._msg_ids) > 1:
                self.client.delete_message(self.chat_id, self._msg_ids[-1])
                self._msg_ids.pop()
                if len(self._last_chunks) > 1:
                    self._last_chunks.pop()
                if len(self._last_modes) > 1:
                    self._last_modes.pop()
            self._last_chunks[0] = first_page_text
            self._last_modes[0] = (True, dict(reply_markup) if reply_markup is not None else None)
            self._last_flush = time.monotonic()
