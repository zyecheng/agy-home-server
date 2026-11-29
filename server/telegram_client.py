# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Minimal stdlib Telegram Bot API client with >3500-char .md attachment support."""

from __future__ import annotations

import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime

from .formatting import markdown_to_telegram_html

log = logging.getLogger("agy-bridge.telegram")

_MIME_SAFE_RE = re.compile(r"[\r\n\x00-\x1f\"\\]+")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent urllib from blindly following HTTP 3xx redirects to arbitrary hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            "<redacted>", code, f"Unexpected HTTP {code} redirect blocked", headers, fp
        )


class FileTooLargeError(ValueError):
    """Raised when an incoming Telegram attachment exceeds the configured byte limit."""

BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "status", "description": "Host & conversation status"},
    {"command": "watches", "description": "List all proactive watch missions"},
    {"command": "newwatch", "description": "Create a new Mission Topic for a watch task"},
    {"command": "watch", "description": "Manage a mission (status|pause|resume|run|archive|delete)"},
    {"command": "mirror", "description": "Set SSH mirror mode (full | replies_only | muted)"},
    {"command": "compact", "description": "Compact current conversation context"},
    {"command": "reset", "description": "Archive thread and start a fresh conversation"},
    {"command": "id", "description": "Show chat, thread, and conversation IDs"},
    {"command": "help", "description": "List available commands"},
]


def build_topic_deep_link(chat_id: str | int, thread_id: int) -> str:
    """Build a 1-tap Telegram deep link to a Supergroup Forum Topic."""
    raw = str(chat_id).strip()
    internal = raw.removeprefix("-100") if raw.startswith("-100") else raw.lstrip("-")
    return f"https://t.me/c/{internal}/{int(thread_id)}"


def build_two_line_preview(text: str, *, max_caption_chars: int = 900) -> str:
    """Build a concise 2-line preview caption for attached .md replies."""
    non_empty = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("```")
    ]
    preview_lines = non_empty[:2]
    preview = "\n".join(preview_lines)
    if len(preview) > 280:
        preview = preview[:277].rstrip() + "..."
    footer = f"\n\n(Full reply attached as .md — {len(text):,} chars)"
    combined = (preview or "(Long reply)") + footer
    return combined[:max_caption_chars]


class TelegramClient:
    def __init__(
        self,
        token: str,
        *,
        max_inline_chars: int = 3500,
        api_base_url: str = "https://api.telegram.org",
    ) -> None:
        self.token = token
        self.max_inline_chars = max_inline_chars
        self.api_base_url = api_base_url.rstrip("/")
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _redact_token(self, text: str) -> str:
        if self.token and self.token in text:
            return text.replace(self.token, "<redacted>")
        return text

    @property
    def configured(self) -> bool:
        return bool(self.token and self.token != "replace-me")

    def _send_with_retry(
        self, req: urllib.request.Request, *, timeout: int = 40, retries: int = 2
    ) -> dict:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                if not isinstance(parsed, dict) or not parsed.get("ok", False):
                    raise RuntimeError(self._redact_token(f"Telegram API error: {parsed}"))
                return parsed
            except urllib.error.HTTPError as exc:
                # Scrub bot token URL from propagated HTTPError before re-raising
                exc.url = "<redacted>"
                exc.filename = "<redacted>"
                last_exc = exc
                if exc.code == 429 and attempt < retries:
                    retry_after = 3
                    try:
                        body = json.loads(exc.read().decode("utf-8", errors="replace"))
                        retry_after = int(
                            (body.get("parameters") or {}).get("retry_after") or 3
                        )
                    except Exception:
                        pass
                    time.sleep(min(max(1, retry_after), 30))
                    continue
                if exc.code >= 500 and attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            except http.client.HTTPException as exc:
                raise RuntimeError(
                    self._redact_token(f"Telegram HTTP client error: {exc}")
                ) from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if isinstance(exc, urllib.error.URLError):
                    raise urllib.error.URLError(self._redact_token(str(exc.reason))) from None
                raise
        assert last_exc is not None
        raise last_exc

    def _api_json(
        self, method: str, payload: dict | None = None, timeout: int = 40, retries: int = 2
    ) -> dict:
        url = f"{self.api_base_url}/bot{self.token}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return self._send_with_retry(req, timeout=timeout, retries=retries)

    def _api_multipart(
        self,
        method: str,
        fields: dict[str, str],
        file_field: str,
        filename: str,
        file_bytes: bytes,
        content_type: str = "text/markdown; charset=utf-8",
        timeout: int = 40,
    ) -> dict:
        boundary = f"----AgyBridge{uuid.uuid4().hex}"
        safe_file_field = _MIME_SAFE_RE.sub("", str(file_field or "document")) or "document"
        safe_filename = (
            _MIME_SAFE_RE.sub("_", str(filename or "file.bin").replace("/", "_")).strip("._")
            or "file.bin"
        )[:128]
        safe_ctype = _MIME_SAFE_RE.sub("", str(content_type or "application/octet-stream"))
        chunks: list[bytes] = []
        for k, v in fields.items():
            safe_k = _MIME_SAFE_RE.sub("", str(k))
            if not safe_k:
                continue
            chunks.append(f"--{boundary}\r\n".encode("utf-8"))
            chunks.append(
                f'Content-Disposition: form-data; name="{safe_k}"\r\n\r\n{v}\r\n'.encode("utf-8")
            )
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            (
                f'Content-Disposition: form-data; name="{safe_file_field}"; '
                f'filename="{safe_filename}"\r\n'
                f"Content-Type: {safe_ctype}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(file_bytes)
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)

        url = f"{self.api_base_url}/bot{self.token}/{method}"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        return self._send_with_retry(req, timeout=timeout, retries=2)

    def get_updates(self, offset: int, timeout: int = 30) -> list[dict]:
        res = self._api_json(
            "getUpdates",
            {
                "timeout": timeout,
                "offset": offset,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=timeout + 15,
            retries=0,
        )
        return list(res.get("result") or [])

    def send_typing(self, chat_id: str | int, thread_id: int = 0) -> None:
        if not self.configured:
            return
        payload: dict = {"chat_id": int(chat_id), "action": "typing"}
        if thread_id > 1:
            payload["message_thread_id"] = int(thread_id)
        try:
            self._api_json("sendChatAction", payload, timeout=10, retries=0)
        except Exception:
            pass

    def send_text_or_markdown_file(
        self,
        chat_id: str | int,
        text: str,
        *,
        thread_id: int = 0,
        disable_notification: bool = False,
        disable_web_page_preview: bool = False,
        prefix: str = "",
        filename_prefix: str = "alpha-reply",
    ) -> dict:
        """Send inline if <= max_inline_chars, else upload as .md with a 2-line preview."""
        full_text = f"{prefix}{text}" if prefix else text
        if len(full_text) <= self.max_inline_chars:
            return self.send_message(
                chat_id,
                full_text,
                thread_id=thread_id,
                disable_notification=disable_notification,
                disable_web_page_preview=disable_web_page_preview,
                markdown=True,
            )

        caption = build_two_line_preview(full_text)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"{filename_prefix}-{stamp}.md"
        return self.send_document(
            chat_id,
            filename=filename,
            content=full_text.encode("utf-8"),
            caption=caption,
            thread_id=thread_id,
            disable_notification=disable_notification,
        )

    def set_my_commands(self, commands: list[dict[str, str]] | None = None) -> dict:
        if not self.configured:
            return {"ok": True, "dry_run": True}
        return self._api_json(
            "setMyCommands",
            {"commands": commands if commands is not None else BOT_COMMANDS},
            timeout=15,
            retries=1,
        )

    def get_file(self, file_id: str) -> dict:
        if not self.configured:
            raise RuntimeError("Telegram client not configured for getFile")
        res = self._api_json("getFile", {"file_id": file_id}, timeout=20, retries=1)
        result = res.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("Invalid getFile response from Telegram API")
        return result

    def download_file(
        self,
        file_path: str,
        *,
        max_bytes: int = 15 * 1024 * 1024,
        timeout: int = 60,
    ) -> bytes:
        """Stream-download a Telegram file by file_path with strict size cap and path validation."""
        if not self.configured:
            raise RuntimeError("Telegram client not configured for file download")
        clean_path = (file_path or "").strip()
        if (
            not clean_path
            or clean_path.startswith("/")
            or "\\" in clean_path
            or "://" in clean_path
            or any(part in ("", ".", "..") for part in clean_path.split("/"))
            or any(ord(ch) < 32 for ch in clean_path)
        ):
            raise ValueError(f"Unsafe Telegram file_path: {file_path!r}")

        quoted = urllib.parse.quote(clean_path, safe="/")
        url = f"{self.api_base_url}/file/bot{self.token}/{quoted}"
        req = urllib.request.Request(url, method="GET")
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw_len = resp.headers.get("Content-Length")
                if raw_len is not None:
                    try:
                        if int(raw_len) > max_bytes:
                            raise FileTooLargeError(
                                f"Attachment Content-Length exceeds limit ({int(raw_len):,} > {max_bytes:,} bytes)"
                            )
                    except ValueError:
                        pass
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise FileTooLargeError(
                            f"Attachment stream exceeded limit ({max_bytes:,} bytes)"
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
        except urllib.error.HTTPError as exc:
            # Never propagate raw URL containing bot token in exception text
            raise RuntimeError(f"Telegram file download failed with HTTP {exc.code}") from None
        except http.client.HTTPException as exc:
            raise RuntimeError(
                self._redact_token(f"Telegram file download HTTP error: {exc}")
            ) from None
        except urllib.error.URLError as exc:
            raise RuntimeError(
                self._redact_token(f"Telegram file download network error: {exc.reason}")
            ) from None

    def send_message(
        self,
        chat_id: str | int,
        text: str,
        *,
        thread_id: int = 0,
        disable_notification: bool = False,
        disable_web_page_preview: bool = False,
        reply_markup: dict | None = None,
        markdown: bool = False,
    ) -> dict:
        if not self.configured:
            log.info(
                "[DRY-RUN Telegram sendMessage] chat=%s thread=%s silent=%s text=%s",
                chat_id,
                thread_id,
                disable_notification,
                text[:160],
            )
            return {"ok": True, "dry_run": True}

        safe_text = text if len(text) <= 4090 else text[:4087] + "..."
        base_payload: dict = {
            "chat_id": int(chat_id),
            "disable_notification": bool(disable_notification),
        }
        if disable_web_page_preview:
            base_payload["link_preview_options"] = {"is_disabled": True}
        if thread_id > 1:
            base_payload["message_thread_id"] = int(thread_id)
        if reply_markup is not None:
            base_payload["reply_markup"] = reply_markup

        if markdown:
            html_text = markdown_to_telegram_html(safe_text)
            if len(html_text) <= 4096:
                html_payload = dict(base_payload)
                html_payload["text"] = html_text
                html_payload["parse_mode"] = "HTML"
                try:
                    return self._api_json("sendMessage", html_payload)
                except (urllib.error.HTTPError, RuntimeError) as exc:
                    if isinstance(exc, urllib.error.HTTPError) and exc.code != 400:
                        raise
                    log.warning(
                        "Telegram HTML parse failed (%s); falling back to plain text",
                        exc,
                    )

        plain_payload = dict(base_payload)
        plain_payload["text"] = safe_text
        return self._api_json("sendMessage", plain_payload)

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> dict:
        if not self.configured:
            return {"ok": True, "dry_run": True}
        payload: dict = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        return self._api_json("answerCallbackQuery", payload, timeout=10, retries=0)

    def edit_message_text(
        self,
        chat_id: str | int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
    ) -> dict:
        if not self.configured:
            return {"ok": True, "dry_run": True}
        safe_text = text if len(text) <= 4090 else text[:4087] + "..."
        payload: dict = {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "text": safe_text,
            "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
        }
        return self._api_json("editMessageText", payload, timeout=15, retries=1)

    def send_document(
        self,
        chat_id: str | int,
        *,
        filename: str,
        content: bytes,
        caption: str = "",
        thread_id: int = 0,
        disable_notification: bool = False,
    ) -> dict:
        if not self.configured:
            log.info(
                "[DRY-RUN Telegram sendDocument] chat=%s thread=%s file=%s bytes=%d caption=%s",
                chat_id,
                thread_id,
                filename,
                len(content),
                caption[:120],
            )
            return {"ok": True, "dry_run": True}

        fields: dict[str, str] = {
            "chat_id": str(chat_id),
            "disable_notification": "true" if disable_notification else "false",
        }
        if caption:
            fields["caption"] = caption[:1024]
        if thread_id > 1:
            fields["message_thread_id"] = str(thread_id)
        return self._api_multipart(
            "sendDocument",
            fields=fields,
            file_field="document",
            filename=filename,
            file_bytes=content,
        )

    def send_photo(
        self,
        chat_id: str | int,
        *,
        filename: str,
        content: bytes,
        caption: str = "",
        thread_id: int = 0,
        disable_notification: bool = False,
        content_type: str = "image/png",
    ) -> dict:
        if not self.configured:
            log.info(
                "[DRY-RUN Telegram sendPhoto] chat=%s thread=%s file=%s bytes=%d caption=%s",
                chat_id,
                thread_id,
                filename,
                len(content),
                caption[:120],
            )
            return {"ok": True, "dry_run": True}

        fields: dict[str, str] = {
            "chat_id": str(chat_id),
            "disable_notification": "true" if disable_notification else "false",
        }
        if caption:
            fields["caption"] = caption[:1024]
        if thread_id > 1:
            fields["message_thread_id"] = str(thread_id)
        return self._api_multipart(
            "sendPhoto",
            fields=fields,
            file_field="photo",
            filename=filename,
            file_bytes=content,
            content_type=content_type,
        )

    def create_forum_topic(self, chat_id: str | int, name: str) -> dict:
        """Create a Forum Topic in a Telegram Supergroup (enforces 128-char Telegram limit)."""
        clean_name = (name or "Watch Mission").strip()[:128] or "Watch Mission"
        if not self.configured:
            return {"ok": True, "dry_run": True, "result": {"message_thread_id": 2, "name": clean_name}}
        return self._api_json(
            "createForumTopic",
            {"chat_id": int(chat_id), "name": clean_name},
            timeout=20,
            retries=1,
        )

    def edit_forum_topic(self, chat_id: str | int, thread_id: int, name: str) -> dict:
        """Rename an existing Forum Topic in-place (enforces 128-char Telegram limit)."""
        clean_name = (name or "Watch Mission").strip()[:128] or "Watch Mission"
        if not self.configured:
            return {"ok": True, "dry_run": True}
        return self._api_json(
            "editForumTopic",
            {"chat_id": int(chat_id), "message_thread_id": int(thread_id), "name": clean_name},
            timeout=15,
            retries=1,
        )

    def close_forum_topic(self, chat_id: str | int, thread_id: int) -> dict:
        if not self.configured:
            return {"ok": True, "dry_run": True}
        return self._api_json(
            "closeForumTopic",
            {"chat_id": int(chat_id), "message_thread_id": int(thread_id)},
            timeout=15,
            retries=1,
        )

    def reopen_forum_topic(self, chat_id: str | int, thread_id: int) -> dict:
        if not self.configured:
            return {"ok": True, "dry_run": True}
        return self._api_json(
            "reopenForumTopic",
            {"chat_id": int(chat_id), "message_thread_id": int(thread_id)},
            timeout=15,
            retries=1,
        )

    def delete_forum_topic(self, chat_id: str | int, thread_id: int) -> dict:
        if not self.configured:
            return {"ok": True, "dry_run": True}
        return self._api_json(
            "deleteForumTopic",
            {"chat_id": int(chat_id), "message_thread_id": int(thread_id)},
            timeout=15,
            retries=1,
        )
