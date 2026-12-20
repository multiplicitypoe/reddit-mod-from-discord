"""A closed alert should read as a record, and closing it should be reversible.

Marking an alert handled left every button in place, greyed out: two rows of
dead controls under a card nobody can act on. It was also a one way door, so a
mis-press meant the alert was gone from the queue with no way back.

A handled card now carries two things. A way to look at the item, and a way to
undo the close.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import discord  # noqa: E402

from reddit_mod_from_discord.discord_ui.report_view import ReportView  # noqa: E402
from reddit_mod_from_discord.models import ReportViewPayload  # noqa: E402


def payload(**kw):
    base = dict(
        fullname="t3_abc",
        kind="submission",
        subreddit="examplesub",
        author="someone",
        permalink="https://reddit.com/r/examplesub/comments/abc",
        link_url=None,
        media_url=None,
        thumbnail_url=None,
        title="A post",
        snippet="body",
        num_reports=3,
        created_utc=0.0,
        num_comments=0,
        locked=False,
        reports_ignored=False,
        removed=False,
        approved=False,
        user_reports=[],
        mod_reports=[],
    )
    base.update(kw)
    return ReportViewPayload(**base)


def view_for(**kw):
    # discord.py wants a running loop to build a View, so give it one.
    async def build():
        return ReportView(payload(**kw), store=None, reddit=None, allowed_role_ids=set())

    return asyncio.run(build())


def labels(view):
    return [getattr(c, "label", None) or type(c).__name__ for c in view.children]


def test_an_open_alert_keeps_its_full_toolset():
    shown = labels(view_for())
    assert "Approve" in shown
    assert "Remove + reason…" in shown
    assert not {"Spam","Lock","Remove"} & set(shown)
    menu=next(x for x in view_for().children if isinstance(x,discord.ui.Select))
    assert {"spam","silent","lock","reply","removal_reason"} <= {o.value for o in menu.options}
    assert "Mark Handled" in shown
    assert "Mark Unhandled" not in shown


def test_a_handled_alert_shows_only_a_link_and_a_way_back():
    view = view_for(handled=True)
    shown = labels(view)
    assert shown == ["Open on Reddit", "Mark Unhandled"], shown


def test_a_handled_alert_fits_on_one_row():
    view = view_for(handled=True)
    rows = {getattr(c, "row", None) for c in view.children}
    assert rows == {0}, f"handled card spread over rows {sorted(rows)}"


def test_nothing_on_a_handled_card_is_a_dead_control():
    for child in view_for(handled=True).children:
        assert not getattr(child, "disabled", False), f"{child} is disabled rather than gone"


def test_unmarking_restores_the_toolset():
    """The reverse of the collapse, in place, without rebuilding the message."""
    view = view_for(handled=True)
    view.payload.handled = False
    view._restore_actions()
    shown = labels(view)
    assert "Approve" in shown
    assert "Mark Handled" in shown
    assert "Mark Unhandled" not in shown
    assert "Open on Reddit" in shown


def test_collapsing_and_restoring_repeatedly_does_not_stack_duplicates():
    view = view_for()
    for _ in range(3):
        view.payload.handled = True
        view._collapse_to_handled()
        view.payload.handled = False
        view._restore_actions()
    shown = labels(view)
    assert len(shown) == len(set(shown)), f"duplicated controls: {shown}"


def test_held_post_still_has_actions_and_says_why():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    for category in ("automod_filtered", "reddit"):
        view = view_for(removed=True, removed_by_category=category)
        status = str(build_report_embed(view.payload).to_dict()["fields"])
        assert "needs review" in status and "removed" not in status
        assert "Approve" in labels(view)


def test_a_card_never_guesses_how_often_a_reason_was_used():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed

    def reasons(**kw):
        fields = build_report_embed(payload(**kw)).to_dict()["fields"]
        return next(f["name"] + f["value"] for f in fields if f["name"].startswith("Report reasons"))

    known = reasons(num_reports=4, user_reports=["Spam x3", "Rude x1"])
    assert "4" in known and "Spam x3" in known and "Rude x1" in known
    unknown = reasons(num_reports=4, user_reports=["Spam", "Rude"])
    assert "4" in unknown and "Spam" in unknown and "x1" not in unknown


def test_buttons_close_only_after_matching_decision_and_refresh():
    import time
    from unittest.mock import AsyncMock, Mock

    async def run(decision, state, failed=False):
        view = ReportView(payload(), store=None, reddit=None, allowed_role_ids=set())
        view.reddit = AsyncMock()
        view.reddit.refresh_state.return_value = {"reports_ignored": True, "removed": False, "approved": False, **state}
        view._apply_message_update = AsyncMock()
        view._log_action_timing = Mock()
        view._notify_failure = AsyncMock()
        action = AsyncMock(side_effect=RuntimeError() if failed else None)
        await view._finish_button_action(
            Mock(), Mock(), "test", action, decision=decision, total_start=time.monotonic()
        )
        return "Mark Unhandled" in labels(view) and view.payload.handled

    assert asyncio.run(run("approve", dict(approved=True)))
    assert asyncio.run(run("remove", dict(removed=True)))
    for category in ("automod_filtered", "reddit"):
        assert not asyncio.run(run("remove", dict(removed=True, removed_by_category=category)))
    assert not asyncio.run(run("approve", dict(removed=True)))
    assert not asyncio.run(run(None, dict(locked=True, approved=True)))
    assert not asyncio.run(run("approve", dict(approved=True), failed=True))


def test_poll_preserves_holds_and_retries_failed_edits():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.bot import RedditModBot

    async def run(category, saved=True, reopened=None, count=0, skip=False):
        bot = object.__new__(RedditModBot)
        bot.store = AsyncMock()
        bot.store.list_unhandled_alerts.return_value = [("t3_abc", 123, 456)]
        bot.store.get_view.return_value = SimpleNamespace(payload=dict(reopened_at=reopened))
        bot.store.list_modlog_entries.return_value = [
            "2026-08-20 13:30 UTC - u/AutoModerator: removelink [modlog] (threshold)"
        ]
        bot._edit_alert_message = AsyncMock(return_value=saved)
        runtime = SimpleNamespace(reddit=AsyncMock(), setup_id="example", refresh_cursor=0)
        runtime.reddit.refresh_state.return_value = dict(
            removed=True, removed_by_category=category, num_reports=count
        )
        await bot._refresh_unhandled_alerts(
            None, runtime, skip_fullnames={"t3_abc"} if skip else set()
        )
        if not skip:
            assert bot.store.list_modlog_entries.await_args.kwargs["after"] == reopened
            assert bot._edit_alert_message.await_args.kwargs["refreshed_state"]["removed_by_category"] == category
        return bot.store.mark_handled.await_count

    assert asyncio.run(run("moderator")) == 1
    for category in ("automod_filtered", "reddit", None, "unknown"):
        assert not asyncio.run(run(category))
    for options in [dict(saved=False), dict(reopened=1), dict(count=1), dict(skip=True)]:
        assert not asyncio.run(run("moderator", **options))


def test_failed_discord_edit_does_not_mark_the_report_handled():
    from unittest.mock import Mock, AsyncMock
    from types import SimpleNamespace

    async def run():
        store = AsyncMock()
        view = ReportView(payload(handled=True), store=store, reddit=None, allowed_role_ids=set())
        msg = AsyncMock()
        msg.edit.side_effect = discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "busy")
        view._fetch_message_for_ref = AsyncMock(return_value=msg)
        await view._apply_message_update(Mock(), SimpleNamespace(message_id=1, guild_id=2))
        store.mark_handled.assert_not_awaited()
        store.save_view.assert_not_awaited()

    asyncio.run(run())


def test_new_report_keeps_controls_until_a_new_decision(tmp_path, monkeypatch):
    """Exercise the cache, refresh, render and store together with fake transports."""
    import time
    from types import SimpleNamespace
    from unittest.mock import Mock, AsyncMock

    from reddit_mod_from_discord.bot import RedditModBot
    from reddit_mod_from_discord.models import ReportedItem
    from reddit_mod_from_discord.store import BotStore, ViewRecord
    from reddit_mod_from_discord.discord_ui import reddit_card
    from pathlib import Path

    fonts = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "clarity-city"
    for key, path in reddit_card._FONT_PATHS.items():
        monkeypatch.setitem(reddit_card._FONT_PATHS, key, str(fonts / Path(path).name))

    async def run():
        bot = object.__new__(RedditModBot)
        bot.settings = SimpleNamespace(demo_mode=False)
        bot.store = BotStore(str(tmp_path / "example.sqlite3"))
        await bot.store.connect()
        try:
            runtime = SimpleNamespace(
                setup_id="example", refresh_cursor=0, allowed_role_ids=set(), reddit=AsyncMock(),
                settings=SimpleNamespace(modlog_fetch_limit=50, modlog_max_age_days=7),
            )
            runtime.reddit.refresh_state.return_value = dict(
                removed=True, removed_by_category="automod_filtered", num_reports=5, locked=True
            )
            message = AsyncMock(guild=SimpleNamespace(id=1))
            channel = Mock(spec=discord.TextChannel)
            channel.fetch_message = AsyncMock(return_value=message)
            guild = Mock()
            guild.get_channel.return_value = channel
            p = payload(setup_id=runtime.setup_id)
            item = ReportedItem(**{key: getattr(p, key) for key in ReportedItem.__dataclass_fields__})
            await bot.store.should_alert(item, runtime.setup_id, 1)
            await bot.store.set_discord_message(p.fullname, runtime.setup_id, 2, 3)
            await bot.store.save_view(ViewRecord(3, 2, 1, p.to_dict(), time.time()))
            old = "2026-08-20 13:30 UTC - u/TestSubject1: approvelink [modlog] (unspam)"
            new = "2026-08-20 13:32 UTC - u/TestSubject2: approvelink [modlog] (unspam)"
            await bot.store.save_modlog_entries(runtime.setup_id, [(p.fullname, time.time()-60, old)])

            async def refresh():
                await bot._refresh_unhandled_alerts(guild, runtime, skip_fullnames=set())
                return await bot.store.get_alert_message(p.fullname, runtime.setup_id)

            assert await refresh() == (2, 3, False)
            record = await bot.store.get_view(3)
            assert old in record.payload["action_log"]
            assert record.payload["removed_by_category"] == "automod_filtered"
            assert not record.payload["handled"]
            assert "Approve" in labels(message.edit.await_args.kwargs["view"])
            await bot.store.save_modlog_entries(runtime.setup_id, [(p.fullname, time.time(), new)])
            guild.get_channel.return_value = None
            guild.fetch_channel = AsyncMock(side_effect=discord.HTTPException(
                SimpleNamespace(status=503, reason="Unavailable"), "busy"
            ))
            assert await refresh() == (2, 3, False)
            assert await bot.store.get_view(3) is not None
            guild.get_channel.return_value = channel
            assert await refresh() == (2, 3, True)
            record = await bot.store.get_view(3)
            assert record.payload["handled"] and record.payload["approved"]
            assert not record.payload["removed_by_category"]
            assert "Mark Unhandled" in labels(message.edit.await_args.kwargs["view"])
            runtime.reddit.refresh_state.assert_awaited_once()
        finally:
            await bot.store.close()

    asyncio.run(run())


def test_reason_menu_reopens_after_restart_without_replaying_selection():
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock, Mock
    from reddit_mod_from_discord.bot import RedditModBot
    from reddit_mod_from_discord.discord_ui.report_view import (
        MessageRef, RemovalReasonPickerView, RemovalMessageModal, _open_menus, expired_menu
    )
    from reddit_mod_from_discord.removal_reasons import RemovalReasonSet, RemovalReason

    async def run():
        p = payload(setup_id="example")
        ref = MessageRef(123,456,789)
        reasons = RemovalReasonSet("toolbox_wiki","","",[RemovalReason("1","Example","Example",True,True)])
        store=AsyncMock()
        store.get_view.return_value=Obj(payload=p.to_dict(),guild_id=789,channel_id=456)
        service=AsyncMock()
        service.fetch_removal_reasons.return_value=reasons
        runtime=Obj(guild_id=789,settings=Obj(discord_mod_channel_id=456),allowed_role_ids={1},reddit=service)
        bot=Obj(settings=Obj(demo_mode=False),store=store,_runtimes={"example":runtime})
        view=ReportView(p,store,service,{1})
        picker=RemovalReasonPickerView(report_view=view,message_ref=ref,reason_set=reasons,reasons=reasons.reasons)
        assert p.title in picker.build_embed().description
        modal=RemovalMessageModal(view,ref)
        assert len(set(c.custom_id for c in picker.children))==len(picker.children)
        user=Mock(spec=discord.Member)
        user.guild_permissions=discord.Permissions.none()
        user.roles=[Obj(id=1)]
        response=Obj(defer=AsyncMock(),is_done=lambda:False)
        for control in [picker.select, picker.next_button, modal]:
            i=Obj(data={"custom_id":control.custom_id},response=response,user=user,guild_id=789,channel_id=456,
                  edit_original_response=AsyncMock())
            assert expired_menu(i) is None
            _open_menus.pop(control.custom_id)
            assert expired_menu(i)==123
            await RedditModBot.on_interaction(bot,i)
            fresh=i.edit_original_response.await_args.kwargs['view']
            assert fresh.select and fresh.reasons == reasons.reasons
        user.roles=[]
        await RedditModBot.on_interaction(bot,i)
        assert "view" not in i.edit_original_response.await_args.kwargs
        user.roles=[Obj(id=1)]
        store.get_view.return_value.payload["handled"]=True
        await RedditModBot.on_interaction(bot,i)
        assert "already handled" in i.edit_original_response.await_args.kwargs["content"]
        service.send_removal_message.assert_not_awaited()
        service.remove_item.assert_not_awaited()
    asyncio.run(run())


def test_short_hold_shortcut_only_previews_the_matching_reason():
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet
    cfg = dict(review_reason="Review",removed_by_category="reddit",removed=True,title="How do I equip this?")
    assert "Remove · Rule 8a" in labels(view_for(**cfg))
    for patch in [dict(handled=True),dict(snippet='x'*300),dict(num_comments=10),dict(kind="comment"),dict(title="A short rant")]:
        assert "Remove · Rule 8a" not in labels(view_for(**{**cfg,**patch}))

    async def run():
        service = AsyncMock()
        view = ReportView(payload(**cfg),None,service,{42})
        view._ensure_mod = AsyncMock(return_value=True)
        i = Obj(message=Obj(id=45,channel=Obj(id=12)),guild=Obj(id=13),
                response=AsyncMock(),edit_original_response=AsyncMock())
        r = RemovalReason("8a","Short questions","Please ask in the pinned thread",True,False)
        other = RemovalReason("8a","Something else","Other rule",True,False)
        for rows,idx in [([other],None),([r,r],None),([other]*26+[r],26)]:
            service.fetch_removal_reasons.return_value = RemovalReasonSet("toolbox_wiki","","",rows)
            await view._preview(i)
            if idx:
                form=i.response.send_modal.await_args.args[0]
                assert "pinned thread" in form.body.default
            else:
                assert i.edit_original_response.await_args.kwargs["view"].reasons==rows
            service.remove_item.assert_not_awaited()
            service.send_removal_message.assert_not_awaited()
    asyncio.run(run())


def test_notice_receipt_stale_card_and_duplicate_submit(tmp_path):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui.report_view import RemovalMessageModal, MessageRef
    from reddit_mod_from_discord.store import BotStore, ViewRecord

    async def run():
        store = BotStore(str(tmp_path / "cards.db"))
        await store.connect()
        try:
            for idx, category in enumerate(("moderator", "automod_filtered", None, "stale", "timeout")):
                p = payload(fullname=f"t3_p{idx}", setup_id="example")
                row = ViewRecord(idx,42,55,p.to_dict(),5)
                if category=="stale":
                    row.payload["handled"]=True
                await store.save_view(row)
                service = AsyncMock()
                service.refresh_state.return_value=dict(removed=bool(category), removed_by_category=category)
                view=ReportView(p,store,service,{1})
                view.ensure_mod_from_modal=AsyncMock(return_value=True)
                view._apply_message_update=AsyncMock()
                view._log_action_timing=lambda *a,**kw:None
                if category=="timeout":
                    service.send_removal_message.side_effect=TimeoutError()
                async def submit():
                    i=Obj(guild_id=55,channel_id=42,response=AsyncMock(),followup=AsyncMock(),edit_original_response=AsyncMock(),user="mod")
                    modal=RemovalMessageModal(view,MessageRef(idx,42,55))
                    modal.body._value="Please read the rules"
                    await modal.on_submit(i)
                    i.response.defer.assert_awaited_once_with()
                    return i.followup.send.await_args.args[0] if i.followup.send.await_count else ""
                results=await asyncio.gather(submit(),submit())
                assert service.send_removal_message.await_count == (0 if category=="stale" else 1)
                assert p.handled == (category=="moderator")
                if category == "moderator":
                    assert results.count("")==1
                    service.set_ignore_reports.assert_awaited_once_with(p.fullname,True)
                if category in (None,"automod_filtered"):
                    assert any("unconfirmed" in r for r in results)
                if category == "timeout":
                    assert any("Couldn't confirm" in r for r in results)
            await store.close()
            await store.connect()
            assert not await store.claim_notice("example","t3_p4")
            assert await store.claim_notice("other","t3_p4")
        finally:
            await store.close()
    asyncio.run(run())


def test_comment_review_targets_reply_and_uses_editable_reason():
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock, Mock
    from reddit_mod_from_discord.discord_ui.report_view import ReplyModal, build_report_embed
    from reddit_mod_from_discord.removal_reasons import RemovalReasonSet, RemovalReason

    async def run():
        p=payload(kind="comment",fullname="t1_c",review_reason="Preview Rule 3b",
                  permalink="https://www.reddit.com/r/example/comments/abc/title/c/")
        store=AsyncMock()
        store.get_view.return_value=Obj(payload=p.to_dict(),guild_id=2,channel_id=3)
        api=AsyncMock()
        api.review_item=Mock(return_value=Obj(snippet=p.snippet))
        api.review_state.return_value=dict(removed=False,approved=False,author=p.author,num_reports=2,ignore_reports=False)
        api.fetch_removal_reasons.return_value=RemovalReasonSet("toolbox_wiki","","",[
            RemovalReason("3b","Be Kind Rule","The conduct rule",True,True)])
        view=ReportView(p,store,api,{1})
        assert {"Approve","Remove · Rule 3b","Open comment"} <= set(labels(view))
        assert "/c/?context=" in build_report_embed(p).url
        view._ensure_mod=AsyncMock(return_value=True)
        view.ensure_mod_from_modal=AsyncMock(return_value=True)
        view.complete_modal_action=AsyncMock()
        i=Obj(message=Obj(id=42,channel=Obj(id=3),edit=AsyncMock()),guild=Obj(id=2),
              guild_id=2,channel_id=3,response=AsyncMock(),edit_original_response=AsyncMock())
        i.followup=AsyncMock()
        await view._preview(i)
        modal=i.response.send_modal.await_args.args[0]
        assert isinstance(modal,ReplyModal) and modal.body.default=="The conduct rule"
        modal.body._value="Edited reply"
        api.review_state.return_value["approved"]=True
        await modal.on_submit(i)
        api.remove_item.assert_not_awaited()
        api.reply.assert_not_awaited()
        api.review_state.return_value["approved"]=False
        await modal.on_submit(i)
        api.remove_item.assert_awaited_once_with("t1_c",spam=False)
        api.reply.assert_awaited_once_with(fullname="t1_c",body="Edited reply",sticky=False,lock=False)
    asyncio.run(run())


def test_mobile_rule_preview_and_compact_receipt():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_message,reason_form,ReplyModal,MessageRef
    from reddit_mod_from_discord.removal_reasons import RemovalReasonSet,RemovalReason
    from types import SimpleNamespace as Obj
    async def run():
        p=payload(title="You are idiots",snippet="A short angry post",created_utc=123)
        view=ReportView(p,None,Obj(settings=Obj(devvit_removal_messages=True)),{1})
        assert "Remove · Rule 3b" in labels(view) and "Remove · Rule 8a" not in labels(view)
        ref=MessageRef(1,2,3)
        reason=RemovalReason("3b","Be Kind Rule","Public text",True,True)
        form=reason_form(view,ref,RemovalReasonSet("toolbox_wiki","Intro","Footer",[reason]),reason)
        assert form.children[0].default=="Public text" and form.title_text not in form.children
        keep=ReplyModal(view,ref)
        assert len(keep.children)==1 and not keep.remove_first
        assert "<t:123:R>" in build_report_message(p)[0][0].description
        p.handled=True
        embeds,file=build_report_message(p)
        assert not file and p.title in embeds[0].description
    asyncio.run(run())


def test_report_shortcuts_check_the_saved_reason_and_item_type():
    from reddit_mod_from_discord.discord_ui.queue_guidance import rule_hint, matching_reason, review_guidance
    from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet
    rows = [("Content must feature the game","4","Content must feature the game"),
            ("Do not offer, trade, sell, or request items/services","8","Do not trade, sell, or request items/services"),
            ("Item showcases","10","Crafting Showcases"),
            ("AI-generated content and tools must show human effort","11","AI-generated content and tools"),
            ("Explicit content","12","Explicit content")]
    old = RemovalReason("11","NSFW posts","Old rule",True,True)
    for reason, key, title in rows:
        post = payload(user_reports=[reason], title="I built a calculator" if key=="11" else "A post")
        assert rule_hint(post)==key
        assert "Rule "+key in review_guidance(post)
        correct = RemovalReason(key,title,"A reason",True,False)
        for choices, result in [([old], None),([correct],correct),([correct,correct],None)]:
            reasons = RemovalReasonSet("toolbox_wiki","","",choices)
            assert matching_reason(reasons,"submission",key)==result
        if key!="12":
            assert not rule_hint(payload(kind="comment", user_reports=[reason]))
    assert not rule_hint(payload(title="I tried an AI build",user_reports=["AI?"]))
    assert "criticism" in review_guidance(payload(removed_by_category="automod_filtered",
                action_log=["Possible moderation feedback"]))


def test_mixed_reasons_never_choose_a_notice_by_list_order():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    from reddit_mod_from_discord.discord_ui.queue_guidance import rule_hint

    ai = "AI-generated content and tools must show human effort"
    claim = "Misinformation or misleading content"
    for reports in ([ai, claim], [claim, ai], [claim], [ai], [ai + " x2", "Spam x1"]):
        view = view_for(
            user_reports=reports, title="A menu shows the old value", num_comments=102
        )
        assert not rule_hint(view.payload)
        assert "Remove + reason…" in labels(view)
        assert ("Ask for evidence…" in labels(view)) == (claim in reports)
        fields = build_report_embed(view.payload).fields
        assert not any("Rule 11" in f.value for f in fields)
        if claim in reports and len(reports) > 1:
            assert any("split unavailable" in f.name for f in fields)
    assert not rule_hint(
        payload(user_reports=[ai], mod_reports=[claim], title="I made a calculator")
    )
    assert not rule_hint(payload(user_reports=[claim], title="How do I fix this?"))


def test_evidence_limits_and_modal():
    import time
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock, Mock
    from reddit_mod_from_discord.discord_ui import dispute
    from reddit_mod_from_discord.discord_ui.report_view import (
        MessageRef,
        build_report_embed,
    )

    async def run():
        p = payload(user_reports=["Misinformation"], score=500, num_comments=100)
        assert not dispute.eligible(p)
        p.score = 501
        assert dispute.eligible(p)
        p.score = 0
        p.num_comments = 101
        assert dispute.eligible(p)
        p.evidence = dict(
            at=int(time.time()),
            id="t1_def",
            note="A reply includes a timed test.",
            question="How did you time this?",
        )
        p = ReportViewPayload.from_dict(p.to_dict())
        assert "/abc/comment/def/" in build_report_embed(p).fields[0].value
        view = ReportView(p, AsyncMock(), AsyncMock(), {1})
        view._ensure_mod = AsyncMock(return_value=True)
        view._message_ref_from_interaction = Mock(return_value=MessageRef(1, 2, 3))
        view.ensure_mod_from_modal = AsyncMock(return_value=True)
        i = Obj(response=AsyncMock())
        await next(
            c for c in view.children if c.custom_id == "rmd_check_claim"
        ).callback(i)
        form = i.response.send_modal.await_args.args[0]
        assert (
            "How did you time this?" in form.body.default
            and "/abc/comment/def/" in form.body.default
        )
        assert not form.remove_first
        view.store.get_view.return_value = Obj(payload=p.to_dict())
        from reddit_mod_from_discord.devvit_client import DevvitRedditService

        view.reddit.review_item = DevvitRedditService(
            Obj(devvit_external_url="example", devvit_external_token="test")
        ).review_item
        raw = dict(
            name=p.fullname,
            kind=p.kind,
            subreddit=p.subreddit,
            author=p.author,
            title=p.title,
            body=p.snippet,
            approved=False,
            removed=False,
            ignore_reports=False,
            num_reports=3,
            user_reports=p.user_reports,
        )
        view.reddit.review_state.return_value = raw
        assert await view.claim_still_open(MessageRef(1, 2, 3))
        raw["body"] = "Edited text"
        assert not await view.claim_still_open(MessageRef(1, 2, 3))
        view.reddit.review_state.return_value = dict(
            approved=True, removed=False, ignore_reports=True, num_reports=0
        )
        view._notify_failure = AsyncMock()
        form.body._value = form.body.default
        await form.on_submit(i)
        view.reddit.reply.assert_not_awaited()
        view.reddit.remove_item.assert_not_awaited()
        assert "No reply sent" in view._notify_failure.await_args.args[1]
        p.evidence["at"] -= 22000
        assert not dispute.guidance(p)
        assert "source" in dispute.draft(p)
        for field in ("removed", "approved", "handled", "reports_ignored"):
            setattr(p, field, True)
            assert not dispute.eligible(p) and not dispute.draft(p)
            setattr(p, field, False)

    asyncio.run(run())


def test_only_grounded_replies_are_offered(monkeypatch):
    import json
    from reddit_mod_from_discord.discord_ui import dispute
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock

    async def run():
        p = payload(user_reports=["Misinformation and private text"], num_comments=110)
        data = dict(
            post=p.fullname,
            title=p.title,
            body="u/fakeperson explains",
            replies=[
                dict(
                    id="t1_def",
                    text="I timed this https://example.com/test with a stopwatch",
                )
            ],
        )
        proposal = dict(
            row=1,
            note="The reply includes a timed test.",
            question="Could you share your timing method?",
        )
        answer = dict(type="predicate", name="grounded", probability=0.95)

        async def request(session, path, body):
            for hidden in (
                "fakeperson",
                "example.com",
                "private text",
                p.author,
                "t1_def",
            ):
                assert hidden not in json.dumps(body)
            if path == "decisions":
                return dict(answers=[answer])
            return dict(
                choices=[
                    dict(
                        finish_reason="stop", message=dict(content=json.dumps(proposal))
                    )
                ]
            )

        monkeypatch.setattr(dispute, "request", request)
        assert (await dispute.assess("test", p, data))["id"] == "t1_def"
        answer["probability"] = 0.7
        assert await dispute.assess("test", p, data) is None
        answer["probability"] = 1
        for key, value in (
            ("row", 0),
            ("row", 2),
            ("row", True),
            ("question", "Did you test Jupiter?"),
            ("note", "Please visit https://example.com"),
            ("note", "A reply measured 123 seconds."),
        ):
            original = proposal[key]
            proposal[key] = value
            assert await dispute.assess("test", p, data) is None
            proposal[key] = original
        assert not await dispute.assess("test", p, {**data, "title": "Different"})
        rt = Obj(setup_id="test", reddit=AsyncMock())
        store = AsyncMock()
        rt.reddit.discussion_evidence.return_value = data
        monkeypatch.setenv("MAIL_ADVICE_KEY", "test")
        monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", "other")
        await dispute.enrich(p, rt, store)
        store.reserve_advice.assert_not_awaited()
        monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", "test")
        store.reserve_advice.return_value = False
        await dispute.enrich(p, rt, store)
        rt.reddit.discussion_evidence.assert_not_awaited()
        p.evidence = None
        store.reserve_advice.return_value = True
        await dispute.enrich(p, rt, store)
        await dispute.enrich(p, rt, store)
        rt.reddit.discussion_evidence.assert_awaited_once()
        assert dispute.selected(p)["id"] == "t1_def"

    asyncio.run(run())


def test_checked_post_advice_and_neutral_preview():
    from reddit_mod_from_discord.discord_ui.queue_guidance import review_guidance, rule_hint
    from reddit_mod_from_discord.discord_ui.post_advice import choose
    facts=dict(title="A joke from a chat room",body="You had to be there",reports=[],unseen_media=False,incomplete=False)
    plan=dict(action="remove",rule="4",why="The post only repeats a private joke.",quote="private joke")
    checks=[dict(name=name,probability=.96,type="predicate") for name in ("scope","supported","relevant","decisive")]
    import pytest
    with pytest.raises(ValueError):
        choose(facts,plan,checks)
    plan["quote"]="You had to be there"
    result=choose(facts,plan,checks)
    assert "Remove · Rule 4" in labels(view_for(advice=result))
    for k in ("unseen_media","incomplete"):
        assert choose(dict(facts,**{k:True}),plan,checks)["action"]=="review"
    checks[-1]["probability"]=.4
    view=view_for(advice=choose(facts,plan,checks))
    assert "Preview Rule 4" in labels(view)
    assert view.approve_button.style==discord.ButtonStyle.secondary
    again=ReportViewPayload.from_dict(view.payload.to_dict())
    assert rule_hint(again)=="4" and "Check Rule 4" in review_guidance(again)
    assert choose(facts,dict(plan,action="approve",rule="none",quote=""),checks)["rule"]=="4"
    checks[1]["probability"]=.2
    assert choose(facts,plan,checks) is None
    no=view_for(advice={"action":"review","rule":None,"why":""},user_reports=["Content must feature game"])
    assert "Remove + reason…" in labels(no)
    assert "No verified" in review_guidance(no.payload)


def test_game_specific_review_checks_post_and_customizes_only_suggested_notice():
    from reddit_mod_from_discord.discord_ui.post_advice import choose,checks_for
    from reddit_mod_from_discord.discord_ui.report_view import reason_form,MessageRef
    from reddit_mod_from_discord.removal_reasons import RemovalReason,RemovalReasonSet
    facts=dict(community="pathofexile",title="Second campaign",body="Late game",reports=["general","other"],incomplete=False,unseen_media=False)
    proposal=dict(action="remove",rule="4",why="This is specific to the other game.",quote="Second campaign")
    def evaluate(**changed):
        scores=[dict(type="predicate",name=k,probability=changed.get(k,.98)) for k in checks_for(facts)]
        return choose(facts,proposal,scores)
    assert evaluate()["redirect"] and evaluate()["action"]=="remove"
    assert not evaluate(sequel=.1).get("redirect")
    assert evaluate(supported=.1)["action"]=="review" and proposal["why"] not in evaluate(supported=.1)["why"]
    async def notice():
        v=ReportView(payload(subreddit="pathofexile",advice=evaluate()),store=None,reddit=None,allowed_role_ids=set())
        rule=RemovalReason("4","Content must feature game","General notice",True,False)
        rules=RemovalReasonSet("toolbox_wiki","","",[rule])
        ref=MessageRef(1,2,3)
        assert "r/PathOfExile2" in reason_form(v,ref,rules,rule,suggested=True).body.default
        assert reason_form(v,ref,rules,rule).body.default==rule.text
    asyncio.run(notice())
    facts["unseen_media"]=True
    assert not evaluate().get("redirect")
    facts.update(community="pathofexile2",unseen_media=False)
    assert not evaluate().get("redirect")


def test_post_inflammatory_reason_uses_exact_variant_and_proof():
    from reddit_mod_from_discord.discord_ui.post_advice import choose,checks_for
    from reddit_mod_from_discord.discord_ui.queue_guidance import matching_reason,review_guidance
    from reddit_mod_from_discord.removal_reasons import RemovalReason,RemovalReasonSet
    facts=dict(community="pathofexile2",title="The gate redesign is a joke",body="The old version worked better.",reports=[],incomplete=False,unseen_media=False)
    plan=dict(action="remove",rule="3b_inflammatory",why="The title mocks the redesign.",quote=facts["title"])
    def check(plan=plan,**overrides):
        return choose(facts,plan,[dict(type="predicate",name=k,probability=overrides.get(k,.97)) for k in checks_for(facts)])
    result=check()
    assert result["action"]=="remove" and result["rule"]=="3b"
    assert facts["title"] in review_guidance(payload(advice=result))
    usual=RemovalReason("3b","Be Kind Rule","General",True,True)
    specific=RemovalReason("3b","Be kind (inflammatory)","Tone",True,True)
    reasons=RemovalReasonSet("toolbox_wiki","","",[usual,specific])
    assert matching_reason(reasons,"submission","3b",result)==specific
    assert matching_reason(reasons,"comment","3b")==usual
    assert check(inflammatory=.1)["action"]=="review"
    facts["reports"]=["one","other"]
    assert check()["action"]=="review"
    approval=dict(action="approve",rule="none",why="The author likes the redesign.",quote="")
    result=check(approval,inflammatory=.01,scope=.01)
    assert result["action"]=="review" and "likes" not in result["why"]
    facts["reports"]=[]
    wrong=dict(plan,rule="5a")
    assert not check(wrong)["rule"]
    facts["flair"]="Guide"
    assert check(wrong)["action"]=="review" and check(wrong)["rule"]=="5a"
