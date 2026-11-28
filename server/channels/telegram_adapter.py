# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Thin Telegram UI adapter isolating Forum Topic and delivery calls from core DAG logic."""

from __future__ import annotations

import logging
import urllib.error
from dataclasses import dataclass

from ..telegram_client import TelegramClient, build_topic_deep_link
from ..watchers.schema import MAX_TOPIC_TITLE_CHARS

log = logging.getLogger("agy-bridge.channels.telegram")


@dataclass(frozen=True)
class TopicHandle:
    channel: str
    chat_id: str
    thread_id: int
    topic_name: str
    deep_link: str


@dataclass(frozen=True)
class CoreDeliveryEvent:
    mission_id: str
    mission_title: str
    chat_id: str
    thread_id: int
    text: str
    markdown: bool = True
    disable_notification: bool = False
    filename_prefix: str = ""


def is_topic_deleted_http_error(exc: Exception) -> bool:
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 400:
        return False
    try:
        body = exc.read().decode("utf-8", errors="replace").lower()
    except Exception:
        body = str(exc).lower()
    return (
        "message thread not found" in body
        or "topic_deleted" in body
        or "topic_closed" in body
    )


class TelegramChannelAdapter:
    """Adapter translating core kernel lifecycle/delivery calls into Telegram Bot API operations."""

    channel_name = "telegram"

    def __init__(
        self,
        client: TelegramClient,
        *,
        forum_chat_id: int | None = None,
    ) -> None:
        self.client = client
        self.forum_chat_id = forum_chat_id

    @property
    def supports_topics(self) -> bool:
        return self.forum_chat_id is not None

    def is_forum_target(self, chat_id: str | int, thread_id: int) -> bool:
        if self.forum_chat_id is None:
            return False
        try:
            return int(str(chat_id).strip()) == self.forum_chat_id and int(thread_id) > 1
        except (TypeError, ValueError):
            return False

    def create_topic(self, topic_name: str) -> tuple[TopicHandle | None, str]:
        if self.forum_chat_id is None:
            return None, ""
        clean_name = (topic_name or "Watch Mission").strip()[:MAX_TOPIC_TITLE_CHARS] or "Watch Mission"
        try:
            res = self.client.create_forum_topic(self.forum_chat_id, clean_name)
        except Exception as exc:
            log.warning("create_forum_topic failed (%s): %s", clean_name, exc)
            return None, f"create_forum_topic_failed:{type(exc).__name__}"
        result = res.get("result") if isinstance(res, dict) else None
        if not isinstance(result, dict) or not result.get("message_thread_id"):
            return None, "create_forum_topic_failed"
        tid = int(result["message_thread_id"])
        return (
            TopicHandle(
                channel=self.channel_name,
                chat_id=str(self.forum_chat_id),
                thread_id=tid,
                topic_name=clean_name,
                deep_link=build_topic_deep_link(self.forum_chat_id, tid),
            ),
            "",
        )

    def rename_topic(self, chat_id: str | int, thread_id: int, new_name: str) -> bool:
        if not self.is_forum_target(chat_id, thread_id):
            return False
        clean_name = (new_name or "Watch Mission").strip()[:MAX_TOPIC_TITLE_CHARS] or "Watch Mission"
        try:
            self.client.edit_forum_topic(int(str(chat_id).strip()), int(thread_id), clean_name)
            return True
        except Exception as exc:
            log.warning("edit_forum_topic failed (thread=%s): %s", thread_id, exc)
            return False

    def close_topic(self, chat_id: str | int, thread_id: int) -> bool:
        if not self.is_forum_target(chat_id, thread_id):
            return False
        try:
            self.client.close_forum_topic(int(str(chat_id).strip()), int(thread_id))
            return True
        except Exception as exc:
            log.warning("close_forum_topic failed (thread=%s): %s", thread_id, exc)
            return False

    def reopen_topic(self, chat_id: str | int, thread_id: int) -> bool:
        if not self.is_forum_target(chat_id, thread_id):
            return False
        try:
            self.client.reopen_forum_topic(int(str(chat_id).strip()), int(thread_id))
            return True
        except Exception as exc:
            log.warning("reopen_forum_topic failed (thread=%s): %s", thread_id, exc)
            return False

    def delete_topic(self, chat_id: str | int, thread_id: int) -> bool:
        if not self.is_forum_target(chat_id, thread_id):
            return False
        try:
            self.client.delete_forum_topic(int(str(chat_id).strip()), int(thread_id))
            return True
        except Exception as exc:
            log.warning("delete_forum_topic failed (thread=%s): %s", thread_id, exc)
            return False

    def send_notice(
        self,
        chat_id: str | int,
        text: str,
        *,
        thread_id: int = 0,
        disable_notification: bool = False,
        markdown: bool = False,
    ) -> bool:
        try:
            self.client.send_message(
                chat_id,
                text,
                thread_id=thread_id,
                disable_notification=disable_notification,
                disable_web_page_preview=True,
                markdown=markdown,
            )
            return True
        except Exception as exc:
            log.warning("Telegram notice failed (chat=%s thread=%s): %s", chat_id, thread_id, exc)
            return False

    def deliver_event(self, event: CoreDeliveryEvent) -> tuple[bool, str]:
        """Deliver a core kernel event to Telegram, reporting 'topic_deleted' on gone threads."""
        try:
            if event.markdown:
                self.client.send_text_or_markdown_file(
                    event.chat_id,
                    event.text,
                    thread_id=event.thread_id,
                    disable_notification=event.disable_notification,
                    disable_web_page_preview=True,
                    filename_prefix=event.filename_prefix or f"watch-{event.mission_id}",
                )
            else:
                self.client.send_message(
                    event.chat_id,
                    event.text,
                    thread_id=event.thread_id,
                    disable_notification=event.disable_notification,
                    disable_web_page_preview=True,
                )
            return True, ""
        except Exception as exc:
            if is_topic_deleted_http_error(exc) and event.thread_id > 1:
                return False, "topic_deleted"
            log.warning(
                "Telegram delivery failed for mission=%s: %s",
                event.mission_id,
                exc,
            )
            return False, f"telegram_error:{type(exc).__name__}"
