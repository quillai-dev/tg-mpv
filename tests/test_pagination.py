"""Tests for multi-bot adapter registry and generic LOAD_MORE pagination.

No real Telegram connection is used: BotButton/BotResult are constructed
directly, and a FakeAdapter overrides only the network-touching methods
(search/load_more/select_result) so cli._resolve_media's pagination loop
can be exercised end-to-end.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tg_mpv.bot import (
    BOT_ADAPTER_REGISTRY,
    BotAdapter,
    BotButton,
    BotResult,
    GenericBotAdapter,
    ResultOption,
    WeeCeeBotAdapter,
    get_bot_adapter,
    parse_progress,
)
from tg_mpv.cli import UserQuit, _resolve_media
from tg_mpv.media import MediaInfo


def _msg(chat_id=1, msg_id=1):
    return SimpleNamespace(chat_id=chat_id, id=msg_id)


def _result(buttons, text="", button_message=None, media=None):
    return BotResult(
        messages=[],
        text=text,
        buttons=buttons,
        media=media or [],
        _button_message=button_message,
    )


# --------------------------------------------------------------------------
# 1-4: LOAD_MORE text/variant detection
# --------------------------------------------------------------------------


def test_exact_arabic_load_more_detected_by_weeceebot_adapter():
    adapter = WeeCeeBotAdapter(client=None, bot_username="@weeceebot")
    btn = BotButton(text="⬇️ تحميل المزيد", row=0, col=0)
    assert adapter.is_load_more_button(btn, "") is True


def test_plain_arabic_load_more_without_emoji():
    adapter = WeeCeeBotAdapter(client=None, bot_username="@weeceebot")
    btn = BotButton(text="تحميل المزيد", row=0, col=0)
    assert adapter.is_load_more_button(btn, "") is True


def test_generic_adapter_also_detects_arabic_via_pattern_not_exact_string():
    # The generic adapter has no exact-match table at all -- this proves
    # detection isn't solely dependent on the hardcoded weeceebot string.
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    btn = BotButton(text="⬇️ تحميل المزيد", row=0, col=0)
    assert adapter.is_load_more_button(btn, "") is True


def test_english_next_detected():
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    btn = BotButton(text="Next", row=0, col=0)
    assert adapter.is_load_more_button(btn, "") is True


@pytest.mark.parametrize(
    "text",
    [
        "Load More",
        "Show more",
        "More results",
        "Next results",
        "Next page",
        "عرض المزيد",
        "المزيد من النتائج",
        "المزيد من النتائج ➡️",
        "11-20",
    ],
)
def test_various_load_more_phrasings(text):
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    btn = BotButton(text=text, row=0, col=0)
    assert adapter.is_load_more_button(btn, "") is True


def test_ambiguous_more_alone_requires_corroboration():
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    btn = BotButton(text="More", row=0, col=0)
    # No progress indicator in the surrounding text -> NOT confidently
    # LOAD_MORE (could be a "More options" settings-style button).
    assert adapter.is_load_more_button(btn, "Pick an option") is False
    # With a visible result-count/progress indicator -> corroborated.
    assert adapter.is_load_more_button(btn, "Showing 10 of 46") is True


def test_unrelated_button_not_classified_as_load_more():
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    for text in ("Settings", "Cancel", "Back", "S01E01"):
        btn = BotButton(text=text, row=0, col=0)
        assert adapter.is_load_more_button(btn, "Showing 10 of 46") is False


def test_parse_progress_variants():
    assert parse_progress("عرض 10 من 46 نتيجة") == (10, 46)
    assert parse_progress("10 of 46") == (10, 46)
    assert parse_progress("1-10 of 46") == (10, 46)
    assert parse_progress("10/46") == (10, 46)
    assert parse_progress("no numbers here") is None


# --------------------------------------------------------------------------
# 9: unknown bot falls back to GenericBotAdapter; default stays @weeceebot
# --------------------------------------------------------------------------


def test_known_bot_resolves_to_weeceebot_adapter():
    adapter = get_bot_adapter(client=None, bot_username="@weeceebot")
    assert isinstance(adapter, WeeCeeBotAdapter)


def test_known_bot_case_insensitive():
    adapter = get_bot_adapter(client=None, bot_username="@WeeCeeBot")
    assert isinstance(adapter, WeeCeeBotAdapter)


def test_unknown_bot_falls_back_to_generic_adapter():
    adapter = get_bot_adapter(client=None, bot_username="@totallyUnknownBot123")
    assert isinstance(adapter, GenericBotAdapter)
    assert not isinstance(adapter, WeeCeeBotAdapter)


def test_registry_default_maps_weeceebot():
    assert BOT_ADAPTER_REGISTRY["@weeceebot"] is WeeCeeBotAdapter


def test_bot_username_without_at_sign_is_normalized():
    adapter = get_bot_adapter(client=None, bot_username="weeceebot")
    assert isinstance(adapter, WeeCeeBotAdapter)


# --------------------------------------------------------------------------
# classify_buttons: selectable vs load_more split, URL buttons ignored
# --------------------------------------------------------------------------


def test_classify_buttons_splits_selectable_and_load_more():
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    m = _msg(msg_id=10)
    buttons = [
        BotButton(text="S01E01", row=0, col=0),
        BotButton(text="S01E02", row=1, col=0),
        BotButton(text="Next", row=2, col=0),
    ]
    result = _result(buttons, text="", button_message=m)
    selectable, load_more = adapter.classify_buttons(result)
    assert [o.button.text for o in selectable] == ["S01E01", "S01E02"]
    assert load_more is not None
    assert load_more.button.text == "Next"


def test_classify_buttons_no_load_more_button_present():
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    m = _msg(msg_id=11)
    buttons = [BotButton(text="S01E01", row=0, col=0), BotButton(text="S01E02", row=1, col=0)]
    result = _result(buttons, text="2 of 2", button_message=m)
    selectable, load_more = adapter.classify_buttons(result)
    assert len(selectable) == 2
    assert load_more is None  # end of pagination: no [n] Load more offered


def test_classify_buttons_ignores_url_buttons():
    adapter = GenericBotAdapter(client=None, bot_username="@somebot")
    m = _msg(msg_id=12)
    buttons = [
        BotButton(text="S01E01", row=0, col=0),
        BotButton(text="Visit our channel", row=1, col=0, is_url=True, url="https://example.com"),
    ]
    result = _result(buttons, text="", button_message=m)
    selectable, load_more = adapter.classify_buttons(result)
    assert len(selectable) == 1
    assert load_more is None


# --------------------------------------------------------------------------
# Result identity / de-duplication
# --------------------------------------------------------------------------


def test_result_option_identity_stable_for_same_message_and_position():
    m = _msg(chat_id=1, msg_id=42)
    btn = BotButton(text="S01E01", row=0, col=0)
    opt_a = ResultOption(identity=(m.chat_id, m.id, btn.row, btn.col), button=btn, source_message=m)
    opt_b = ResultOption(identity=(m.chat_id, m.id, btn.row, btn.col), button=btn, source_message=m)
    assert opt_a.identity == opt_b.identity


# --------------------------------------------------------------------------
# End-to-end pagination flow through cli._resolve_media
# --------------------------------------------------------------------------


class FakeAdapter(BotAdapter):
    """A BotAdapter whose network-touching methods are replaced with
    canned responses, so the pagination loop in cli.py can be exercised
    without any real Telegram connection."""

    def __init__(self, load_more_result: BotResult, select_result_result: BotResult):
        super().__init__(client=None, bot_username="@fakebot")
        self._load_more_result = load_more_result
        self._select_result_result = select_result_result
        self.load_more_calls = 0
        self.selected_option: ResultOption | None = None

    async def load_more(self, option: ResultOption) -> BotResult:
        self.load_more_calls += 1
        return self._load_more_result

    async def select_result(self, option: ResultOption) -> BotResult:
        self.selected_option = option
        return self._select_result_result


@pytest.mark.asyncio
async def test_pagination_accumulates_and_deduplicates_then_selects(monkeypatch):
    # Same underlying Telegram message, edited in place: page 1 has two
    # results + a Load More button in slot (2,0); page 2 replaces that
    # slot with a real result and appends two more.
    m = _msg(chat_id=1, msg_id=500)

    page1 = _result(
        buttons=[
            BotButton(text="S01E01", row=0, col=0),
            BotButton(text="S01E02", row=1, col=0),
            BotButton(text="⬇️ تحميل المزيد", row=2, col=0),
        ],
        text="عرض 2 من 5 نتيجة",
        button_message=m,
    )
    page2 = _result(
        buttons=[
            BotButton(text="S01E01", row=0, col=0),
            BotButton(text="S01E02", row=1, col=0),
            BotButton(text="S01E03", row=2, col=0),
            BotButton(text="S01E04", row=3, col=0),
            BotButton(text="S01E05", row=4, col=0),
        ],
        text="عرض 5 من 5 نتيجة",
        button_message=m,
    )
    final_media = MediaInfo(
        message_id=999, chat_id=1, document=object(), mime="video/mp4", name="S01E03.mp4", size=123
    )
    final_result = BotResult(messages=[], text="", buttons=[], media=[final_media], _button_message=None)

    adapter = FakeAdapter(load_more_result=page2, select_result_result=final_result)

    responses = iter(["n", "3"])  # load more, then pick accumulated option #3

    def fake_input(prompt=""):
        return next(responses)

    monkeypatch.setattr("builtins.input", fake_input)

    media = await _resolve_media(adapter, page1, debug=False)

    assert adapter.load_more_calls == 1
    assert media is final_media
    # Option #3 in the accumulated (deduplicated) list is "S01E03" --
    # S01E01/S01E02 from page1 must not have been duplicated.
    assert adapter.selected_option.button.text == "S01E03"


@pytest.mark.asyncio
async def test_pagination_end_hides_load_more(monkeypatch):
    m = _msg(chat_id=1, msg_id=600)
    only_page = _result(
        buttons=[
            BotButton(text="S01E01", row=0, col=0),
            BotButton(text="S01E02", row=1, col=0),
        ],
        text="2 of 2",
        button_message=m,
    )
    final_media = MediaInfo(
        message_id=1, chat_id=1, document=object(), mime="video/mp4", name="S01E01.mp4", size=10
    )
    final_result = BotResult(messages=[], text="", buttons=[], media=[final_media], _button_message=None)
    adapter = FakeAdapter(load_more_result=only_page, select_result_result=final_result)

    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        return "1"

    monkeypatch.setattr("builtins.input", fake_input)

    media = await _resolve_media(adapter, only_page, debug=False)

    assert media is final_media
    assert adapter.load_more_calls == 0  # never attempted; no [n] was offered


@pytest.mark.asyncio
async def test_user_can_quit_pagination(monkeypatch):
    m = _msg(chat_id=1, msg_id=700)
    result = _result(
        buttons=[BotButton(text="S01E01", row=0, col=0)],
        text="1 of 1",
        button_message=m,
    )
    adapter = FakeAdapter(load_more_result=result, select_result_result=result)

    monkeypatch.setattr("builtins.input", lambda prompt="": "q")

    with pytest.raises(UserQuit):
        await _resolve_media(adapter, result, debug=False)


@pytest.mark.asyncio
async def test_numeric_selection_after_multiple_load_more_pages(monkeypatch):
    """Simulate three pages (10 -> 20 -> 30 results out of 30) and confirm
    a late numeric selection (#25) reaches the correct accumulated item.
    """
    m = _msg(chat_id=2, msg_id=900)

    def page(n_results: int, has_more: bool):
        buttons = [BotButton(text=f"Item {i}", row=i, col=0) for i in range(n_results)]
        if has_more:
            buttons.append(BotButton(text="Load more", row=n_results, col=0))
        return _result(buttons, text=f"{n_results} of 30", button_message=m)

    page1 = page(10, has_more=True)
    page2 = page(20, has_more=True)
    page3 = page(30, has_more=False)

    final_media = MediaInfo(
        message_id=1, chat_id=2, document=object(), mime="video/mp4", name="Item24.mp4", size=1
    )
    final_result = BotResult(messages=[], text="", buttons=[], media=[final_media], _button_message=None)

    class MultiPageAdapter(BotAdapter):
        def __init__(self):
            super().__init__(client=None, bot_username="@fakebot")
            self._pages = [page2, page3]
            self.selected_option: ResultOption | None = None

        async def load_more(self, option):
            return self._pages.pop(0)

        async def select_result(self, option):
            self.selected_option = option
            return final_result

    adapter = MultiPageAdapter()
    responses = iter(["n", "n", "25"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(responses))

    media = await _resolve_media(adapter, page1, debug=False)

    assert media is final_media
    # "Item 24" is the 25th item (0-indexed name, 1-indexed selection).
    assert adapter.selected_option.button.text == "Item 24"


# --------------------------------------------------------------------------
# Regression test: real @weeceebot search-results burst. Unlike every case
# above, the FIRST page here already contains playable media (the video
# messages) *and* a separate non-media message with a LOAD_MORE button, in
# the very same burst -- exactly what @weeceebot sends for "mr robot".
# Before the fix, cli._resolve_media checked `result.has_media` before ever
# calling classify_buttons(), so this LOAD_MORE button was silently
# dropped and "[n] Load more" never appeared.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_weeceebot_media_and_load_more_in_same_burst(monkeypatch):
    load_more_msg = _msg(chat_id=1, msg_id=1010)

    def video(i):
        return MediaInfo(
            message_id=100 + i, chat_id=1, document=object(),
            mime="video/mp4", name=f"Mr.Robot S04E{i:02d}.mp4", size=1000,
        )

    page1_media = [video(i) for i in range(1, 11)]  # 10 results, as reported
    page1 = BotResult(
        messages=[],
        text="عرض 10 من 46 نتيجة 🔍",
        buttons=[BotButton(text="⬇️ تحميل المزيد", row=0, col=0)],
        media=page1_media,
        _button_message=load_more_msg,
    )

    page2_media = page1_media + [video(i) for i in range(11, 21)]  # +10, no dupes
    page2 = BotResult(
        messages=[],
        text="عرض 20 من 46 نتيجة 🔍",
        buttons=[BotButton(text="⬇️ تحميل المزيد", row=0, col=0)],
        media=page2_media,
        _button_message=load_more_msg,
    )

    adapter = FakeAdapter(load_more_result=page2, select_result_result=page2)

    responses = iter(["n", "15"])  # load more, then pick item #15
    monkeypatch.setattr("builtins.input", lambda prompt="": next(responses))

    media = await _resolve_media(adapter, page1, debug=False)

    # The [n] Load more path must have actually been offered and clicked --
    # this is the crux of the bug: it used to never be reachable at all.
    assert adapter.load_more_calls == 1
    # Item #15 in the accumulated, de-duplicated 20-item list.
    assert media.name == "Mr.Robot S04E15.mp4"


@pytest.mark.asyncio
async def test_weeceebot_media_without_load_more_still_selects_directly(monkeypatch):
    """Sanity check: when there is genuinely no further page (no LOAD_MORE
    button at all), media-only results must still resolve without ever
    prompting for pagination -- the original, simpler behavior."""
    video = MediaInfo(
        message_id=1, chat_id=1, document=object(), mime="video/mp4", name="Only.mp4", size=1
    )
    result = BotResult(messages=[], text="", buttons=[], media=[video], _button_message=None)
    adapter = FakeAdapter(load_more_result=result, select_result_result=result)

    media = await _resolve_media(adapter, result, debug=False)

    assert media is video  # single item: returned with no prompt at all


# --------------------------------------------------------------------------
# 10: existing default @weeceebot behavior stays intact (single page, no
# load-more button at all -- must not require pagination machinery).
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_weeceebot_single_page_still_works(monkeypatch):
    m = _msg(chat_id=1, msg_id=1)
    result = _result(
        buttons=[
            BotButton(text="Movie 1", row=0, col=0),
            BotButton(text="Movie 2", row=1, col=0),
        ],
        text="",
        button_message=m,
    )
    final_media = MediaInfo(
        message_id=2, chat_id=1, document=object(), mime="video/mp4", name="Movie1.mp4", size=1
    )
    final_result = BotResult(messages=[], text="", buttons=[], media=[final_media], _button_message=None)

    adapter = FakeAdapter(load_more_result=result, select_result_result=final_result)
    monkeypatch.setattr("builtins.input", lambda prompt="": "1")

    media = await _resolve_media(adapter, result, debug=False)
    assert media is final_media
    assert adapter.selected_option.button.text == "Movie 1"


# --------------------------------------------------------------------------
# Button handling must not depend on Telethon's raw TL button classes
# (they were renamed in newer Telethon releases)
# --------------------------------------------------------------------------


def _fake_message_button(text, url=None, data=None):
    # Only the public MessageButton surface: .text / .url / .data
    return SimpleNamespace(text=text, url=url, data=data, button=object())


def test_extract_buttons_uses_url_and_data_properties():
    msg = SimpleNamespace(
        buttons=[[_fake_message_button("join", url="https://t.me/x"),
                  _fake_message_button("more", data=b"load_more")]]
    )
    link, cb = BotAdapter._extract_buttons(msg)
    assert (link.is_url, link.url, link.selectable) == (True, "https://t.me/x", False)
    assert (cb.is_url, cb.data, cb.selectable) == (False, b"load_more", True)


def test_is_useful_ignores_url_only_buttons():
    only_links = SimpleNamespace(media=None, buttons=[[_fake_message_button("ad", url="https://x")]])
    with_callback = SimpleNamespace(
        media=None, buttons=[[_fake_message_button("ad", url="https://x"), _fake_message_button("go", data=b"1")]]
    )
    assert BotAdapter._is_useful([only_links]) is False
    assert BotAdapter._is_useful([with_callback]) is True
