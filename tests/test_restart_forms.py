"""A form that was open while the bot restarted still sends what the moderator wrote, once."""
import asyncio
import os
import sys
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import discord

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.bot import RedditModBot  # noqa: E402
from reddit_mod_from_discord.discord_ui import report_view as rv  # noqa: E402
from reddit_mod_from_discord.models import ReportViewPayload  # noqa: E402
from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet  # noqa: E402

REASONS = RemovalReasonSet("toolbox_wiki", "", "", [RemovalReason("8a", "Short questions", "Ask in the thread", True, True)])


def submit(*, text="Hey! Nobody knows if your boots are rare.", handled=False, kind=None, removed_by="automod_filtered"):
    async def run():
        p = ReportViewPayload.from_dict(dict(fullname="t3_a", kind="submission", subreddit="PathOfExile2", author="exile", title="How rare are my boots?",
                                             setup_id="pathofexile2", removed=True, removed_by_category="automod_filtered", permalink="https://www.reddit.com/a"))
        ref, reddit, store = rv.MessageRef(123, 456, 789), AsyncMock(), AsyncMock()
        reddit.fetch_removal_reasons.return_value = REASONS
        before = rv.RemovalMessageModal(rv.ReportView(p, store, reddit, {1}), ref, template=(REASONS, REASONS.reasons[0]))
        key = before.custom_id
        rv._open_menus.pop(key)
        saved = dict(p.to_dict(), handled=handled, removed_by_category=removed_by)
        store.get_view.return_value = Obj(payload=saved, guild_id=789, channel_id=456)
        bot = Obj(settings=Obj(demo_mode=False), store=store, _runtimes=dict(pathofexile2=Obj(
            guild_id=789, settings=Obj(discord_mod_channel_id=456), allowed_role_ids={1}, reddit=reddit)))
        user = Mock(spec=discord.Member, id=5, roles=[Obj(id=1)])
        user.guild_permissions = discord.Permissions.none()
        done = []
        rows = [dict(type=1, components=[dict(type=4, custom_id=c.custom_id, value=text if c.custom_id == "notice_body" else "")]) for c in before.children]
        i = Obj(type=discord.InteractionType.modal_submit, data=dict(custom_id=key, components=rows), user=user, guild_id=789, channel_id=456,
                response=Obj(defer=AsyncMock(side_effect=lambda **k: done.append(k)), is_done=lambda: bool(done)),
                followup=AsyncMock(), edit_original_response=AsyncMock(), client=None)
        finished = AsyncMock()
        rv.ReportView.reserve_notice, keep = AsyncMock(return_value=True), rv.ReportView.reserve_notice
        rv.ReportView.complete_modal_action, keep2 = finished, rv.ReportView.complete_modal_action
        try:
            await RedditModBot.on_interaction(bot, i)
        finally:
            rv.ReportView.reserve_notice, rv.ReportView.complete_modal_action = keep, keep2
        # The card is this interaction's own message, so text must never be written over it.
        i.edit_original_response.assert_not_awaited()
        assert done == [{}]
        return reddit.send_removal_message, finished, i.followup.send
    return asyncio.run(run())


def test_the_notice_is_sent_with_the_typed_text():
    sent, finished, said = submit()
    assert "Nobody knows if your boots are rare" in sent.await_args.kwargs["message_body"]
    assert finished.await_args.args[2] == "sent the removal notice · Rule 8a"
    said.assert_not_awaited()


def test_nothing_is_sent_when_the_card_changed():
    for case, words in ((dict(handled=True), "already handled"), (dict(removed_by="moderator"), "Nothing was sent")):
        sent, finished, said = submit(**case)
        sent.assert_not_awaited()
        finished.assert_not_awaited()
        assert words in said.await_args.args[0]


def test_cards_are_ready_before_the_bot_connects():
    order = []
    bot = Obj(store=Obj(connect=AsyncMock(side_effect=lambda: order.append("store"))), _ensure_runtimes=lambda: order.append("runtimes"),
              add_view=lambda v: None, mail_cards=Obj(view=lambda register: None), _restore_views=AsyncMock(side_effect=lambda: order.append("cards")))
    asyncio.run(RedditModBot.setup_hook(bot))
    assert order == ["store", "runtimes", "cards"]
