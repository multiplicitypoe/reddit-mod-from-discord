import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import mail_read  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail_plan import Plan  # noqa: E402

CAKE = dict(id="t3_cake", linked=True, status="removed", label="I baked a cake", path="/r/x/comments/cake/",
            excerpt="Flour, sugar and far too many eggs. " * 5)
FIRST = Plan("Look at the cake.")


def asked(**changes):
    return dict(dict(canReply=True, community="pathofexile2", subject="Why?", context=[CAKE], sources=[],
                     messages=[dict(mod=False, date="2026-12-23T10:00:00+00:00", text="Why did my cake go?")]), **changes)


@pytest.mark.parametrize("reply", [
    "We removed 6 of your comments this month, that is 6 removals.", "The next step is a short ban.",
    "It had five reports.", "Our bot took it down.", "That can lead to a ban."])
def test_never_drafts_numbers_or_ban_steps(reply):
    plan = mail_read.build(asked(), FIRST, dict(outcome="explain", why="It breaks the cake rule.", reply=reply))
    assert plan.draft is None and "It breaks the cake rule." in plan.why


def test_knows_when_the_other_copy_is_up():
    other = dict(CAKE, id="t3_cake2", status="approved", label="I baked another cake")
    plan = asyncio.run(mail_read.read(None, None, "pathofexile2", asked(sources=[other]), FIRST, []))
    assert "posted this twice" in plan.draft and plan.draft.endswith("https://redd.it/cake2")
    assert mail_read.extra_copy([CAKE, dict(other, excerpt="A long story about bread instead of cake. " * 4)]) is None


def test_only_steps_in_when_there_is_nothing_useful_to_send():
    assert mail_read.applies(asked(), FIRST)
    assert mail_read.applies(asked(), Plan("One post.", "Hey! Is this the post you mean? https://redd.it/cake"))
    assert not mail_read.applies(asked(), Plan("It’s up.", "Your cake is back!"))
    assert not mail_read.applies(asked(), Plan("They said thanks.", archive_first=True))
