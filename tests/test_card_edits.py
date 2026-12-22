"""A decision is saved before the card is redrawn, and a refused redraw is tried again."""
import asyncio
import os
import sys
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import discord

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.bot import RedditModBot  # noqa: E402
from reddit_mod_from_discord.discord_ui import card_edits  # noqa: E402
from reddit_mod_from_discord.discord_ui import report_view as rv  # noqa: E402
from reddit_mod_from_discord.models import ReportViewPayload  # noqa: E402
from reddit_mod_from_discord.store import BotStore, ViewRecord  # noqa: E402

BUSY = discord.HTTPException(Obj(status=429, reason="Too Many Requests"), dict(code=30046, message="Maximum number of edits"))


def card(**kw):
    return ReportViewPayload.from_dict(dict(dict(fullname="t3_a", kind="submission", subreddit="PathOfExile2", author="exile", created_utc=1000.0,
        title="My witch wants a raise", setup_id="pathofexile2"), **kw))


def press(edit, *, client=None, message=7):
    return Obj(message=Obj(id=message), is_expired=lambda: False, edit_original_response=edit, client=client,
               response=Obj(type=discord.InteractionResponseType.deferred_message_update))


async def setup(tmp_path, monkeypatch, payload):
    monkeypatch.setattr(card_edits, "_RETRY_S", 0)
    monkeypatch.setattr(rv, "EDITS", card_edits.CardEdits())
    monkeypatch.setattr(rv, "build_report_message", lambda p: ([], None))
    store = BotStore(str(tmp_path / "cards.db"))
    await store.connect()
    view = rv.ReportView(payload, store, None, {1})
    return store, view, rv.MessageRef(7, 2, 3)


def test_a_press_updates_its_own_card(tmp_path, monkeypatch):
    async def go():
        store, view, ref = await setup(tmp_path, monkeypatch, card(handled=True))
        edit, client = AsyncMock(), Obj(get_channel=AsyncMock(side_effect=AssertionError("channel edit")))
        assert await view._apply_message_update(press(edit, client=client), ref)
        edit.assert_awaited_once()
        saved = (await store.get_view(7)).payload
        assert saved["handled"] and not saved["undrawn"]
        await store.close()
    asyncio.run(go())


def test_a_refused_edit_keeps_the_decision_and_redraws_later(tmp_path, monkeypatch):
    async def go():
        store, view, ref = await setup(tmp_path, monkeypatch, card(handled=True))
        channel_edit = AsyncMock(side_effect=[BUSY, BUSY, None])
        client = Obj(get_channel=lambda _: Obj(get_partial_message=lambda _: Obj(edit=channel_edit)))
        assert await view._apply_message_update(press(AsyncMock(side_effect=BUSY), client=client), ref)
        saved = (await store.get_view(7)).payload
        assert saved["handled"] and saved["undrawn"]
        await rv.EDITS._task
        assert channel_edit.await_count == 3
        assert not (await store.get_view(7)).payload["undrawn"]
        await store.close()
    asyncio.run(go())


def test_a_press_on_another_message_never_replaces_it():
    edit = AsyncMock()
    assert not asyncio.run(card_edits.through_press(press(edit, message=8), 7, content="x"))
    edit.assert_not_awaited()


def test_routine_refreshes_wait_for_moderators(monkeypatch):
    async def go():
        monkeypatch.setattr(card_edits, "_RETRY_S", 0)
        edits, order = card_edits.CardEdits(), []

        async def draw():
            await asyncio.sleep(0)
            order.append("moderator")
            return True

        async def routine():
            order.append("routine")
        edits.later(1, draw)
        await edits.background(routine)
        assert order == ["moderator", "routine"]
    asyncio.run(go())


def test_new_vote_counts_alone_do_not_edit_an_old_card():
    old, new = (discord.utils.time_snowflake(discord.utils.utcnow() - discord.utils.datetime.timedelta(minutes=m)) for m in (90, 5))
    def only(message_id, **kw):
        return RedditModBot._only_counts_changed(ViewRecord(message_id, 1, 1, card(score=3).to_dict(), 0), card(**kw))
    assert only(old, score=9, num_comments=4)
    assert not only(new, score=9)
    assert not only(old, score=9, locked=True)
    assert not only(old, score=900)


def test_modmail_about_a_handled_post_is_refreshed():
    from reddit_mod_from_discord.discord_ui.mail_cards import MailCards

    async def go():
        rt = Obj(setup_id="pathofexile2", settings=Obj(discord_mail_channel_id=5, reddit_subreddit="PathOfExile2"),
                 reddit=Obj(fetch_recent_modlog_entries=AsyncMock(return_value=[])))
        rows = [dict(cid="mine", answered=0, revision="2026/1/x/t3_a:filtered:1"), dict(cid="other", answered=0, revision="2026/1/y/t3_ab:filtered:1"),
                dict(cid="done", answered=1, revision="2026/1/z/t3_a:filtered:1")]
        bot = Obj(get_guild=lambda _: Obj(), _get_runtimes_for_guild=lambda _: [rt],
                  store=Obj(tracked_mail=AsyncMock(return_value=rows), save_modlog_entries=AsyncMock()))
        mail = MailCards(bot)
        mail.refresh = AsyncMock()
        await mail.post_decided("pathofexile2", "t3_a", 1)
        assert [c.args[2] for c in mail.refresh.await_args_list] == ["mine"]
    asyncio.run(go())


def test_the_moderator_who_pressed_the_button_is_credited():
    t = "2026-12-22 18:50 UTC - "
    hold = t + "u/AutoModerator: removelink [modlog] ([Review] Short question)"
    mine, echo = t + "Multiplicity: sent the removal notice · Rule 8a", t + "u/pathofexile-modqueue: removelink [modlog] (remove)"
    def shown(*log):
        return rv.build_report_embed(card(handled=True, action_log=list(log))).description.split("\n")[1]
    assert shown(hold, mine, echo).endswith("Multiplicity: removed · Rule 8a")
    assert shown(hold, echo, mine).endswith("Multiplicity: removed · Rule 8a")
    assert shown(t + "Multiplicity: approved + ignored reports", t + "u/pathofexile-modqueue: approvelink [modlog] (unspam)",
                 "2026-12-22 18:51 UTC - Marked Handled: approvelink on Reddit").endswith("Multiplicity: approved")
    # Somebody else's later decision, or one made only on Reddit, keeps its own name.
    assert "u/SomeMod: approved" in shown(mine, echo, "2026-12-22 18:52 UTC - u/SomeMod: approvelink [modlog]")
    assert "u/SomeMod: removed" in shown(hold, t + "u/SomeMod: removelink [modlog] (remove)")
    assert "modqueue: removed" in shown(hold, mine + "  (FAILED)", echo)
    log = [hold, mine, echo]
    assert rv.credited_log(log) == [hold, mine] and len(log) == 3


def test_an_approval_from_modmail_is_credited_on_the_card(tmp_path):
    async def go():
        store = BotStore(str(tmp_path / "cards.db"))
        await store.connect()
        await store.save_view(ViewRecord(7, 2, 3, card().to_dict(), 0))
        store.get_alert_message = AsyncMock(return_value=(2, 7, False))
        await store.note_post_action("pathofexile2", "t3_a", "Exile", "approved from modmail")
        assert (await store.get_view(7)).payload["action_log"][-1].endswith("Exile: approved from modmail")
        await store.close()
    asyncio.run(go())
