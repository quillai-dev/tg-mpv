"""Generic Telegram bot interaction layer, with pluggable bot-specific
adapters and generic pagination ("Load More") support.

This module isolates everything specific to talking to a search/media bot
(such as @weeceebot) behind a small, generic abstraction:

    search(query)          -> BotResult (text + buttons + media)
    classify_buttons(...)  -> (selectable ResultOptions, optional LOAD_MORE option)
    select_result(...)     -> BotResult (follow-up after picking a result)
    load_more(...)         -> BotResult (follow-up after paginating)

It deliberately does NOT hardcode assumptions about the exact current UI of
any particular bot:

  1. Sending a message to the bot.
  2. Listening for new incoming messages from that bot for a short,
     debounced window (bots often send multiple messages in a burst:
     a "searching..." notice, then results, etc).
  3. Extracting text, inline keyboard buttons, and playable media from the
     messages collected during that window.
  4. Classifying each button as a normal selectable RESULT or as the
     semantic LOAD_MORE action, using a combination of text patterns,
     callback data hints, and result-count text found in the surrounding
     message -- never a single hardcoded string.

Multiple bots are supported via a small adapter registry
(`get_bot_adapter`). Each bot gets a `BotAdapter` subclass; unknown bots
fall back to the generic, pattern-based adapter. If the bot's workflow
changes, only this module should need to change -- the streaming engine
(server.py / stream.py) operates purely on a Telethon media object once one
has been selected, independent of which bot found it or how pagination
worked.
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Optional

from telethon import TelegramClient, events
from telethon.tl.types import Message

from .media import MediaInfo, SubtitleInfo, extract_media_info, extract_subtitle_info

logger = logging.getLogger("tg_mpv.bot")

# How long to wait, after the most recent message from the bot, before we
# consider its "burst" of responses finished.
QUIET_PERIOD_SECS = 2.5
# Longer quiet period used while we have NOT yet seen anything useful (a
# playable video or a clickable button). Many bots first send an ad/notice
# message, think for a few seconds, and only then send the real results.
PATIENT_QUIET_PERIOD_SECS = 8.0
# Hard ceiling so we never hang forever waiting on a bot that never replies.
MAX_WAIT_SECS = 40.0


class BotError(Exception):
    """Raised for bot-interaction failures (timeout, no response, etc)."""


def _button_url(btn) -> Optional[str]:
    """URL of a Telethon `MessageButton` if it is a link button, else None.

    Uses the button's own `.url` property rather than isinstance checks on
    Telethon's raw TL classes: those were renamed in newer Telethon releases
    (KeyboardButtonUrl -> KeyboardInlineButton/InlineButtonTypeUrl), while
    `MessageButton.url` / `.data` work across versions."""
    url = getattr(btn, "url", None)
    return url if isinstance(url, str) and url else None


# Buttons that are not results: purchases, upgrades, ads and "close". Clicking
# them is pointless at best, and a payment prompt at worst, so they are never
# offered to the user.
_PROMO_RE = re.compile(
    # Narrow on purpose: result buttons are often movie titles ("Star Wars",
    # "Upgrade", "Pay It Forward"), which must never be hidden.
    r"\bvip\b|subscri|purchase|donat|upgrade\s+to|buy\s+now|pay\s+with|\b\d+\s*stars?\b"
    r"|اشتراك|ترقية|ارتقاء|ادفع|شراء|تبرع|بريميوم|بدون\s+إعلانات|بدون\s+اعلانات"
    r"|\d+\s*(?:نجمة|نجوم)|(?:نجمة|نجوم)\s*\d+",
    re.IGNORECASE,
)
_DISMISS_RE = re.compile(r"^[\W_]*(close|cancel|dismiss|إغلاق|اغلاق|إلغاء|الغاء)[\W_]*$", re.IGNORECASE)


def is_promo_button(text: str) -> bool:
    """A subscription / upgrade / payment / ad button, or a plain "close"."""
    text = text or ""
    return bool(_PROMO_RE.search(text) or _DISMISS_RE.match(text))


def link_cards(messages) -> list[tuple[str, str]]:
    """(title, url) of the links carried by the bot's non-video messages.

    Some bots answer with "cards" -- a picture, a description and a
    "click here to watch" link -- instead of sending the video itself.
    Returns an empty list for bots that send videos."""
    cards: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in messages:
        if extract_media_info(m) is not None:
            continue
        getter = getattr(m, "get_entities_text", None)
        if getter is None:
            continue
        try:
            found = getter()
        except Exception:  # noqa: BLE001 - purely informational
            continue
        text = (getattr(m, "message", "") or "").strip()
        title = next((ln.strip() for ln in text.splitlines() if ln.strip()), "(no title)")
        for entity, entity_text in found:
            url = getattr(entity, "url", None) or (entity_text if entity_text.startswith("http") else None)
            if url and url not in seen:
                seen.add(url)
                cards.append((title[:60], url))
    return cards


class NoResultsError(BotError):
    """The bot answered (or stayed silent) but produced nothing playable or
    selectable -- the caller may try a reworded query."""


async def _retry(call, attempts: int = 3):
    """Await `call()`, retrying transient network errors with backoff."""
    for attempt in range(1, attempts + 1):
        try:
            return await call()
        except (ConnectionError, OSError, asyncio.TimeoutError):
            if attempt == attempts:
                raise
            await asyncio.sleep(2 ** (attempt - 1))


@dataclass(frozen=True)
class BotButton:
    """A single inline keyboard button."""

    text: str
    row: int
    col: int
    is_url: bool = False
    url: Optional[str] = None
    data: Optional[bytes] = None  # callback_data, when present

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
    subtitles: list[SubtitleInfo] = field(default_factory=list)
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


@dataclass(frozen=True)
class ResultOption:
    """A selectable (or LOAD_MORE) button, tied to the message that owns it.

    `identity` is a stable-ish key used for de-duplication when
    accumulating paginated results: (chat_id, message_id, row, col). This
    is stable across a single message's lifetime (including in-place
    edits, since row/col only grow as more buttons are appended) and
    naturally distinct across brand-new messages.
    """

    identity: tuple
    button: BotButton
    source_message: Message


# --------------------------------------------------------------------------
# Generic LOAD_MORE detection
# --------------------------------------------------------------------------

# Patterns that, on their own, confidently indicate a pagination control --
# regardless of which bot sent it. Matched against normalized (lowercased,
# punctuation/emoji stripped) button text.
_STRONG_LOAD_MORE_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bload\s*more\b",
        r"\bmore\s*results?\b",
        r"\bshow\s*more\b",
        r"\bnext\s*results?\b",
        r"\bnext\s*page\b",
        r"^next$",
        r"تحميل\s*المزيد",
        r"عرض\s*المزيد",
        r"المزيد\s*من\s*النتائج",
    )
]

# Patterns that are ambiguous alone (e.g. a bare "More" could be a
# "Settings" style menu, not pagination) and require a corroborating
# signal -- a visible result-count/progress indicator in the surrounding
# message text, or a pagination-flavored callback_data payload.
_WEAK_LOAD_MORE_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (r"^more$", r"^المزيد$")
]

# A bare numeric range used as a button label, e.g. "11-20", commonly used
# by bots as an implicit "go to the next page of results" control.
_RANGE_BUTTON_RE = re.compile(r"^\s*\d+\s*-\s*\d+\s*$")

# Result-count / progress indicators that can appear in message text, e.g.
# "10 of 46", "10 من 46", "1-10 of 46", "10/46".
_PROGRESS_RE = re.compile(r"(\d+)\s*(?:of|من|/)\s*(\d+)")

# Hints inside callback_data payloads that suggest a pagination action.
_CALLBACK_HINT_RE = re.compile(
    r"\b(load_?more|next_?page|page_?\d+|offset_?\d+|more)\b", re.IGNORECASE
)

# Strips emoji/arrows/punctuation for text normalization, keeping Unicode
# word characters (including Arabic letters) and whitespace.
_NON_WORD_RE = re.compile(r"[^\w\s]", re.UNICODE)


def _normalize_button_text(text: str) -> str:
    cleaned = _NON_WORD_RE.sub(" ", text or "")
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def parse_progress(message_text: str) -> Optional[tuple[int, int]]:
    """Best-effort extraction of a "loaded of total" indicator from bot
    text, e.g. "عرض 10 من 46 نتيجة" -> (10, 46), or "10 of 46" -> (10, 46).

    Returns None if no such pattern is found. This is used only as a
    corroborating signal for ambiguous button text -- never as the sole
    trigger for clicking a button.
    """
    match = _PROGRESS_RE.search(message_text or "")
    if not match:
        return None
    try:
        loaded, total = int(match.group(1)), int(match.group(2))
    except ValueError:
        return None
    return loaded, total


class BotAdapter:
    """Generic, pattern-based adapter for a conversation with a Telegram
    bot. Used directly for unknown bots (as `GenericBotAdapter`), and
    subclassed by bot-specific adapters that need extra, exact-match rules
    (see `WeeCeeBotAdapter` below).
    """

    # Overridable by subclasses to add bot-specific exact-match rules
    # without needing to touch the generic detection logic.
    STRONG_LOAD_MORE_PATTERNS = _STRONG_LOAD_MORE_PATTERNS
    WEAK_LOAD_MORE_PATTERNS = _WEAK_LOAD_MORE_PATTERNS

    def __init__(self, client: TelegramClient, bot_username: str) -> None:
        self._client = client
        self._bot_username = bot_username
        self._entity = None
        # Learned per-bot behaviour (filled by the CLI from prefs.json):
        #   first_useful_delay: typical seconds until the bot sends something useful
        #   load_more_texts:    button labels that proved to be "load more"
        self.profile: dict = {}
        # Measured during the last burst (read back by the CLI to learn):
        self.last_first_useful_delay: Optional[float] = None

    async def _get_entity(self):
        if self._entity is None:
            self._entity = await self._client.get_entity(self._bot_username)
        return self._entity

    @asynccontextmanager
    async def _listen(self):
        """Register the message listeners BEFORE we send/click anything, so
        a fast bot reply can never be missed. Yields a queue that receives
        both new messages and in-place edits from the bot."""
        entity = await self._get_entity()
        queue: asyncio.Queue[Message] = asyncio.Queue()

        async def _handler(event) -> None:
            await queue.put(event.message)

        new_ev = events.NewMessage(incoming=True, from_users=entity)
        edit_ev = events.MessageEdited(incoming=True, from_users=entity)
        self._client.add_event_handler(_handler, new_ev)
        self._client.add_event_handler(_handler, edit_ev)
        try:
            yield queue
        finally:
            self._client.remove_event_handler(_handler, new_ev)
            self._client.remove_event_handler(_handler, edit_ev)

    @staticmethod
    def _is_useful(messages: list[Message]) -> bool:
        """True once the burst contains something we can act on: a
        playable video, or at least one clickable (callback) button."""
        for m in messages:
            if extract_media_info(m) is not None:
                return True
            for row in (m.buttons or []):
                for btn in row:
                    if not _button_url(btn):
                        return True
        return False

    async def _drain(self, queue: "asyncio.Queue[Message]") -> list[Message]:
        """Collect a debounced burst of messages from `queue`.

        Waits for the first message, then keeps collecting until a quiet
        period passes with no new message. The quiet period is short once
        we already have something useful, and much longer while we only
        have ads/notices -- otherwise we would stop listening before the
        bot sends the actual results. Edited messages replace the earlier
        copy of the same message id.
        """
        collected: list[Message] = []
        loop = asyncio.get_event_loop()
        started = loop.time()
        deadline = started + MAX_WAIT_SECS
        self.last_first_useful_delay = None
        patient = self._patient_quiet_period()

        def _add(msg: Message) -> None:
            for i, old in enumerate(collected):
                if old.id == msg.id:
                    collected[i] = msg
                    return
            collected.append(msg)

        try:
            _add(await asyncio.wait_for(queue.get(), timeout=MAX_WAIT_SECS))
        except asyncio.TimeoutError:
            return collected

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            useful = self._is_useful(collected)
            if useful and self.last_first_useful_delay is None:
                self.last_first_useful_delay = loop.time() - started
            quiet = QUIET_PERIOD_SECS if useful else patient
            try:
                _add(await asyncio.wait_for(queue.get(), timeout=min(quiet, remaining)))
            except asyncio.TimeoutError:
                break

        if self.last_first_useful_delay is None and self._is_useful(collected):
            self.last_first_useful_delay = loop.time() - started
        return collected

    def _patient_quiet_period(self) -> float:
        """How long to keep waiting while only ads/notices have arrived.

        Starts at PATIENT_QUIET_PERIOD_SECS and, once we have learned how
        slow this particular bot usually is, adapts to ~2x that delay
        (never below 4s or above 15s)."""
        learned = self.profile.get("first_useful_delay")
        if isinstance(learned, (int, float)) and learned > 0:
            return max(4.0, min(15.0, learned * 2))
        return PATIENT_QUIET_PERIOD_SECS

    @staticmethod
    def _extract_buttons(message: Message) -> list[BotButton]:
        buttons: list[BotButton] = []
        if not message.buttons:
            return buttons
        for row_idx, row in enumerate(message.buttons):
            for col_idx, btn in enumerate(row):
                url = _button_url(btn)
                is_url = bool(url)
                data = getattr(btn, "data", None) if not is_url else None
                buttons.append(
                    BotButton(
                        text=btn.text, row=row_idx, col=col_idx, is_url=is_url, url=url, data=data
                    )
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

        if logger.isEnabledFor(logging.DEBUG):
            # Structural-only diagnostic dump of every message in the burst
            # (media AND non-media), so it's possible to verify whether a
            # pagination control such as "Load More" was actually received
            # from Telegram even when it lives on a message with no media.
            # Never logs session/auth data, callback_data bytes, or content
            # beyond a short text preview.
            for m in messages:
                text_preview = (getattr(m, "message", "") or "").strip()
                if len(text_preview) > 60:
                    text_preview = text_preview[:57] + "..."
                has_media = extract_media_info(m) is not None
                has_markup = bool(getattr(m, "reply_markup", None))
                btns = BotAdapter._extract_buttons(m)
                logger.debug(
                    "MESSAGE id=%s media=%s text=%r has_reply_markup=%s buttons=%d",
                    m.id, has_media, text_preview, has_markup, len(btns),
                )
                for b in btns:
                    logger.debug("  [%d,%d] %r", b.row, b.col, b.text)

        return BotResult(
            messages=messages,
            text="\n".join(text_parts),
            buttons=buttons,
            media=media,
            _button_message=button_message,
        )

    async def search(self, text: str) -> BotResult:
        """Send a search query to the bot and collect its response burst."""
        entity = await self._get_entity()
        async with self._listen() as queue:
            await _retry(lambda: self._client.send_message(entity, text))
            messages = await self._drain(queue)
        if not messages:
            raise NoResultsError(
                f"No response from {self._bot_username}. The bot may be offline "
                "or the query produced no results."
            )
        return self._build_result(messages)

    # Backwards-compatible alias (previous public API name).
    async def query(self, text: str) -> BotResult:
        return await self.search(text)

    async def click(self, message: Message, button: BotButton) -> BotResult:
        """Click a specific button on a specific message and collect the
        follow-up burst. This is the low-level primitive both normal
        result-selection and LOAD_MORE pagination are built on."""
        if button.is_url:
            raise BotError("Cannot click a URL button; it is not a callback action.")

        async with self._listen() as queue:
            await _retry(lambda: message.click(button.row, button.col))
            messages = await self._drain(queue)
        if not messages:
            # Some bots edit the existing message in place instead of
            # sending a new one (e.g. appending more results, or replacing
            # the results list with the video). Re-fetch to pick up edits.
            refreshed = await self._client.get_messages(message.chat_id, ids=message.id)
            messages = [refreshed] if refreshed else []
        if not messages:
            raise BotError("No response after selecting that option.")
        return self._build_result(messages)

    async def select(self, result: BotResult, button: BotButton) -> BotResult:
        """Click an inline keyboard button on `result`'s owning message.

        Kept for backwards compatibility; prefer `select_result` /
        `load_more` with a `ResultOption` where possible, since they carry
        an explicit source message (correct even if a result spans
        multiple messages).
        """
        if result._button_message is None:
            raise BotError("This result has no clickable buttons.")
        return await self.click(result._button_message, button)

    async def select_result(self, option: ResultOption) -> BotResult:
        """Select a normal (non-LOAD_MORE) result option."""
        return await self.click(option.source_message, option.button)

    async def load_more(self, option: ResultOption) -> BotResult:
        """Click the LOAD_MORE option to fetch the next page of results."""
        return await self.click(option.source_message, option.button)

    # ----------------------------------------------------------------
    # Generic button classification
    # ----------------------------------------------------------------

    def is_load_more_button(self, button: BotButton, message_text: str) -> bool:
        """Decide whether `button` represents the semantic LOAD_MORE
        action, using text patterns, callback data, and result-count
        context -- never text matching alone as the only mechanism.

        Conservative by design: ambiguous single-word buttons ("More")
        only count as LOAD_MORE when corroborated by a progress indicator
        in the message text or a pagination-flavored callback payload.
        """
        if _RANGE_BUTTON_RE.match(button.text or ""):
            return True

        if (button.text or "").strip() in self.profile.get("load_more_texts", ()):
            return True

        normalized = _normalize_button_text(button.text)

        for pattern in self.STRONG_LOAD_MORE_PATTERNS:
            if pattern.search(normalized):
                return True

        is_weak_match = any(p.search(normalized) for p in self.WEAK_LOAD_MORE_PATTERNS)

        callback_hint = False
        if button.data:
            try:
                decoded = button.data.decode("utf-8", errors="ignore")
            except Exception:
                decoded = ""
            callback_hint = bool(_CALLBACK_HINT_RE.search(decoded))

        if is_weak_match:
            if parse_progress(message_text) is not None:
                return True
            if callback_hint:
                return True
            return False

        # No text match at all, but a strong callback-data hint plus a
        # visible progress indicator is still a reasonably safe signal
        # (some bots use empty/emoji-only labels).
        if callback_hint and parse_progress(message_text) is not None:
            return True

        return False

    def classify_buttons(
        self, result: BotResult
    ) -> tuple[list[ResultOption], Optional[ResultOption]]:
        """Split a result's buttons into normal selectable options and, at
        most, one LOAD_MORE option. URL buttons are ignored entirely (they
        are not clickable bot actions).
        """
        if not result.has_buttons or result._button_message is None:
            return [], None

        message = result._button_message
        message_text = result.text

        selectable: list[ResultOption] = []
        load_more: Optional[ResultOption] = None

        for button in result.buttons:
            if not button.selectable or is_promo_button(button.text):
                continue
            option = ResultOption(
                identity=(message.chat_id, message.id, button.row, button.col),
                button=button,
                source_message=message,
            )
            if load_more is None and self.is_load_more_button(button, message_text):
                load_more = option
                continue
            selectable.append(option)

        return selectable, load_more


# `GenericBotAdapter` is the explicit, spec-facing name for the fallback
# adapter used for any bot without a dedicated subclass. It is identical to
# the base `BotAdapter` -- all of its logic is already bot-agnostic.
GenericBotAdapter = BotAdapter


class WeeCeeBotAdapter(BotAdapter):
    """Adapter for @weeceebot.

    Observed workflow:

        search query
            -> first batch of results (as inline buttons)
            -> "عرض 10 من 46 نتيجة" (progress text)
            -> "⬇️ تحميل المزيد" (LOAD_MORE button)
            -> more results appended

    The exact button string is recognized here as one bot-specific rule,
    layered on top of (not a replacement for) the generic detection in the
    base class -- so this adapter keeps working even if @weeceebot tweaks
    punctuation/emoji, and the same generic detection logic benefits any
    other bot that happens to use similar phrasing.
    """

    KNOWN_LOAD_MORE_TEXTS = {
        "⬇️ تحميل المزيد",
        "تحميل المزيد",
    }

    def is_load_more_button(self, button: BotButton, message_text: str) -> bool:
        if (button.text or "").strip() in self.KNOWN_LOAD_MORE_TEXTS:
            return True
        return super().is_load_more_button(button, message_text)


# --------------------------------------------------------------------------
# Bot registry / factory
# --------------------------------------------------------------------------

BOT_ADAPTER_REGISTRY: dict[str, type[BotAdapter]] = {
    "@weeceebot": WeeCeeBotAdapter,
}


def _normalize_bot_username(name: str) -> str:
    name = (name or "").strip()
    if not name.startswith("@"):
        name = "@" + name
    return name.lower()


def get_bot_adapter(client: TelegramClient, bot_username: str) -> BotAdapter:
    """Look up (or fall back to the generic) adapter for `bot_username`.

    Adding support for a new bot later only requires adding one entry to
    `BOT_ADAPTER_REGISTRY` (and, if it needs special-cased rules, a small
    `BotAdapter` subclass) -- nothing else in the application needs to
    change.
    """
    key = _normalize_bot_username(bot_username)
    adapter_cls = BOT_ADAPTER_REGISTRY.get(key, GenericBotAdapter)
    return adapter_cls(client, bot_username)
