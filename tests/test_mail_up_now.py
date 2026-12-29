import asyncio
import os
import sys
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import discord
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.acting import acting_discord_user, pressed as press_button  # noqa: E402
from reddit_mod_from_discord.discord_ui import mail_cards, mail_format  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail_plan import UP_NOW  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail_recent import plan  # noqa: E402

REPLY = "Hey! Your post is up now! It only got held for a quick check, sorry about that. https://redd.it/bow"


def test_the_fixed_replies_are_recognized():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 26, tzinfo=timezone.utc)
    held = dict(id="t3_bow", title="My bow", held=now, up=now, wrote=now, gone=False, locked=False)
    assert UP_NOW.fullmatch(plan(held).draft)
    assert not UP_NOW.fullmatch(plan(dict(held, locked=True)).draft)
    assert not UP_NOW.fullmatch(plan(dict(held, gone=True)).draft)


def send(monkeypatch, *, reply=REPLY, sure=.97, state=None, times=1, **changes):
    thread = dict(dict(member="archer", canReply=True, archived=False, revision="s/1/e", lastMemberId="e", subject="My post",
                       messages=[dict(mod=False, text="Why was my bow post held?")]), **changes)
    row = dict(answered=0, duplicate_of=None, revision="s/1/e", event="e", suggestion=reply, decision="close/x")
    cards = mail_cards.MailCards(Obj(store=Obj(mail_card=AsyncMock(return_value=row))))
    cards.apply_decision = AsyncMock(return_value=None)
    monkeypatch.setattr(mail_cards, "settled_by", AsyncMock(return_value=sure))
    reddit = Obj(open_mail=AsyncMock(return_value=thread), review_state=AsyncMock(return_value=dict(dict(author="Archer"), **(state or {}))))
    for _ in range(times):
        asyncio.run(cards.send_up_now(Obj(setup_id="example", reddit=reddit), Obj(owner_id=7), "mail"))
    return cards.apply_decision.await_count


def test_tells_them_once_without_a_press(monkeypatch):
    assert send(monkeypatch, times=3) == 1


@pytest.mark.parametrize("changes", [
    dict(sure=.6), dict(state=dict(removed_by_category="reddit")), dict(state=dict(removed=True)), dict(state=dict(author="someone")),
    dict(state=dict(locked=True)), dict(reply="Hey! We removed it under Rule 3. https://redd.it/bow"),
    dict(reply=REPLY + " Thanks for the bow!"), dict(lastMemberId="later"), dict(archived=True), dict(canReply=False),
    dict(appealInfo=dict(banned=True)), dict(messages=[dict(mod=True, text="Hi"), dict(mod=False, text="And now?")]),
])
def test_anything_else_waits_for_a_moderator(monkeypatch, changes):
    assert send(monkeypatch, **changes) == 0


@pytest.mark.parametrize("pressed", [True, False])
def test_only_a_moderator_who_pressed_gets_credit(monkeypatch, pressed):
    """The archer's reply went out by itself, so it can't be signed with the server owner's name."""
    class Inbox(discord.TextChannel):
        def __init__(self):
            pass

        def get_partial_message(self, _):
            return Obj()

    thread = dict(id="mail", member="archer", canReply=True, archived=False, revision="s/1/e", lastMemberId="e", subject="My post",
                  messages=[dict(mod=False, text="Why was my bow post held?")])
    row = dict(answered=0, duplicate_of=None, revision="s/1/e", event="e", suggestion=REPLY, decision="close/x", card=5, closed=None)
    store = Obj(mail_card=AsyncMock(return_value=row), mail_topic=AsyncMock(return_value=True), mark_mail_answered=AsyncMock())
    cards = mail_cards.MailCards(Obj(store=store, user=Obj(id=1)))
    render = AsyncMock()
    monkeypatch.setattr(mail_cards.topics, "render", render)
    monkeypatch.setattr(mail_cards, "private_inbox", AsyncMock(return_value=True))
    monkeypatch.setattr(mail_cards, "receipt", lambda *a, **k: None)
    monkeypatch.setattr(mail_cards, "settled_by", AsyncMock(return_value=.97))
    monkeypatch.setattr(cards, "receipt_view", lambda *a, **k: None)
    runtime = Obj(setup_id="example", settings=Obj(discord_mail_channel_id=3, reddit_subreddit="bows", reddit_mod_accounts={7: "fletcher"}),
                  reddit=Obj(open_mail=AsyncMock(return_value=thread), review_state=AsyncMock(return_value=dict(author="archer"))))
    guild = Obj(owner_id=7, id=2, get_channel=lambda _: Inbox())

    async def apply(*_):
        await cards.render_receipt(runtime, guild, "mail", "e", "Replied · Closed", thread, REPLY)
    cards.apply_decision = apply

    async def press():
        acting_discord_user.set(7)
        press_button(Obj(user=Obj(id=7), data=dict(custom_id="explain"), message=None))
        await apply()
    asyncio.run(press() if pressed else cards.send_up_now(runtime, guild, "mail"))
    speaker = mail_format.speaker(dict(mod=True, moderator=render.await_args.kwargs["actor"]))
    assert speaker == ("Mod · u/fletcher" if pressed else "Mod bot · Automatic reply")
