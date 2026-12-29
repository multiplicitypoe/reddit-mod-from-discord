"""After a mistake, the log has to say who or what did it, and why."""
import asyncio
import json
import os
import sys
from functools import partial
from types import SimpleNamespace as Obj

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from reddit_mod_from_discord.acting import pressed  # noqa: E402
from reddit_mod_from_discord.bot import log_press  # noqa: E402
from reddit_mod_from_discord.devvit_client import DevvitApiError  # noqa: E402
from reddit_mod_from_discord.discord_ui import automatic  # noqa: E402
from reddit_mod_from_discord.store import BotStore  # noqa: E402
from test_automatic import post, setup  # noqa: E402
from test_devvit_client import run  # noqa: E402

PRESS = Obj(user=Obj(id=42), data=dict(custom_id="report:remove"), message=Obj(id=5))


def log(tmp_path, act, responses=None):
    """Runs `act(service)` against a real database and returns what was logged."""
    (tmp_path / "version").write_text("abc1234\n")

    async def go(service):
        store = BotStore(str(tmp_path / "bot.sqlite3"))
        await store.connect()
        service.log_action, service.finish_action = partial(store.log_action, setup="bows"), store.finish_action
        try:
            await act(service)
        except DevvitApiError:
            pass
        async with store._require_conn().execute("SELECT * FROM actions ORDER BY id") as cursor:
            rows = [dict(r) for r in await cursor.fetchall()]
        await store.close()
        return [dict(r, why=json.loads(r["why"]), sent=json.loads(r["sent"])) for r in rows]
    return run(go, responses or {}, dict(devvit_removal_messages=True))[0]


def test_an_automatic_removal_says_the_bot_did_it_and_why(tmp_path):
    async def act(service):
        runtime, store = setup()
        service.review_state, service.fetch_removal_reasons = runtime.reddit.review_state, runtime.reddit.fetch_removal_reasons
        runtime.reddit = service
        assert await automatic.handle(post(), runtime, store, actor=42)
    rows = log(tmp_path, act)
    assert [(r["op"], r["target"], r["actor"], r["outcome"]) for r in rows] == [("remove", "t3_bow", "bot", "ok"), ("reply", "t3_bow", "bot", "ok")]
    assert rows[0]["why"]["rule"] == "8a" and rows[0]["why"]["advice"]["why"] == "A bow question."
    assert "Questions Thread" in rows[1]["sent"]["body"] and rows[0]["version"] == "abc1234"


def test_a_press_names_the_moderator_and_the_button(tmp_path):
    async def act(service):
        pressed(PRESS)
        await service.approve_item("t3_bow")
    row, = log(tmp_path, act)
    assert row["actor"] == "u/Erin_Example" and row["why"]["button"] == "report:remove" and row["why"]["card"] == 5


def test_nobody_gets_credit_when_the_cause_is_missing(tmp_path):
    row, = log(tmp_path, lambda service: service.approve_item("t3_bow"))
    assert row["actor"] == "bot" and row["why"]["rule"] == "not recorded"


def test_a_failed_action_keeps_its_error(tmp_path):
    row, = log(tmp_path, lambda service: service.set_lock("t3_bow", True), dict(lock=(403, {"error": "no"})))
    assert row["outcome"].startswith("DevvitApiError") and "403" in row["outcome"]


@pytest.mark.parametrize("press", [True, False])
def test_a_moderators_own_words_are_not_copied(tmp_path, press):
    async def act(service):
        if press:
            pressed(PRESS)
        await service.resolve_mail("mail", "s/1/e", close=True, body="Your bow is fine.")
    row, = log(tmp_path, act, dict(mailResolve=(200, dict(sent=True, closed=True))))
    assert row["sent"]["body"] == ("17 characters" if press else "Your bow is fine.")
    assert json.loads(row["outcome"]) == dict(sent=True, closed=True) and row["target"] == "mail"


def test_logging_never_stops_an_action():
    async def act(service):
        async def broken(**_):
            raise OSError("disk full")
        service.log_action = broken
        await service.approve_item("t3_bow")
        return True
    assert run(act, {})[0] is True


def test_every_press_is_kept_even_when_nothing_changes_on_reddit(tmp_path):
    async def act():
        store = BotStore(str(tmp_path / "bot.sqlite3"))
        await store.connect()
        runtime = Obj(settings=Obj(reddit_mod_accounts={42: "Erin_Example"}))
        await log_press(Obj(store=store, _get_runtimes_for_guild=lambda _: [runtime]), Obj(**vars(PRESS), channel_id=9, guild_id=1))
        async with store._require_conn().execute("SELECT * FROM actions") as cursor:
            row = dict(await cursor.fetchone())
        await store.close()
        return row
    row = asyncio.run(act())
    assert (row["op"], row["target"], row["actor"], row["outcome"]) == ("press", "5", "u/Erin_Example", "ok")
    assert json.loads(row["why"])["button"] == "report:remove" and json.loads(row["why"])["channel"] == 9
