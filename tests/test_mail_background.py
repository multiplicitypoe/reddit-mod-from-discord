"""Members complain about a removal and link only somebody else's post."""
import asyncio
import os
import sys
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import mail_advice, mail_cards, mail_sources  # noqa: E402
from reddit_mod_from_discord.models import ReportViewPayload  # noqa: E402
from reddit_mod_from_discord.store import BotStore, ViewRecord  # noqa: E402

TEXT = "So my post gets deleted? https://www.reddit.com/r/pathofexile/comments/abc12/ But this one was fine? Double standards?"
WROTE = 1798000000.0


def mail(text=TEXT, **kw):
    return dict(dict(id="x", subject="Double standards", member="exile", canReply=True, single=True, revision="1/1/m", context=[], sources=[],
                     community="pathofexile2", messages=[dict(mod=False, date="2026-12-23T04:26:40+00:00", text=text)]), **kw)


async def store_with(tmp_path, *cards):
    store = BotStore(str(tmp_path / "cards.db"))
    await store.connect()
    for i, (at, kw) in enumerate(cards, 1):
        data = dict(dict(fullname=f"t3_p{i}", kind="submission", subreddit="PathOfExile2", author="Exile", title=f"Locked out, my hideout llama is alone {i}",
                         snippet="Account locked", setup_id="pathofexile2", created_utc=at, handled=True, removed=True,
                         action_log=["2026-12-23 04:08 UTC - Multiplicity: sent the removal notice · Rule 1d"]), **kw)
        await store.save_view(ViewRecord(i, 2, 3, ReportViewPayload.from_dict(data).to_dict(), at))
    return store


def runtime(name, author="Exile", **state):
    item = dict(dict(title="Locked", author=author, removed=True, body="Account locked", created_utc=1706076960.0), **state)
    return Obj(setup_id=name.lower(), settings=Obj(reddit_subreddit=name), reddit=Obj(review_state=AsyncMock(return_value=item)))


def run(tmp_path, thread, *cards, **state):
    async def go():
        store = await store_with(tmp_path, *cards)
        rt, other = runtime("PathOfExile2", **state), runtime("pathofexile", "someone", removed=False, title="Banned, please contact support")
        await mail_sources.background(rt, store, thread, lambda: [rt, other])
        await store.close()
        return thread
    return asyncio.run(go())


def test_their_removal_is_found_when_they_only_link_another_post(tmp_path):
    thread = run(tmp_path, mail(), (WROTE - 90000, {}), (WROTE - 3600, {}), (WROTE + 60, {}))
    own = thread["own_post"]
    assert own["id"] == "t3_p2" and own["rule"] == "1d" and own["when"] == "19 minutes before they wrote"
    assert (thread["compared"]["posted"], thread["compared"]["status"]) == ("January 2024", "up")
    assert not thread["context"] and not thread["sources"]
    facts = mail_advice.evidence(thread, [])
    assert facts["their_removed_post"]["rule"] == "1d" and facts["compared_post"]["community"] == "pathofexile"
    assert "Never ask which post it is" in mail_advice.instructions_for(facts)
    assert "uphold" in facts["allowed"]
    unsure = dict(grounded=.5, reply=.9, resolve=.9)
    plan = mail_advice.choose(thread, dict(action="uphold", why="It fits the rule.", reply="Rule 1d covers it."), unsure)
    assert "removed it under Rule 1d, 19 minutes before they wrote" in plan.why and not plan.draft
    embed = mail_cards.inbox_embed("PathOfExile2", thread, None, mail_advice.Plan("Fits."))[0]
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Their removed post"].endswith("Removed under Rule 1d, 19 minutes before they wrote")
    assert "r/pathofexile · January 2024 · up" in fields["They compare it with"]


def test_nothing_is_guessed_when_it_does_not_fit(tmp_path):
    recent = (WROTE - 3600, {})
    for i, thread in enumerate((mail("How do I get flair on my post?"), mail(context=[dict(id="t3_q", linked=True, status="removed")]), mail(member="other"))):
        (tmp_path / str(i)).mkdir()
        assert "own_post" not in run(tmp_path / str(i), thread, recent)
    (tmp_path / "up").mkdir()
    assert "own_post" not in run(tmp_path / "up", mail(), recent, removed=False)
    (tmp_path / "old").mkdir()
    assert "own_post" not in run(tmp_path / "old", mail(), (WROTE - 5 * 86400, {}))
