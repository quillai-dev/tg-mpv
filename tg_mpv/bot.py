"""Generic Telegram bot interaction layer.

This module isolates everything specific to talking to a search/media bot
(such as @weeceebot) behind a small, generic abstraction:

    query -> BotResult (text + buttons + media)
    select(button) -> BotResult (follow-up text + buttons + media)

It deliberately does NOT hardcode assumptions about the exact current UI of
any particular bot. It works by:

  1. Sending a message to the bot.
  2. Listening for new incoming messages from that bot for a short,
     debounced window (bots often send multiple messages in a burst:
     a "searching..." notice, then results, etc).
  3. Extracting text, inline keyboard buttons, and playable media from the
     messages collected during that window.

If the bot's workflow changes, only this module should need to change --
the streaming engine (server.py / stream.py) operates purely on a Telethon
media object once one has been selected, independent of how it was found.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional

from telethon import TelegramClient, events
from telethon.tl.types import Message, KeyboardButtonCallback, KeyboardButtonUrl

from .media import MediaInfo, extract_media_info

# How long to wait, after the most recent message from the bot, before we
# consider its "burst" of responses finished.
QUIET_PERIOD_SECS = 1.5
# Hard ceiling so we never hang forever waiting on a bot that never replies.
MAX_WAIT_SECS = 20.0


class BotError(Exception):
    """Raised for bot-interaction failures (timeout, no response, etc)."""


@dataclass(frozen=True)
class BotButton:
    """A single inline keyboard button."""

    text: str
    row: int
    col: int
    is_url: bool = False
    url: Optional[str] = None

    @property
    def selectable(self) -> bool:
        """Whether this button can be clicked to get a bot response
        (callback buttons), as opposed to a plain URL link button."""
        return not self.is_url


@dataclass
class BotResult:
    """The bot's response state after a query or a button click."""

    messages: list[Message] = field(default_factory=list)
    text: str = ""
    buttons: list[BotButton] = field(default_factory=list)
    media: list[MediaInfo] = field(default_factory=list)
    # The message that owns `buttons`, needed to click() them.
    _button_message: Optional[Message] = None

    @property
    def has_media(self) -> bool:
        return bool(self.media)

    @property
    def has_buttons(self) -> bool:
        return bool(self.buttons)

    @property
    def is_empty(self) -> bool:
        return not self.messages


class BotAdapter:
    """Stateful adapter for a single conversation with a Telegram bot."""

    def __init__(self, client: TelegramClient, bot_username: str) -> None:
        self._client = client
        self._bot_username = bot_username
        self._entity = None

    async def _get_entity(self):
        if self._entity is None:
            self._entity = await self._client.get_entity(self._bot_username)
        return self._entity

    async def _collect_burst(self) -> list[Message]:
        """Collect a debounced burst of messages from the bot.

        Listens for NewMessage / MessageEdited events from the bot entity
        until QUIET_PERIOD_SECS pass without a new message, or MAX_WAIT_SECS
        total elapses.
        """
        entity = await self._get_entity()
        queue: asyncio.Queue[Message] = asyncio.Queue()

        @self._client.on(events.NewMessage(from_users=entity))
        async def _handler(event: events.NewMessage.Event) -> None:
            await queue.put(event.message)

        collected: list[Message] = []
        loop = asyncio.get_event_loop()
        deadline = loop.time() + MAX_WAIT_SECS
        try:
            # Wait for at least one message (up to the hard ceiling).
            try:
                first = await asyncio.wait_for(queue.get(), timeout=MAX_WAIT_SECS)
                collected.append(first)
            except asyncio.TimeoutError:
                return collected

            # Then keep draining until quiet period elapses or deadline hit.
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                timeout = min(QUIET_PERIOD_SECS, remaining)
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=timeout)
                    collected.append(msg)
                except asyncio.TimeoutError:
                    break
        finally:
            self._client.remove_event_handler(_handler)

        return collected

    @staticmethod
    def _extract_buttons(message: Message) -> list[BotButton]:
        buttons: list[BotButton] = []
        if not message.buttons:
            return buttons
        for row_idx, row in enumerate(message.buttons):
            for col_idx, btn in enumerate(row):
                is_url = isinstance(btn.button, KeyboardButtonUrl)
                url = getattr(btn.button, "url", None) if is_url else None
                buttons.append(
                    BotButton(text=btn.text, row=row_idx, col=col_idx, is_url=is_url, url=url)
                )
        return buttons

    @staticmethod
    def _build_result(messages: list[Message]) -> BotResult:
        text_parts = [m.message for m in messages if getattr(m, "message", None)]
        media: list[MediaInfo] = []
        buttons: list[BotButton] = []
        button_message: Optional[Message] = None

        for m in messages:
            info = extract_media_info(m)
            if info is not None:
                media.append(info)

        # Buttons usually live on the last message that has any; later
        # messages take priority as they represent the current UI state.
        for m in messages:
            btns = BotAdapter._extract_buttons(m)
            if btns:
                buttons = btns
                button_message = m

        return BotResult(
            messages=messages,
            text="\n".join(text_parts),
            buttons=buttons,
            media=media,
            _button_message=button_message,
        )

    async def query(self, text: str) -> BotResult:
        """Send a search query to the bot and collect its response burst."""
        entity = await self._get_entity()
        await self._client.send_message(entity, text)
        messages = await self._collect_burst()
        if not messages:
            raise BotError(
                f"No response from {self._bot_username}. The bot may be offline "
                "or the query produced no results."
            )
        return self._build_result(messages)

    async def select(self, result: BotResult, button: BotButton) -> BotResult:
        """Click an inline keyboard button and collect the follow-up burst."""
        if button.is_url:
            raise BotError("Cannot select a URL button; it is not a callback action.")
        if result._button_message is None:
            raise BotError("This result has no clickable buttons.")

        await result._button_message.click(button.row, button.col)
        messages = await self._collect_burst()
        if not messages:
            # Some bots edit the existing message in place instead of
            # sending a new one (e.g. replacing the results list with the
            # video). Re-fetch the button message to pick up edits.
            refreshed = await self._client.get_messages(
                result._button_message.chat_id, ids=result._button_message.id
            )
            messages = [refreshed] if refreshed else []
        if not messages:
            raise BotError("No response after selecting that option.")
        return self._build_result(messages)
