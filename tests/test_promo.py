"""Ads / upgrade / payment buttons and link-card answers (seen with @wecmbot)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import tg_mpv.cli as cli
from tg_mpv.bot import BotAdapter, BotButton, BotResult, ResultOption, is_promo_button, link_cards


@pytest.mark.parametrize("text", [
    "⭐ تصفح أسرع بدون إعلانات مع VIP",
    "اشتراك شهري (1 شهر) – ⭐ 50 نجمة",
    "اشتراك 3 أشهر – ⭐ 120 نجمة",
    "اشتراك مدى الحياة – 👑 300 نجمة",
    "❌ إغلاق",
    "Close",
    "Upgrade to VIP",
    "Subscribe now",
    "Buy now",
    "50 stars",
])
def test_promo_and_dismiss_buttons_are_recognised(text):
    assert is_promo_button(text)


@pytest.mark.parametrize("text", [
    "Star Wars", "Upgrade (2018)", "Pay It Forward", "Premium Rush", "Naruto Shippuden",
    "1080p", "[1] Mr.Robot S04E13", "ناروتو", "نجوم الظهر", "Page 2 ▶", "Next",
])
def test_real_results_are_never_hidden(text):
    assert not is_promo_button(text)


def _msg(buttons=(), text="", entities=()):
    rows = [[SimpleNamespace(text=t, url=None, data=b"x") for t in buttons]] if buttons else None
    return SimpleNamespace(
        id=1, chat_id=5, media=None, message=text, buttons=rows,
        get_entities_text=lambda: [(SimpleNamespace(url=u), "click") for u in entities],
    )


def test_classify_buttons_skips_vip_and_close():
    msg = _msg(["Naruto 1080p", "تصفح أسرع بدون إعلانات مع VIP", "❌ إغلاق", "Naruto 720p"])
    adapter = BotAdapter.__new__(BotAdapter)
    adapter.profile = {}
    result = BotAdapter._build_result([msg])
    options, more = adapter.classify_buttons(result)
    assert [o.button.text for o in options] == ["Naruto 1080p", "Naruto 720p"]


def test_only_promo_buttons_leaves_nothing_to_select():
    msg = _msg(["تصفح أسرع بدون إعلانات مع VIP"])
    adapter = BotAdapter.__new__(BotAdapter)
    adapter.profile = {}
    options, more = adapter.classify_buttons(BotAdapter._build_result([msg]))
    assert options == [] and more is None


def test_link_cards_collects_unique_links_with_titles():
    a = _msg(text="انمي ناروتو\nالقصة ...", entities=["https://t.me/somebot?start=abc"])
    b = _msg(text="Naruto\nx", entities=["https://t.me/somebot?start=abc", "https://t.me/c/1/2"])
    assert link_cards([a, b]) == [
        ("انمي ناروتو", "https://t.me/somebot?start=abc"),
        ("Naruto", "https://t.me/c/1/2"),
    ]


def test_link_cards_tolerates_messages_without_entities_api():
    assert link_cards([SimpleNamespace(media=None, message="x")]) == []


def test_no_video_message_explains_links_and_hidden_buttons():
    a = _msg(text="Naruto\nstory", entities=["https://t.me/c/9/9"])
    v = _msg(["اشتراك شهري (1 شهر) – ⭐ 50 نجمة"])
    result = BotAdapter._build_result([a, v])
    text = cli._no_video_message(result)
    assert "1 link(s) instead of video files" in text and "https://t.me/c/9/9" in text
    assert "1 subscription/ad/close button(s)" in text and "--debug" in text


async def test_resolve_raises_no_results_when_only_vip_button(monkeypatch):
    from tg_mpv.bot import NoResultsError

    result = BotAdapter._build_result([_msg(["تصفح أسرع بدون إعلانات مع VIP"])])
    adapter = BotAdapter.__new__(BotAdapter)
    adapter.profile = {}
    with pytest.raises(NoResultsError) as exc:
        await cli._resolve_media_with_pool(adapter, result, debug=False)
    assert "No playable video" in str(exc.value)
