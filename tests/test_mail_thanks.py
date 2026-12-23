import asyncio
import os
import sys
from types import SimpleNamespace as Obj

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui.mail_cards import MailCards  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail_plan import plain_thanks  # noqa: E402


def talk(*later, ours="Hey! Your post is back up! <https://www.reddit.com/comments/abc/?x=1>"):
    turns = [dict(mod=False, text="Why was my post removed?"), dict(mod=True, text=ours)]
    return dict(messages=turns + [dict(mod=False, text=x) for x in later], lastMemberId="new", canReply=True, revision="a/b/new")


@pytest.mark.parametrize("text", [
    "Thank you!", "tyvm", "ty", "thanks!", "Thanks a lot!", "ok thanks", "appreciate it!", "Awesome, thx",
    "Yeah i don't get it, thanks for the help tho ‹3", "Much appreciated, happy new year",
    "Ahh. Thank you for clarifying! I’ll try to be more cautious about phrasing from now on.",
    "Yeah it didn't explained the reason so that's why i contacted the mods. Thanks btw :)",
])
def test_plain_thanks_ends_the_conversation(text):
    # The last one explains why they wrote, so a person still reads it.
    assert plain_thanks(talk(text)) is ("why" not in text)


@pytest.mark.parametrize("text", [
    "Thanks, but it's still removed", "Thank you! Can you approve this one too?", "Thanks for nothing",
    "ok", "I call this bullshit", "Thanks. My other post also got removed", "thanks https://redd.it/abc",
    "Thanks for the ban, enjoy your power trip", "Thanks for deleting my post", "Thanks for the help. " + "More story. " * 20,
    "Thanks, please unban me",
])
def test_anything_open_stays_open(text):
    assert not plain_thanks(talk(text))


def test_thanks_needs_our_answer_first():
    assert not plain_thanks(dict(messages=[dict(mod=False, text="Thanks in advance!")]))
    assert not plain_thanks(talk("Thanks!", ours="What happens when you try to post?"))
    assert not plain_thanks(dict(talk("Thanks!"), privateUpdate=True))


def test_only_a_confirmed_archive_counts():
    calls = []

    async def resolve(cid, revision, **kw):
        calls.append((cid, revision, kw))
        return dict(closed=len(calls) == 1)
    cards, runtime, guild = object.__new__(MailCards), Obj(reddit=Obj(resolve_mail=resolve)), Obj(owner_id=1)

    async def run():
        assert await cards.close_thanks(runtime, guild, "abc", "new", talk("ty!"))
        assert not await cards.close_thanks(runtime, guild, "abc", "new", talk("ty!"))
        assert not await cards.close_thanks(runtime, guild, "abc", "old", talk("ty!"))
        assert not await cards.close_thanks(runtime, guild, "abc", "new", talk("ty, one more thing?"))
    asyncio.run(run())
    assert calls == [("abc", "a/b/new", dict(close=True, body=None, post=None))] * 2
