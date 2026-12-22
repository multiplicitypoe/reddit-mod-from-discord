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
        status = build_report_embed(view.payload).title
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


def test_buttons_close_only_after_matching_decision_and_refresh(monkeypatch):
    monkeypatch.setattr("reddit_mod_from_discord.discord_ui.report_view._CONFIRM_DELAYS",(0,0))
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
    assert "Remove under Rule 8a…" in labels(view_for(**cfg))
    for patch in [dict(handled=True),dict(snippet='x'*300),dict(num_comments=10),dict(kind="comment"),dict(title="A short rant")]:
        assert "Remove under Rule 8a…" not in labels(view_for(**{**cfg,**patch}))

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


def test_notice_receipt_stale_card_and_duplicate_submit(tmp_path,monkeypatch):
    monkeypatch.setattr("reddit_mod_from_discord.discord_ui.report_view._CONFIRM_DELAYS",(0,0))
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
                service.refresh_state.return_value=dict(removed=bool(category), approved=False, removed_by_category=category)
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
        assert {"Approve","Remove under Rule 3b…","Open comment"} <= set(labels(view))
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
        assert "Remove under Rule 3b…" in labels(view) and "Remove under Rule 8a…" not in labels(view)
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
        assert "/abc/comment/def/" in next(f.value for f in build_report_embed(p).fields if f.name=="Suggested action")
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
    assert "Remove under Rule 4…" in labels(view_for(advice=result))
    for k in ("unseen_media","incomplete"):
        assert choose(dict(facts,**{k:True}),plan,checks)["action"]=="review"
    checks[-1]["probability"]=.4
    view=view_for(advice=choose(facts,plan,checks))
    assert "Remove under Rule 4…" in labels(view)
    assert view.approve_button.style==discord.ButtonStyle.secondary
    again=ReportViewPayload.from_dict(view.payload.to_dict())
    assert rule_hint(again)=="4" and "Rule 4" in review_guidance(again) and "Remove under" not in review_guidance(again)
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
        v.payload.advice["existing_source"]="parent"
        draft=reason_form(v,ref,rules,rule,suggested=True).body.default
        assert "https://redd.it/parent" in draft and "repost" not in draft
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


def test_advice_reassesses_new_concerns_without_charging_for_repeat_counts():
    from reddit_mod_from_discord.discord_ui.post_advice import needs_refresh
    a = payload(user_reports=["Wrong topic x1", "Spam x2"])
    b = payload(user_reports=["Spam x3", "Wrong topic x1"], num_reports=4)
    assert not needs_refresh(a, b)
    b.user_reports.append("Different concern x1")
    assert needs_refresh(a, b)
    assert needs_refresh(a, payload(user_reports=a.user_reports, snippet="Edited"))
    assert needs_refresh(a, payload(user_reports=a.user_reports, link_url="https://example.org"))
    a.handled = True
    assert not needs_refresh(a, b)


def test_parent_via_verified_peer_only(monkeypatch):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    import time
    from reddit_mod_from_discord.discord_ui import post_advice as mod
    async def run():
        # Use the deployed routing keys, with synthetic content only.
        first, second = mod.FIRST_GAME, mod.SECOND_GAME
        raw = dict(parent_id='t3_parent', subreddit=first, body='', is_self=False)
        parent = dict(name='t3_parent', subreddit=second, title='A shared mechanic', kind='submission',
                      body='Which options do I have in the sequel?', author='sample_author', removed=False, is_self=True)
        peer = Obj(settings=Obj(reddit_subreddit=second), reddit=Obj(review_state=AsyncMock(return_value=parent)))
        item = payload(subreddit=first, created_utc=time.time(), num_comments=0, num_reports=0,
                       link_url='https://www.reddit.com/comments/parent/')
        service = Obj(review_state=AsyncMock(return_value=raw), review_item=lambda _:item,
                      fetch_removal_reasons=AsyncMock(return_value=Obj(source="toolbox_wiki",
                          applicable_reasons=lambda _: [Obj(key="4",title="Scope",text="Stay on topic.")])),
                      _call=AsyncMock(return_value=dict(rules=[dict(short_name='Scope')])))
        runtime = Obj(setup_id='alpha', reddit=service,pending_advice={})
        store = Obj(reserve_advice=AsyncMock(return_value=True))
        monkeypatch.setenv('DISCUSSION_EVIDENCE_SETUPS','alpha')
        monkeypatch.setenv('MAIL_ADVICE_KEY','test')
        async def assess(_,facts):
            assert facts['original']['body']==parent['body']
            assert not facts['unseen_media']
            proposal=dict(action='remove',rule='4',quote='in the sequel',why='The question is specifically about the sequel.')
            answers=[dict(type='predicate',name=k,probability=.98) for k in mod.checks_for(facts)]
            return mod.choose(facts,proposal,answers)
        monkeypatch.setattr(mod,'assess',assess)
        await mod.enrich(item,runtime,store,lambda:[peer])
        assert item.advice.get('redirect') and item.advice['action']=='remove'
        item.advice=None
        await mod.enrich(item,runtime,store,lambda:[peer])
        assert item.advice['action']=='remove'
        store.reserve_advice.assert_awaited_once()
        parent['body']+=' More details.'
        await mod.enrich(item,runtime,store,lambda:[peer])
        assert store.reserve_advice.await_count==2
        parent['removed']=True
        assert not await mod.original_post(raw,[peer])
        parent.update(removed=False,subreddit='wrong_sub')
        assert not await mod.original_post(raw,[peer])
        assert not await mod.original_post(dict(raw,parent_id='https://example.org'),[peer])
        assert not await mod.original_post(raw,[])
    asyncio.run(run())


def test_manual_rule_picker_stays_available_alongside_shortcut():
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    from reddit_mod_from_discord.removal_reasons import RemovalReasonSet, RemovalReason

    async def exercise():
        rules = [RemovalReason(str(n),f"Reason {n}",f"Notice {n}",True,True) for n in range(1,28)]
        for kind in ("submission","comment"):
            for action in ("review","remove"):
                api=AsyncMock()
                api.fetch_removal_reasons.return_value=RemovalReasonSet("toolbox_wiki","","",rules)
                p=payload(kind=kind,fullname="t3_example" if kind=="submission" else "t1_example",
                          user_reports=["Be kind"] if kind=="comment" else [],
                          advice={"action":action,"rule":"5","why":"Check the item"} if kind=="submission" else None)
                v=ReportView(p,None,api,{42})
                assert labels(v)[:1]==["Approve"]
                key="3b" if kind=="comment" else "5"
                assert [c.label for c in v.children if c.row==0][:3]==["Approve","Remove + reason…",f"Remove under Rule {key}…"]
                assert not build_report_embed(p).footer.text
                picker_button=next(c for c in v.children if getattr(c,"label",None)=="Remove + reason…")
                v._ensure_mod=AsyncMock(return_value=False)
                i=Obj(message=Obj(id=45,channel=Obj(id=12)),guild=Obj(id=13),
                      response=AsyncMock(),edit_original_response=AsyncMock())
                await picker_button.callback(i)
                api.fetch_removal_reasons.assert_not_awaited()
                v._ensure_mod.return_value=True
                await picker_button.callback(i)
                picker=i.edit_original_response.await_args.kwargs["view"]
                assert len(picker.select.options)==25
                assert len(picker.reasons)==27
                i.response.send_modal.assert_not_awaited()
                await picker.next_button.callback(i)
                more=i.response.edit_message.await_args.kwargs["view"]
                assert len(more.select.options)==2
                i.message=None
                await more.select_index(i,26)
                assert "Notice 27" in i.response.send_modal.await_args.args[0].body.default
                api.remove_item.assert_not_awaited()
                api.send_removal_message.assert_not_awaited()
                api.reply.assert_not_awaited()
    asyncio.run(exercise())


def test_channel_ad_is_proved_by_title_not_report_or_unseen_video(monkeypatch):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock, Mock
    from reddit_mod_from_discord.discord_ui import post_advice as a, stream_promo as promo
    from reddit_mod_from_discord.discord_ui.queue_guidance import matching_reason
    from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet
    import time
    title="Streaming today’s final boss without gear! Follow me on twitch.tv/sample"
    assert not promo.is_channel_ad(title)
    for other in ["How to follow me on maps", "Follow me on the trail", "Should I follow me on Twitch?",
                  "Follow me on youtube.com/watch?v=example", "My stream crashed at the boss. Follow me on twitch.tv/demo",
                  "Follow me on twitch.tv/example for a crafting guide", "Watch my stream!"]:
        assert not promo.is_channel_ad(other)
    for plug in ["Follow me on twitch.tv/example", "A clip from my stream! Subscribe to my channel: https://youtube.com/@sample"]:
        assert promo.is_channel_ad(plug)
    monkeypatch.setenv("MAIL_ADVICE_KEY","unused")
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS",a.SECOND_GAME)
    p=payload(title=plug,created_utc=time.time()-80,user_reports=["spam"],removed_by_category="automod_filtered")
    from dataclasses import replace
    fresh=replace(p,user_reports=[])
    store=Obj(reserve_advice=AsyncMock())
    client=Obj(review_state=AsyncMock(return_value={}),review_item=Mock(return_value=fresh))
    asyncio.run(a.enrich(p,Obj(setup_id=a.SECOND_GAME,reddit=client),store))
    store.reserve_advice.assert_not_awaited()
    assert p.advice["action"]=="remove" and p.advice["rule"]=="9"
    freq=RemovalReason("9","Self-Promotion Policy: too frequent or new user","frequency",True,False)
    catalog=RemovalReasonSet("toolbox_wiki","","",[freq])
    assert not matching_reason(catalog,"submission","9")
    extended=promo.with_title_reason(catalog)
    assert promo.with_title_reason(extended)==extended
    assert matching_reason(extended,"submission","9").text==promo.TITLE_NOTICE
    assert extended.applicable_reasons("comment")==[]
    assert "Remove under Rule 9…" in labels(view_for(advice=p.advice))


def test_pending_post_gets_one_first_review_not_one_per_poll(monkeypatch):
    import time
    from types import SimpleNamespace
    from reddit_mod_from_discord.discord_ui.post_advice import missing_review
    runtime=SimpleNamespace(setup_id="sample")
    monkeypatch.setenv("MAIL_ADVICE_KEY","test")
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS","sample")
    def check(**kw):
        return missing_review(payload(created_utc=time.time()-100,**kw),runtime)
    assert check()
    assert check(removed_by_category="automod_filtered")
    assert check(advice={"action":"review","rule":None,"why":""})
    assert not check(advice={"action":"review","rule":None,"why":"","checked":True})
    today = int(time.time() // 86400)
    assert not check(advice={"deferred_day": today})
    assert check(advice={"deferred_day": today - 1})
    assert not check(approved=True, num_reports=0, advice={"deferred_day": today - 1})
    assert not check(approved=True, num_reports=0)
    assert not check(removed=True,removed_by_category="moderator")
    assert not check(handled=True)
    assert not check(kind="comment")
    assert not check(reports_ignored=True)
    assert not missing_review(payload(),runtime)
    monkeypatch.delenv("MAIL_ADVICE_KEY")
    assert not check()


def test_warning_beats_generic_approval_on_held_post():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    for item,expected in [(dict(author="[deleted]"),"author is unavailable"),
                          (dict(action_log=["u/reddit: removelink [modlog] (Ban Evasion)",
                                            "u/reddit: removelink [modlog] (Reputation Filter)"]),"possible ban evasion")]:
        v=view_for(**item,removed_by_category="reddit",advice={"action":"approve","why":"Ordinary post"})
        assert v.approve_button.style==discord.ButtonStyle.secondary
        card=build_report_embed(v.payload)
        assert expected in card.fields[-1].value
        assert "Ordinary post" not in str(card.to_dict())
        assert "Remove + reason…" in labels(v)


def test_quote_wrappers_never_substitute_for_verbatim_evidence():
    import pytest
    from reddit_mod_from_discord.discord_ui.post_advice import validate
    facts=dict(title="A different game",body="The author said “in the sequel”")
    plan=dict(action="remove",rule="4",why="The question concerns the other game.")
    for quote in ('“A different game”','"A different game"','A different game'):
        result=dict(plan,quote=quote)
        validate(facts,result)
        assert result["quote"]==facts["title"]
    exact=dict(plan,quote="“in the sequel”")
    validate(facts,exact)
    assert exact["quote"]=="“in the sequel”"
    for quote in ("","“other”","“A different…”","“game”","“A Different game”"):
        with pytest.raises(ValueError):
            validate(facts,dict(plan,quote=quote))


def test_native_title_and_confirmed_deletion_are_distinct_from_missing_author():
    from reddit_mod_from_discord.discord_ui.report_view import report_title
    title=report_title(payload(title="**Guide**\n@everyone https://example.com"))
    assert "Guide" in title and "@everyone" not in title and "https://" not in title and "\n" not in title
    assert not report_title(payload(kind="comment")) and not report_title(payload(handled=True))
    assert "Approve" in labels(view_for(author="[deleted]",snippet="Existing text"))
    assert "Approve" not in labels(view_for(author="[deleted]",snippet="[deleted]"))
    assert "Remove + reason…" not in labels(view_for(removed_by_category="author"))


def test_notice_only_rechecks_post_and_never_removes_twice():
    from unittest.mock import AsyncMock, Mock
    from reddit_mod_from_discord.discord_ui.report_view import RemovalMessageModal, MessageRef
    async def run():
        view=ReportView(payload(removed=True,removed_by_category="moderator"),None,None,set())
        assert "Add reason…" in labels(view) and "Remove + reason…" not in labels(view)
        assert "Remove + reason…" in labels(ReportView(payload(removed=True,removed_by_category="automod_filtered"),None,None,set()))
        view.reddit=AsyncMock()
        view.reserve_notice=AsyncMock(return_value=True)
        view.ensure_mod_from_modal=AsyncMock(return_value=True)
        view.complete_modal_action=AsyncMock()
        view.ignore_after_notice=AsyncMock()
        view._notify_failure=AsyncMock()
        i=Mock(response=AsyncMock())
        modal=RemovalMessageModal(view,MessageRef(1,2,3))
        assert modal.mod_note not in modal.children and "Add reason" in modal.title
        modal.body._value="Here’s the reason."
        view.reddit.refresh_state.return_value={"approved":True}
        await modal.on_submit(i)
        view.reserve_notice.assert_not_awaited()
        view.reddit.reply.assert_not_awaited()
        view.reddit.refresh_state.return_value={"removed":True,"removed_by_category":"moderator"}
        await modal.on_submit(i)
        view.reddit.reply.assert_awaited_once()
        view.reddit.send_removal_message.assert_not_awaited()
        view.reddit.remove_item.assert_not_awaited()
        view.ignore_after_notice.assert_not_awaited()
    asyncio.run(run())


def test_deletion_signal_requires_both_fields_and_preserves_escalations():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.devvit_client import DevvitRedditService
    async def run():
        raw=dict(author="[deleted]",body="Visible text",name="t3_example",subreddit="example")
        api=SimpleNamespace(settings=SimpleNamespace(reddit_subreddit="example"),_call=AsyncMock(return_value={"item":raw}))
        async def check():
            return await DevvitRedditService.refresh_state(api,raw["name"])
        assert not (await check()).get("author_deleted")
        raw.update(body="[deleted]",num_reports=3)
        assert (await check())["author_deleted"] and not (await check())["escalated"]
        for field,value in (("mod_reports",["flag"]),("score",501),("num_comments",101),("num_reports",5)):
            raw[field]=value
            assert (await check())["escalated"]
            raw.pop(field)
    asyncio.run(run())


def test_post_policy_context_reaches_every_pass_and_late_filter_rechecks_once(monkeypatch):
    import json
    import time
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as a
    from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet

    async def run():
        monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", "sample")
        monkeypatch.setenv("MAIL_ADVICE_KEY", "sample")
        notice = "Send individual lockouts to help@example.com. General policy discussion is welcome."
        rules = RemovalReasonSet("toolbox_wiki", "", "", [
            RemovalReason("1d", "Account issues", notice, True, False),
            RemovalReason("2a", "Evidence", "Screenshots required for accusations.", True, False),
            RemovalReason("2a", "More evidence", "An exception for public figures.", True, False),
            RemovalReason("3a", "Behavior", "No abuse.", True, False),
            RemovalReason("3b", "Comments", "Comment-only notice.", False, True),
        ])
        p = payload(created_utc=time.time(), user_reports=["Evidence x2", "See u/example"],
                    title="Locked out", snippet="My account is locked. Help!",
                    advice=dict(action="approve", rule=None, why="On topic."))
        client = Obj(review_state=AsyncMock(return_value=dict(body=p.snippet, is_self=True)),
                     review_item=lambda _:p, fetch_removal_reasons=AsyncMock(return_value=rules),
                     _call=AsyncMock(return_value=dict(rules=[
                         dict(short_name="General"), dict(short_name="Evidence")])))
        rt = Obj(setup_id="sample", reddit=client, pending_advice={})
        store = Obj(reserve_advice=AsyncMock(return_value=True))
        assert not a.missing_review(p, rt)
        p.action_log = ["u/someone: removed (private note)",
                        "2025-01-02 10:20 UTC - u/AutoModerator: removelink [modlog] ([Filter] Account: raw match)",
                        "u/reddit: removed (Reputation Filter)"]
        assert a.missing_review(p, rt)
        seen = []
        async def request(session, path, body):
            encoded=json.dumps(body)
            for hidden in ("private note","u/example","raw match","help@example.com","Comment-only"):
                assert hidden not in encoded
            last = path=="decisions"
            obj = json.loads(body["input" if last else "messages"][-1]["content"])
            facts = obj["post"] if last else obj
            seen.append(facts)
            assert facts["reports"] == ["evidence", "see [redacted]"]
            assert facts["report_rules"] == {"evidence":"2"}
            assert facts["triggers"] == ["AutoModerator · [Filter] Account","reddit · Reputation Filter"]
            if last:
                return dict(answers=[dict(type="predicate",name=k,probability=.99 if k!="scope" else 0)
                                     for k in a.checks_for(facts)])
            # The router misses both the exact report and the account concern.
            answer = (dict(keys=[]) if len(seen)==1 else
                      dict(action="remove",rule="1d",why="They are asking for help with their own lockout.",
                           quote="My account is locked"))
            return dict(choices=[dict(finish_reason="stop", message=dict(content=json.dumps(answer)))])
        monkeypatch.setattr(a, "request", request)
        await a.enrich(p, rt, store)
        # Conflicting reports keep the case in review with a specific rule shortcut.
        assert len(seen)==3 and p.advice["action"]=="review" and p.advice["rule"]=="1d"
        for facts in seen[1:]:
            details = facts["rules"]["removal_reasons"]
            assert [r["rule"] for r in details]==["1d","2a","2a"]
            assert "General policy discussion is welcome" in details[0]["policy"]
        assert not a.missing_review(p, rt)
        p.action_log.append("u/AutoModerator: removelink [modlog] ([Filter] Account: another match)")
        assert not a.missing_review(p, rt)
        assert not a.needs_refresh(p, payload(**dict(p.to_dict(),user_reports=["Evidence x4","See u/example"])))
        p.action_log.append("u/AutoModerator: removelink [modlog] ([Filter] Something else)")
        assert a.missing_review(p, rt)
        p.handled=True
        assert not a.missing_review(p, rt)
    asyncio.run(run())


def test_account_review_distinguishes_individual_help_from_general_discussion():
    from reddit_mod_from_discord.discord_ui import post_advice as a
    facts=dict(title="Discussing lockouts",body="The service went down.",reports=[],
               rules=dict(removal_reasons=[dict(rule="1d")]),unseen_media=False,incomplete=False)
    approve=dict(action="approve",rule="none",why="The whole service was affected.",quote="")
    remove=dict(action="remove",rule="1d",why="A personal support request.",quote=facts["title"])
    def decide(plan, account, covered=.99):
        scores=dict(account=account,covered=covered,scope=0)
        return a.choose(facts,plan,[dict(name=k,type="predicate",probability=scores.get(k,.99))
                                    for k in a.checks_for(facts)])
    assert decide(approve,.01)["action"]=="approve"
    assert decide(approve,.99)["action"]=="review"
    assert decide(approve,.01,.1)["action"]=="review"
    assert decide(remove,.01)["rule"] is None
    assert decide(remove,.99,.1)["action"]=="review"
    assert decide(remove,.99)["action"]=="remove"


def test_verifier_sees_policy_missed_in_lookup():
    from reddit_mod_from_discord.discord_ui.post_rules import verification_input
    entry=dict(rule="3b",title="Conduct",policy="Be nice.")
    facts=dict(rules=dict(removal_reasons=[]))
    info=verification_input(facts,dict(rule="3b_inflammatory"),dict(removal_reasons=[entry]))
    assert info["post"]["rules"]["removal_reasons"]==[entry]
    assert not facts["rules"]["removal_reasons"]


def test_valuation_images_require_an_intact_native_post():
    from reddit_mod_from_discord.discord_ui.post_advice import pricing_images
    url = "https://i.redd.it/ring.png"
    other = "https://preview.redd.it/prefix.png?width=100"
    post = dict(title="How do I price this?", body="", nsfw=False, is_self=False, url=url)
    assert pricing_images(post) == [url]
    assert pricing_images(dict(post, gallery_urls=[other,url])) == [other,url]
    for change in (dict(nsfw=True),dict(nsfw=None),dict(is_self=True),dict(parent_id="t3_previous"),
                   dict(title="My new shield"),dict(gallery_urls=[url,url]),dict(body="[removed]"),
                   dict(url="https://i.redd.it.example.com/price.png"),dict(gallery_urls=[other,None]),
                   dict(gallery_urls=[url]*5)):
        assert not pricing_images(dict(post,**change))


def test_old_pricing_advice_is_revisited_only_while_pending(monkeypatch):
    import time
    from types import SimpleNamespace
    from reddit_mod_from_discord.discord_ui.post_advice import missing_review
    monkeypatch.setenv("MAIL_ADVICE_KEY","test")
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS","sample")
    runtime=SimpleNamespace(setup_id="sample")
    p=payload(created_utc=time.time()-600,title="How do I price my belt?",
              advice=dict(rule="8a",action="review",why="Only the text was reviewed. Open the media to check the reported issue."))
    assert missing_review(p,runtime)
    p.handled=True
    assert not missing_review(p,runtime)
    p.handled=False
    p.advice["why"]="They want a valuation of this belt."
    assert not missing_review(p,runtime)


def test_item_advice_reads_images_once_and_remains_advisory(monkeypatch):
    import json
    from reddit_mod_from_discord.discord_ui import post_advice as mod
    urls=["https://i.redd.it/one.png","https://i.redd.it/two.jpg"]
    quote="How much should I sell my belt for?"
    rules=dict(public={},removal_reasons=[dict(rule="8a",title="Short question",policy="Ask in the daily thread.")])
    facts=dict(title=quote,community="examplesub",body="",reports=[],report_rules={},rules=rules,
               triggers=[],unseen_media=False,incomplete=False,pricing_images=2)
    async def request(session,method,data):
        if method=="decisions":
            assert "i.redd.it" not in str(data)
            return dict(answers=[dict(name=k,type="predicate",probability=.97) for k in mod.checks_for(facts)])
        name=data["response_format"]["json_schema"]["name"]
        answer=dict(keys=[])
        if name=="post_review":
            content=data["messages"][1]["content"]
            assert [c["image_url"]["url"] for c in content[1:]]==urls
            assert json.loads(content[0]["text"])["rules"]["removal_reasons"]==rules["removal_reasons"]
            answer=dict(action="remove",rule="8a",why="They want help pricing the belt shown. Use the Questions Thread.",quote=quote)
        return dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(answer)))])
    monkeypatch.setattr(mod,"request",request)
    result=asyncio.run(mod.assess("test",facts,images=urls))
    assert result["rule"]=="8a" and result["action"]=="review"
    assert "belt" in result["why"] and "quote" not in result
    from reddit_mod_from_discord.discord_ui.queue_guidance import review_guidance
    assert review_guidance(payload(advice=result)).startswith("Remove under Rule 8a and redirect to the Questions Thread")
    assert "Remove under Rule 8a…" in labels(view_for(advice=result))


def test_accusation_notice_needs_verified_direct_attribution():
    from reddit_mod_from_discord.discord_ui.post_advice import choose,checks_for
    from reddit_mod_from_discord.discord_ui.queue_guidance import matching_reason
    from reddit_mod_from_discord.discord_ui.report_view import reason_form,MessageRef
    from reddit_mod_from_discord.removal_reasons import RemovalReason,RemovalReasonSet
    facts=dict(community="examplesub",title="The team are liars",body="This took hours.",reports=[],incomplete=False,unseen_media=True)
    plan=dict(action="remove",rule="3b",why="Direct accusation.",quote=facts["title"])
    def evaluate(n):
        return choose(facts,plan,[dict(type="predicate",name=k,probability=n if k=="accusation" else .98)
                                 for k in {**checks_for(facts),"accusation":""}])
    from unittest.mock import patch
    with patch("reddit_mod_from_discord.discord_ui.post_advice.SECOND_GAME","examplesub"):
        verdict=evaluate(.99)
        assert verdict["variant"]=="accusation" and verdict["action"]=="review"
        assert not evaluate(.01).get("variant")
    async def run():
        v=ReportView(payload(advice=verdict),store=None,reddit=None,allowed_role_ids=set())
        rule=RemovalReason("3b","Be kind (accusation)","Standard",True,False)
        rules=RemovalReasonSet("toolbox_wiki","","",[rule])
        assert matching_reason(rules,"submission","3b",verdict)==rule
        assert "repost" in reason_form(v,MessageRef(1,2,3),rules,rule,suggested=True).body.default
        assert reason_form(v,MessageRef(1,2,3),rules,rule).body.default=="Standard"
    asyncio.run(run())


def test_related_holds_link_only_the_same_authors_open_near_copy(tmp_path):
    from dataclasses import asdict
    from reddit_mod_from_discord.discord_ui.post_advice import related_hold
    from reddit_mod_from_discord.store import BotStore,ViewRecord
    async def run():
        store=BotStore(str(tmp_path/"views.db"))
        await store.connect()
        try:
            words=" ".join(f"sample{i}" for i in range(80))
            args=dict(setup_id="local",removed_by_category="automod_filtered",created_utc=20)
            old=payload(**args,snippet=words)
            await store.should_alert(old,"local",1)
            await store.set_discord_message(old.fullname,"local",2,3)
            await store.save_view(ViewRecord(3,2,1,asdict(old),20))
            new=payload(**args,fullname="t3_xyz",snippet=words+" again")
            new.created_utc=300
            assert "channels/1/2/3" in (await related_hold(new,store))[0]
            assert not await related_hold(old,store)
            new.author="other"
            assert not await related_hold(new,store)
            new.author=old.author
            await store.mark_handled(old.fullname,"local")
            assert not await related_hold(new,store)
        finally:
            await store.close()
    asyncio.run(run())


def test_repeat_keeps_its_evidence_and_controls_and_expands_after_resolution():
    from dataclasses import asdict
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui.post_advice import sync_related
    from reddit_mod_from_discord.discord_ui.report_view import build_report_message
    async def run():
        advice=dict(action="review",rule="3b",recommendation="remove",quote="direct quote",why="Reason")
        body="direct quote "+" ".join("word"+str(i) for i in range(65))
        base=dict(setup_id="here",removed_by_category="automod_filtered",num_reports=0)
        old=payload(**base,snippet=body+" Last line!",created_utc=20,advice=advice.copy())
        new=payload(**base,snippet=body,created_utc=320,fullname="t3_new",advice=advice.copy(),
                    link_url="https://www.reddit.com/gallery/new")
        store=AsyncMock()
        store.related_holds.return_value=[(1,2,3,asdict(old))]
        assert await sync_related(new,store)
        assert not await sync_related(new,store)
        (embed,),file=build_report_message(new)
        assert file is None and "Last line!" in embed.description and "View gallery" in embed.description
        assert "channels/1/2/3" in embed.description
        assert any("direct quote" in field.value for field in embed.fields)
        view=ReportView(new,store=None,reddit=None,allowed_role_ids=set())
        assert {"Approve","Remove + reason…","Remove under Rule 3b…"} <= {getattr(b,"label",None) for b in view.children}
        for different in (body+" A much more substantial edit",body[:200]+" addition "+body[200:]+" more"):
            new.snippet=different
            await sync_related(new,store)
            assert "change" not in new.advice
        new.snippet=body
        await sync_related(new,store)
        new.num_reports=1
        assert build_report_message(new)[1] is not None
        store.related_holds.return_value=[]
        assert await sync_related(new,store)
        assert new.advice==advice
    asyncio.run(run())


def test_unknown_count_never_auto_approves_and_still_reads_held_text(monkeypatch):
    import time
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as a
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS","sample")
    monkeypatch.setenv("MAIL_ADVICE_KEY","sample")
    async def run():
        p=payload(created_utc=time.time(),num_reports=0,removed_by_category="automod_filtered",
                  advice=dict(action="review",why="Reddit didn’t supply a complete report list for this review."))
        api=Obj(review_state=AsyncMock(return_value=dict(body=p.snippet,is_self=True)),
                review_item=lambda _:payload(**dict(p.to_dict(),num_reports=-1)))
        rt=Obj(setup_id="sample",reddit=api)
        store=Obj(reserve_advice=AsyncMock(return_value=True))
        monkeypatch.setattr(a,"current_rules",AsyncMock(return_value=dict(removal_reasons=["rule"],public={})))
        review=AsyncMock(return_value=dict(action="approve",rule=None,why="Ordinary question."))
        monkeypatch.setattr(a,"assess",review)
        assert a.missing_review(p,rt)
        await a.enrich(p,rt,store)
        assert review.await_args.args[1]["report_count_unavailable"]
        assert p.advice["action"]=="review" and not a.missing_review(p,rt)
        p.num_reports=2
        await a.enrich(p,rt,store)
        assert "complete report list" in p.advice["why"]
        review.assert_awaited_once()
    asyncio.run(run())


def test_related_refresh_edits_saved_discord_card_once(tmp_path):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock,Mock
    from reddit_mod_from_discord.bot import RedditModBot
    from reddit_mod_from_discord.store import BotStore,ViewRecord
    async def run():
        bot=object.__new__(RedditModBot)
        bot.settings=Obj(demo_mode=False)
        bot.store=BotStore(str(tmp_path/"store.db"))
        await bot.store.connect()
        try:
            rt=Obj(setup_id="local",reddit=None,allowed_role_ids=set(),settings=Obj(modlog_fetch_limit=0))
            guild=Mock(id=1)
            channel=Mock(spec=discord.TextChannel)
            guild.get_channel.return_value=channel
            msg=Obj(id=4,guild=guild,edit=AsyncMock())
            channel.fetch_message=AsyncMock(return_value=msg)
            for mid in (3,4):
                p=payload(setup_id="local",fullname=f"t3_{mid}",num_reports=0,created_utc=mid,
                          snippet="direct quote "+"word "*50,removed_by_category="automod_filtered",
                          advice=dict(action="remove",rule="3b",why="Direct accusation.",quote="direct quote"))
                await bot.store.should_alert(p,"local",1)
                await bot.store.set_discord_message(p.fullname,"local",2,mid)
                await bot.store.save_view(ViewRecord(mid,2,1,p.to_dict(),mid))
            async def refresh():
                assert await bot._edit_alert_message(guild,rt,fullname="t3_4",channel_id=2,message_id=4)
            await refresh()
            await refresh()
            msg.edit.assert_awaited_once()
            assert msg.edit.await_args.kwargs["attachments"]==[]
            assert "channels/1/2/3" in msg.edit.await_args.kwargs["embeds"][0].description
            await bot.store.mark_handled("t3_3","local")
            await refresh()
            assert msg.edit.await_count==2 and msg.edit.await_args.kwargs["attachments"]
        finally:
            await bot.store.close()
    asyncio.run(run())


def test_help_redirect_requires_both_reads_and_specific_policy(monkeypatch):
    import json
    from reddit_mod_from_discord.discord_ui import post_advice as mod,queue_guidance as q
    from unittest.mock import AsyncMock
    title="How do I see the controls on console?"
    facts=dict(title=title,community=mod.SECOND_GAME,body="I tried changing my settings.",reports=[],
               report_rules={},rules=dict(public={},removal_reasons=[dict(rule="8a",title="Short questions")]),
               triggers=[],unseen_media=False,incomplete=False)
    plan=dict(action="remove",rule="8a",quote=title,why="They need one console setting.")
    async def send(session,method,data):
        if method=="decisions":
            assert "8a" in data["input"][0]["content"]
            return dict(answers=[dict(type="predicate",name=k,probability=v) for k,v in scores.items()])
        response=plan if data["response_format"]["json_schema"]["name"]=="post_review" else dict(keys=[])
        return dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(response)))])
    scores={k:0 if k in ("account","scope","inflammatory","accusation") else .99 for k in mod.checks_for(dict(facts,card_review=True))}
    monkeypatch.setattr(mod,"request",send)
    extra=AsyncMock(return_value=None)
    result=asyncio.run(mod.assess("fake",facts,followup=extra))
    assert result["action"]=="review" and result["variant"]=="short_help"
    assert q.review_guidance(payload(advice=result)).startswith("Remove under Rule 8a and redirect")
    extra.assert_not_called()
    scores["short_help"]=.2
    assert "recommendation" not in asyncio.run(mod.assess("fake",facts,followup=extra))
    extra.assert_awaited_once()
    scores["short_help"]=.98
    plan.update(action="approve",rule="none",quote="")
    assert asyncio.run(mod.assess("fake",facts))["action"]=="review"


def test_context_second_read_is_bounded_and_does_not_inherit_first_verdict(monkeypatch):
    from reddit_mod_from_discord.discord_ui import post_advice as m
    from unittest.mock import AsyncMock
    from types import SimpleNamespace as Obj
    p=payload(title="A question",num_reports=2,num_comments=10)
    api=Obj(_call=AsyncMock(return_value=dict(post=p.fullname,title=p.title,
        replies=[dict(text="Same answer"),dict(text="I tested the original claim.")])))
    rt=Obj(setup_id=m.SECOND_GAME,reddit=api)
    store=Obj(reserve_advice=AsyncMock(return_value=True))
    rules=dict(removal_reasons=[dict(rule="3b"),dict(rule="4")],public={})
    facts=dict(community=m.SECOND_GAME,replies=["Same answer"],unseen_media=True,rules=rules)
    raw=dict(nsfw=False,is_self=False,url="https://i.redd.it/a.png")
    first=dict(action="review",rule=None,why="First read.")
    second=dict(action="remove",rule="4",why="Wrong game.")
    monkeypatch.setattr(m,"focus",AsyncMock(return_value=facts))
    read=AsyncMock(side_effect=[first,second])
    monkeypatch.setattr(m,"read_post",read)
    async def expand(selected):
        return await m.more_context(selected,rules,rt,store,p,raw)
    answer=asyncio.run(m.assess("fake",facts,followup=expand))
    api._call.assert_awaited_once_with("discussionEvidence",id=p.fullname,brief=True,followup=True)
    store.reserve_advice.assert_awaited_once()
    assert read.await_count==2 and read.await_args.kwargs["second"]
    assert read.await_args.args[1]["replies"]==["Same answer","I tested the original claim."]
    assert read.await_args.args[3]==[raw["url"]] and "First read" not in str(read.await_args.args[1])
    assert answer["action"]=="review" and answer["recommendation"]=="remove"
    assert not m.reconcile(dict(first,rule="3b"),second).get("recommendation")
    store.reserve_advice.return_value=False
    assert asyncio.run(expand(facts)) is None
    store.reserve_advice.return_value=True
    api._call.return_value["post"]="t3_changed"
    raw["nsfw"]=True
    assert asyncio.run(expand(facts)) is None
    read.side_effect=[first,TimeoutError()]
    raw["nsfw"]=False
    assert asyncio.run(m.assess("fake",facts,followup=expand))==first


def test_rule_two_shows_identity_vs_evidence_only_with_matching_media_checks():
    import json
    from reddit_mod_from_discord.discord_ui import post_advice as m,queue_guidance as q
    from reddit_mod_from_discord.discord_ui.report_view import reason_form,MessageRef
    from reddit_mod_from_discord.removal_reasons import RemovalReason,RemovalReasonSet
    from types import SimpleNamespace as Obj
    url="https://example.org/abcdefg/public.png"
    raw=dict(nsfw=False,is_self=False,url=url,gallery_urls=["https://external-preview.redd.it/preview.jpg?auto=webp&s="+"a"*40])
    assert m.evidence_images(raw,True)==raw["gallery_urls"]
    assert not m.evidence_images(raw,False)
    preview=raw["gallery_urls"][0]
    for change in (dict(nsfw=True),dict(parent_id="t3_abc"),dict(url=url+"?x"),
                   dict(gallery_urls=[raw["gallery_urls"][0].replace(".it/",".it.example/")]),dict(gallery_urls=[url,url])):
        assert not m.evidence_images(dict(raw,**change),True)
    facts=dict(title="Watch out for this scam",body="",reports=["Accusations & Incitement","custom"],
               replies=["A comment"],report_rules={"accusations & incitement":"2"},
               rules=dict(public={},removal_reasons=[dict(rule="2a",title="Accusations require media evidence")]))
    async def run():
        findings=iter(["identity_only","event","identity_only","identity_only"])
        async def call(method,**kwargs):
            assert kwargs["messages"][1]["content"][1]["image_url"]["url"]==preview
            return dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(dict(finding=next(findings)))))])
        assert m.accusation_report(facts)
        assert not m.accusation_report(dict(facts,report_rules={}))
        assert "recommendation" not in await m.accusation_advice(call,facts,[preview])
        result=m.reconcile(None,await m.accusation_advice(call,facts,[preview]))
        p=payload(advice=result,user_reports=facts["reports"])
        assert result["action"]=="review" and q.review_guidance(p).startswith("Remove under Rule 2a")
        p.score=501
        assert not q.suggests_removal(p)
        p.score=2
        reasons=RemovalReasonSet(source="toolbox_wiki",header="",footer="",reasons=[
            RemovalReason(remove_posts=True,remove_comments=False,key="2a",title="Accusations require media evidence - TFT",text="Other"),
            RemovalReason(remove_posts=True,remove_comments=False,key="2a",title="Accusations require media evidence",text="Usual")])
        choice=q.matching_reason(reasons,p.kind,"2a",result)
        modal=reason_form(Obj(payload=p,reddit=None),MessageRef(1,2,3),reasons,choice,suggested=True)
        assert "general warning" in modal.body.default and choice.text=="Usual"
    asyncio.run(run())


def test_refreshed_shortcut_opens_visible_rule_even_with_old_picker_callback(monkeypatch):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet
    async def run():
        service = AsyncMock()
        rule = RemovalReason("1d","Path of Exile account issues","Please contact support.",True,False)
        service.fetch_removal_reasons.return_value = RemovalReasonSet("toolbox_wiki","","",[rule])
        fresh = payload(removed_by_category="reddit", advice=dict(rule="1d",action="review",recommendation="remove",why="Account"))
        row = Obj(channel_id=12,guild_id=13,payload=fresh.to_dict())
        store = Obj(get_view=AsyncMock(return_value=row))
        old = ReportView(payload(),store,service,{42})
        monkeypatch.setattr(ReportView, "_ensure_mod", AsyncMock(return_value=True))
        button = next(b for b in old.children if b.custom_id=="rmd_explain")
        assert button.label=="Remove + reason…"
        actions = ReportView(fresh,store,service,{42})
        i = Obj(message=Obj(id=45,channel=Obj(id=12),components=[Obj(children=actions.children)]),
                guild=Obj(id=13),response=AsyncMock(),edit_original_response=AsyncMock())
        await button.callback(i)
        assert "contact support" in i.response.send_modal.await_args.args[0].body.default
        i.response.defer.assert_not_awaited()
        row.payload["handled"] = True
        await button.callback(i)
        i.response.send_modal.assert_awaited_once()
        i.response.send_message.assert_awaited_once()
        service.remove_item.assert_not_awaited()
    asyncio.run(run())


def test_inline_evidence_requires_a_complete_native_set_and_safe_post():
    from reddit_mod_from_discord.discord_ui import post_advice as m
    body='![img](abc1234567890 "Before")\n\n![img](def1234567890)\nWhat unlocks the next door?'
    raw=dict(body=body,is_self=True,nsfw=False)
    assert m.evidence_images(raw,False)==["https://i.redd.it/abc1234567890.png","https://i.redd.it/def1234567890.png"]
    for change in (dict(nsfw=True),dict(nsfw=None),dict(is_video=True),dict(parent_id="t3_other"),
                   dict(body=body+"\n![img](broken)"),dict(body=body+"\nhttps://example.org"),
                   dict(body=body+"\n"+body),dict(body=body+"\n![video](test)"),
                   dict(gallery_urls=["https://i.redd.it/other.png"])):
        assert not m.evidence_images(dict(raw,**change),False)


def test_inline_gameplay_question_has_no_pricing_assumption_or_automatic_action():
    from reddit_mod_from_discord.discord_ui import post_advice as m
    from reddit_mod_from_discord.discord_ui.queue_guidance import review_guidance
    title="Which key opens this door?"
    facts=dict(community=m.SECOND_GAME,title=title,body="",reports=[],unseen_media=True,incomplete=False,
               rules=dict(public={},removal_reasons=[dict(rule="8a",title="Short question")]))
    plan=dict(action="remove",rule="8a",why="They need a single key to open the door.",quote=title)
    checks=[dict(name=k,type="predicate",probability=.01 if k in ("account","accusation","inflammatory","scope") else .99)
            for k in m.checks_for(facts)]
    first=m.choose(facts,plan,checks)
    assert m.needs_context(first,facts) and "price" not in first["why"]
    second=m.choose(dict(facts,unseen_media=False),plan,checks)
    final=m.reconcile(first,dict(second,image_reviewed=True))
    assert final["action"]=="review" and final["variant"]=="short_help"
    assert "Questions Thread" in review_guidance(payload(advice=final))


def test_advice_and_controls_agree_with_multiple_reports_or_unavailable_notices():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    advice=dict(action="review",rule="8a",recommendation="remove",why="They need one setting.")
    v=view_for(advice=advice,user_reports=["General", "Other"])
    button=next(b for b in v.children if getattr(b,"label",None)=="Remove under Rule 8a…")
    assert button.style==discord.ButtonStyle.primary
    assert any(f.value.startswith("Remove under Rule 8a") for f in build_report_embed(v.payload).fields)
    v=view_for(advice=dict(advice,manual_notice=True))
    assert "Remove under Rule 8a…" not in labels(v) and "Remove + reason…" in labels(v)
    assert any("Remove + reason…" in f.value for f in build_report_embed(v.payload).fields)
    v=view_for(advice=dict(action="review",recommendation="approve",why="The fix is documented.",rule=None))
    assert v.approve_button.style==discord.ButtonStyle.success
    assert any(f.value.startswith("Approve") for f in build_report_embed(v.payload).fields)


def test_verifier_gets_each_native_panel_in_order():
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as m
    facts=dict(rules=dict(removal_reasons=[],public={}))
    urls=["https://i.redd.it/abc1234567890.png","https://i.redd.it/def1234567890.png"]
    call=AsyncMock()
    asyncio.run(m.verify(call,facts,dict(rule="none"),facts["rules"],images=urls))
    content=call.await_args.kwargs["input"][0]["content"]
    assert content[0]["type"]=="input_text"
    assert [item["image_url"] for item in content[1:]]==urls


def test_missing_inline_panel_gets_one_text_review_without_approval(monkeypatch):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    import time
    from reddit_mod_from_discord.discord_ui import post_advice as m
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS",m.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY","sample")
    p=payload(created_utc=time.time(),num_reports=0,removed_by_category="automod_filtered")
    raw=dict(body='![img](abc1234567890)',is_self=True,nsfw=False)
    rt=Obj(setup_id=m.SECOND_GAME,reddit=Obj(review_state=AsyncMock(return_value=raw),review_item=lambda _:p))
    store=Obj(reserve_advice=AsyncMock(return_value=True))
    rules=dict(removal_reasons=[dict(rule="8a",title="Short questions")],public={})
    monkeypatch.setattr(m,"current_rules",AsyncMock(return_value=rules))
    read=AsyncMock(side_effect=[TimeoutError(),dict(action="approve",why="The text looks fine.",rule=None)])
    monkeypatch.setattr(m,"assess",read)
    asyncio.run(m.enrich(p,rt,store))
    assert read.await_count==2 and read.await_args.args[1]["unseen_media"]
    assert p.advice["action"]=="review" and not p.advice.get("recommendation")
    assert not m.missing_review(p,rt)


def test_visual_help_uses_verified_intent_without_guessing_the_solution():
    from reddit_mod_from_discord.discord_ui import post_advice as m
    facts=dict(title="Locked gate",body="Which key?",community=m.SECOND_GAME,reports=[],
               rules=dict(removal_reasons=[dict(rule="8a")]),triggers=["Crowd Control"],visual_help=True)
    fallback=dict(action="review",rule="8a",why="Original proposal")
    def review(**scores):
        values=dict(simple=.98,progress=.99,setting=.01,short_help=.95,relevant=.99,decisive=.95)
        values.update(scores)
        return m.visual_help(facts,[dict(name=k,probability=v) for k,v in values.items()],fallback)
    assert "progress" in m.checks_for(facts)
    result=review()
    assert result["action"]=="review" and result["recommendation"]=="remove"
    assert "unlock" in result["why"] and "key" not in result["why"]
    for change in (dict(simple=.6),dict(account=.8),dict(setting=.97),dict(short_help=.4)):
        assert not review(**change).get("recommendation")
    assert "setting" in review(progress=.02,setting=.95)["why"]
    for change in (dict(reports=["something else"]),dict(triggers=["possible abuse"]),
                   dict(unseen_media=True),dict(incomplete=True),dict(original=dict(title="original"))):
        original=facts.copy()
        facts.update(change)
        assert review()==fallback
        facts.clear()
        facts.update(original)


def test_notice_waits_through_ignored_hold_and_read_errors_without_resending(monkeypatch):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock, Mock
    from reddit_mod_from_discord.discord_ui import report_view as m

    async def run():
        p=payload(setup_id="sample",removed_by_category="reddit")
        service=AsyncMock()
        store=AsyncMock()
        store.get_view.return_value=Obj(payload=p.to_dict(),guild_id=5,channel_id=4)
        view=ReportView(p,store,service,{1})
        view.ensure_mod_from_modal=AsyncMock(return_value=True)
        view._apply_message_update=AsyncMock()
        view._log_action_timing=Mock()
        seen=[]
        async def edit(**kwargs):
            seen.append(labels(kwargs["view"]))
        view._fetch_message_for_ref=AsyncMock(return_value=Obj(edit=edit))
        interaction=Obj(guild_id=5,channel_id=4,response=AsyncMock(),followup=AsyncMock(),user="mod")
        form=m.RemovalMessageModal(view,m.MessageRef(3,4,5))
        form.body._value="Please use the daily thread."
        pending=dict(removed=False,approved=False,reports_ignored=True,removed_by_category=None)
        service.refresh_state.side_effect=[pending,TimeoutError(),dict(pending,removed=True,removed_by_category="reddit"),
            pending,pending,dict(pending,removed=True,removed_by_category="moderator")]
        sleep=AsyncMock()
        monkeypatch.setattr(m.asyncio,"sleep",sleep)
        await form.on_submit(interaction)
        assert sum(c.args[0] for c in sleep.await_args_list)==40
        assert seen==[["Notice sent · confirming removal…","Open on Reddit"]]
        assert p.handled and not view._pending and "Mark Unhandled" in labels(view)
        interaction.followup.send.assert_not_awaited()
        service.send_removal_message.assert_awaited_once()
        service.set_ignore_reports.assert_awaited_once()
        view._apply_message_update.assert_awaited_once()
    asyncio.run(run())


def test_late_confirmation_does_not_overwrite_a_reopened_card(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from types import SimpleNamespace as Obj
    from reddit_mod_from_discord.discord_ui import report_view as m
    async def run():
        view=ReportView(payload(),store=None,reddit=None,allowed_role_ids=set())
        view.reddit=AsyncMock()
        view.store=AsyncMock()
        view.store.get_view.return_value=Obj(payload=dict(view.payload.to_dict(),reopened_at=35.0))
        view.reddit.refresh_state.side_effect=[TimeoutError(),dict(removed=True,approved=False,removed_by_category="moderator")]
        view._fetch_message_for_ref=AsyncMock(return_value=None)
        view._apply_message_update=AsyncMock()
        view._notify_failure=AsyncMock()
        monkeypatch.setattr(m,"_CONFIRM_DELAYS",(0,0))
        await view.complete_modal_action(Mock(),m.MessageRef(1,2,3),"sent",notice=True)
        view._apply_message_update.assert_not_awaited()
        view._notify_failure.assert_not_awaited()
    asyncio.run(run())


def test_cached_reports_can_guide_a_hold_review_but_cannot_clear_it(monkeypatch):
    import time
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as a, queue_guidance as q
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", "sample")
    monkeypatch.setenv("MAIL_ADVICE_KEY", "sample")
    p = payload(created_utc=time.time(), num_reports=5, removed_by_category="automod_filtered",
                user_reports=["Wrong game x2"])
    fresh = payload(**dict(p.to_dict(), num_reports=-1, user_reports=[]))
    api = Obj(review_state=AsyncMock(return_value=dict(body=p.snippet, is_self=True)),
              review_item=lambda _: fresh)
    rt = Obj(setup_id="sample", reddit=api)
    store = Obj(reserve_advice=AsyncMock(return_value=True))
    rules = dict(removal_reasons=[dict(rule="4", title="Content must feature the game")], public={})
    monkeypatch.setattr(a, "current_rules", AsyncMock(return_value=rules))
    review = AsyncMock(return_value=dict(action="review", recommendation="approve", rule=None, why="Seems fine."))
    monkeypatch.setattr(a, "assess", review)
    asyncio.run(a.enrich(p, rt, store))
    facts = review.await_args.args[1]
    assert facts["reports"] == ["wrong game"] and facts["earlier_reports"]
    assert "independent" in a.checks_for(facts)["supported"]
    assert p.advice["action"] == "review" and not q.suggests_approval(p)
    assert not q.suggests_removal(p)
    review.return_value = dict(action="remove", rule="4", why="Only the sequel features this boss.", quote="Example boss")
    asyncio.run(a.enrich(p, rt, store))
    assert p.advice["action"] == "review" and q.suggests_removal(p)
    assert not a.missing_review(p, rt)


def test_failed_post_read_can_recover_once_on_a_later_refresh(monkeypatch):
    import time
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as a
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", "sample")
    monkeypatch.setenv("MAIL_ADVICE_KEY", "sample")
    now = time.time()
    p = payload(created_utc=now-100, num_reports=0, removed_by_category="automod_filtered")
    api = Obj(review_state=AsyncMock(side_effect=TimeoutError))
    rt = Obj(setup_id="sample", reddit=api)
    store = Obj(reserve_advice=AsyncMock(return_value=True))
    asyncio.run(a.enrich(p, rt, store))
    assert not a.missing_review(p, rt)
    monkeypatch.setattr(a.time, "time", lambda: now+90)
    assert a.missing_review(p, rt)
    asyncio.run(a.enrich(p, rt, store, retry=True))
    assert not a.missing_review(p, rt)
    store.reserve_advice.assert_not_awaited()


def test_reopened_removed_post_explains_the_available_notice():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    advice = dict(action="review", recommendation="remove", rule="8a", why="A short question.")
    for manual, button in [(False, "Rule 8a notice…"), (True, "Add reason…")]:
        view = view_for(removed=True, removed_by_category="moderator", advice=dict(advice, manual_notice=manual))
        assert button in labels(view)
        def message():
            return next(f.value for f in build_report_embed(view.payload).fields if f.name=="Suggested action")
        assert button in message() and "Remove under" not in message()
        view.payload.action_log = ["12:31 UTC - Moderator: sent the removal notice · Rule 8a"]
        assert "Mark Handled" in message() and "notice…" not in message()
        view.payload.action_log = ["12:31 UTC - u/example: addremovalreason [modlog]"]
        assert "added a reason" in message() and "We sent" not in message()


def test_question_redirect_link_is_scoped_to_the_chosen_removal():
    from types import SimpleNamespace
    from reddit_mod_from_discord.discord_ui import post_advice
    from reddit_mod_from_discord.discord_ui.report_view import reason_form, MessageRef
    from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet

    async def run():
        settings = SimpleNamespace(devvit_removal_messages=True)
        ref = MessageRef(1, 2, 3)
        for community in (post_advice.FIRST_GAME, post_advice.SECOND_GAME):
            post = payload(subreddit=community)
            view = ReportView(post, None, SimpleNamespace(settings=settings), {1})
            dest = f"https://www.reddit.com/r/{community}/search?q=Questions+Thread&sort=new"
            reason = RemovalReason("8a", "Short question", f"Try [here]({dest}).", True, False)
            rules = RemovalReasonSet("toolbox_wiki", "Intro", "Footer", [reason])

            def draft(suggested=False):
                return reason_form(view, ref, rules, reason, suggested=suggested).body.default

            settings.devvit_removal_messages = True
            assert dest + "#question-t3_abc)" in draft()
            post.advice = {"variant": "short_help"}
            assert draft() == draft(True) and "#question-t3_abc)" in draft(True)
            post.advice = {"variant": "valuation"}
            assert "#question-" not in draft() + draft(True)
            post.advice = None
            post.removed, post.removed_by_category = True, "moderator"
            assert "#question-" not in draft()
            post.removed, post.removed_by_category = False, None
            settings.devvit_removal_messages = False
            assert "#question-" not in draft()
    asyncio.run(run())


def test_native_image_does_not_need_an_extra_context_slot(monkeypatch):
    import time
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as m
    url="https://i.redd.it/exampleabc123.jpeg"
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS",m.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY","sample")
    p=payload(created_utc=time.time(),num_reports=0,removed_by_category="automod_filtered",
              link_url=url,advice=dict(action="review",rule=None,why="Missing media",checked_evidence=True))
    raw=dict(body="",is_self=False,nsfw=False,url=url)
    rt=Obj(setup_id=m.SECOND_GAME,reddit=Obj(review_state=AsyncMock(return_value=raw),review_item=lambda _:p))
    store=Obj(reserve_advice=AsyncMock(side_effect=lambda scope,**kwargs:scope.startswith("post:")))
    rules=dict(removal_reasons=[dict(rule="5",title="Screenshots")],public={})
    monkeypatch.setattr(m,"current_rules",AsyncMock(return_value=rules))
    read=AsyncMock(return_value=dict(action="review",rule="5",why="A photo of a monitor.",image_reviewed=True))
    monkeypatch.setattr(m,"assess",read)
    assert m.missing_review(p,rt)
    asyncio.run(m.enrich(p,rt,store))
    store.reserve_advice.assert_awaited_once()
    assert read.await_args.kwargs["images"]==[url] and not read.await_args.args[1]["unseen_media"]
    assert p.advice["image_reviewed"] and not m.missing_review(p,rt)
    for update in [dict(nsfw=True), dict(is_video=True), dict(parent_id="t3_x"),
                   dict(url="https://example.org/photo.jpg"), dict(body="[removed]"),
                   dict(gallery_urls=[url,url])]:
        assert not m.evidence_images(dict(raw,**update),False)


def test_unverified_image_ruling_can_retain_corroborated_observations(monkeypatch):
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as m

    url="https://i.redd.it/exampleabc123.jpg"
    facts=dict(title="How long?",body="",community=m.SECOND_GAME,reports=[],rules={},unseen_media=False)
    observation="The screen says the auction ends in thirty seconds."
    summary="The auction timer has thirty seconds left."
    async def focus(call,data):
        assert data["visual_context"]==observation
        return data
    monkeypatch.setattr(m,"focus",focus)
    monkeypatch.setattr(m,"game_scope",AsyncMock(return_value=None))
    def answer(text):
        return dict(choices=[dict(finish_reason="stop",message=dict(content=text))])
    for score in (1,.01):
        read=AsyncMock(side_effect=ValueError("missing evidence") if score==1 else None,return_value=None)
        monkeypatch.setattr(m,"read_post",read)
        api=AsyncMock(side_effect=[answer(observation),answer(summary),
            dict(answers=[dict(type="predicate",name="grounded",probability=score)])])
        monkeypatch.setattr(m,"request",api)
        result=asyncio.run(m.assess("dummy",facts,images=[url]))
        assert api.await_args_list[0].args[2]["messages"][1]["content"][0]["image_url"]==dict(url=url,detail="high")
        assert read.await_args.args[-1]==[url]
        if score==1:
            assert result==dict(action="review",rule=None,why=summary,image_reviewed=True)
        else:
            assert result is None


def test_visual_verdict_survives_as_a_suggestion_without_enabling_automation():
    import json
    from reddit_mod_from_discord.discord_ui import post_advice as m
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed

    title="Chat restricted until tomorrow"
    for sub in (m.FIRST_GAME,m.SECOND_GAME):
        for remove in (True,False):
            facts=m.with_policy(dict(community=sub,body="",reports=[],incomplete=False,unseen_media=False,
                title=title if remove else "How chat controls have evolved",
                rules=dict(public={},removal_reasons=[dict(rule="1d")])))
            assert "mute" in facts["account_policy"]
            async def call(method,**payload):
                if method=="decisions":
                    assert "mute" in next(q for q in payload["questions"] if q["name"]=="account")["instructions"]
                    scores=dict(account=.99 if remove else .01,scope=.01,accusation=0,inflammatory=0,sequel=0)
                    return dict(answers=[dict(type="predicate",name=q["name"],probability=scores.get(q["name"],.99))
                                         for q in payload["questions"]])
                answer=(dict(action="remove",rule="1d",why="Only support can review their chat penalty.",quote=title)
                        if remove else dict(action="approve",rule="none",why="They compare chat settings across seasons.",quote=""))
                return dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(answer)))])
            result=asyncio.run(m.read_post(call,facts,facts["rules"],["https://i.redd.it/example123.png"]))
            assert result["action"]=="review" and result["image_reviewed"] and "quote" not in result
            assert result["recommendation"]==("remove" if remove else "approve")
            v=view_for(advice=result,title=facts["title"],num_reports=0,removed_by_category="automod_filtered")
            fields={field.name:field.value for field in build_report_embed(v.payload).fields}
            assert "Decision needed" not in fields
            assert fields["Suggested action"].startswith("Remove under Rule 1d" if remove else "Approve")
            assert ("Remove under Rule 1d…" in labels(v))==remove
            assert "Remove + reason…" in labels(v)


def test_visual_mute_requires_personal_case_and_real_game_notice(monkeypatch):
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as m
    import time
    from types import SimpleNamespace
    facts=dict(community=m.SECOND_GAME,title="A chat issue",body="",unseen_media=False,incomplete=False,
               rules=dict(removal_reasons=[dict(rule="1d")]),triggers=["Account filter"])
    fallback=dict(action="review",rule=None,why="Audio controls are shown.",image_reviewed=True)
    for notice,personal in ((.99,.99),(.98,.1),(.01,.99)):
        check=AsyncMock(return_value=dict(notice=notice,personal=personal))
        monkeypatch.setattr(m,"check_decision_from_post",check)
        r=asyncio.run(m.visual_summary(None,facts,"System notification",fallback))
        assert "triggers" not in check.await_args.args[1]
        if min(notice,personal)<.9:
            assert r==fallback
        else:
            assert r["action"]=="review" and r["rule"]=="1d" and r["recommendation"]=="remove"
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS",m.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY","sample")
    rt=SimpleNamespace(setup_id=m.SECOND_GAME)
    p=payload(advice=fallback,num_reports=0,created_utc=time.time(),removed_by_category="automod_filtered")
    assert m.missing_review(p,rt)
    p.advice["checked_visual_action"]=True
    assert not m.missing_review(p,rt)


def test_review_clicks_require_grounding_and_do_not_authorize_execution():
    from reddit_mod_from_discord.discord_ui import post_advice as a
    facts=dict(community=a.SECOND_GAME,rules=dict(removal_reasons=[dict(rule="8a")]))
    fallback=dict(action="review",rule="8a",why="Decide whether it is a question.")
    plan=dict(action="remove",rule="8a",quote="Which skill",why="They need one gem for their build.")
    scores=dict(covered=.98,supported=.96,relevant=.96,advice=.97,short_help=.97)
    def review(data,plan,base,**updates):
        return a.card_advice(data,plan,[dict(type="predicate",name=k,probability=v)
                             for k,v in dict(scores,**updates).items()],base)
    decision=review(facts,plan,fallback)
    assert decision["action"]=="review" and decision["recommendation"]=="remove"
    assert decision["variant"]=="short_help"
    for patch in [dict(covered=.1),dict(supported=.2),dict(short_help=.01),dict(account=.95)]:
        assert not review(facts,plan,fallback,**patch).get("recommendation")
    assert not review(dict(facts,unseen_media=True),plan,fallback).get("recommendation")
    approve=dict(action="approve",rule="none",quote="",why="They discuss enforcement in general.")
    result=review(facts,approve,dict(fallback,rule=None),short_help=.01)
    assert result["action"]=="review" and result["recommendation"]=="approve"


def test_clear_joke_can_show_approve_without_asking_for_evidence():
    from reddit_mod_from_discord.discord_ui import post_advice as a,queue_guidance as q
    scores=dict(covered=.99,supported=.98,relevant=.97,advice=.98,no_claim=.98)
    plan=dict(action="approve",rule="none",why="The punchline explains the headline.",quote="")
    def decide():
        return a.card_advice(dict(claim_report=True),plan,
            [dict(type="predicate",name=k,probability=v) for k,v in scores.items()],dict(plan,rule=None))
    v=view_for(user_reports=["Misinformation"],advice=decide())
    assert v.payload.advice["action"]=="review"
    assert q.review_guidance(v.payload).startswith("Approve")
    assert v.approve_button.style==discord.ButtonStyle.success
    assert "Ask for evidence…" not in labels(v)
    scores["no_claim"]=.02
    unresolved=view_for(user_reports=["Misinformation"],advice=decide())
    assert not q.suggests_approval(unresolved.payload)
    assert "Ask for evidence…" in labels(unresolved)


def test_creation_report_only_rechecks_once_as_replies_arrive():
    from reddit_mod_from_discord.discord_ui import post_advice as a
    p=payload(advice=dict(creation_checked=True),num_comments=3)
    assert not a.new_author_evidence(p,3)
    assert a.new_author_evidence(p,4)
    p.advice["author_rechecked"]=True
    assert not a.new_author_evidence(p,7)


def test_crafting_decision_keeps_native_image_review():
    from reddit_mod_from_discord.discord_ui import post_advice as a
    raw=dict(title="Is this worth upgrading?",body="",nsfw=False,is_self=False,url="https://i.redd.it/item.png")
    assert not a.pricing_images(raw)
    assert a.evidence_images(raw,False)==[raw["url"]]
    assert a.pricing_images(dict(raw,title="What is this worth?"))


def test_independent_card_check_keeps_cases_separate(monkeypatch):
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as a
    facts=dict(community=a.SECOND_GAME,title="A drawing",body="",reports=["Creation disclosure"],
               creation_report=True,rules=dict(removal_reasons=[dict(rule="11")]))
    check=AsyncMock(return_value={"generated":.99,"insufficient":.99})
    monkeypatch.setattr(a,"check_decision_from_post",check)
    def run(data):
        return asyncio.run(a.focused_card(None,data,["https://i.redd.it/scene.png"],None))
    assert not run(facts).get("recommendation")
    own=dict(facts,author_replies=["This is the prompt I used for the whole picture."])
    assert run(own)["recommendation"]=="remove"
    assert "author_replies" in check.await_args.args[1]
    check.return_value={"generated":.99,"insufficient":.1}
    assert not run(own).get("recommendation")
    assert run(dict(own,incomplete=True)) is None
    visual=dict(community=a.SECOND_GAME,title="What happened?",reports=[],rules=dict(removal_reasons=[dict(rule="8a")]))
    check.return_value={"gag":.98,"harmless":.98,"help":.1,"focused":.1}
    result=run(visual)
    assert result["recommendation"]=="approve" and result["action"]=="review"
    check.return_value.update(help=.99,focused=.99)
    assert run(visual) is None
    assert run(dict(visual,reports=["Abuse"])) is None


def test_focused_second_read_only_advises_on_clear_scope(monkeypatch):
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.discord_ui import post_advice as a
    facts=dict(community=a.FIRST_GAME,title="Returning player",body="",reports=["Scope"],
               report_rules={"Scope":"4"},rules=dict(removal_reasons=[dict(rule="4")]),
               original=dict(community=a.SECOND_GAME,title="Choosing a class",body="Which class should I use?"))
    check=AsyncMock()
    monkeypatch.setattr(a,"check_decision_from_post",check)
    def check_case(**scores):
        check.return_value=scores
        return asyncio.run(a.focused_card(None,facts,[],None))
    case=check_case(subject=.82,background=.02,request=.99,destination=.6)
    assert case["action"]=="review" and case["recommendation"]=="remove" and case["rule"]=="4"
    assert not check_case(subject=.01,background=.01,request=.01,destination=.01).get("recommendation")
    facts.pop("original")
    facts.update(reports=[],triggers=["Possible accusation"])
    assert check_case(enforcement=.98,civil=.1) is None
    case=check_case(enforcement=.98,civil=.99)
    assert case["action"]=="review" and case["recommendation"]=="approve"
    facts.update(claim_report=True,reports=["Misinformation"])
    assert check_case(humor=.01,harmless=.98,allowed=.98) is None
    case=check_case(humor=.99,harmless=.98,allowed=.98)
    assert case["claim_cleared"] and case["action"]=="review"


def test_held_discussion_with_links_retries_text_once_and_keeps_checked_advice(monkeypatch):
    from types import SimpleNamespace as Obj
    from unittest.mock import AsyncMock
    import time
    from reddit_mod_from_discord.discord_ui import post_advice as m
    from reddit_mod_from_discord.discord_ui.queue_guidance import suggests_approval

    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS",m.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY","sample")
    p=payload(created_utc=time.time(),num_reports=0,removed_by_category="reddit",subreddit=m.SECOND_GAME)
    p.advice=dict(action="review",rule=None,why="Check the media before deciding. I could only read the text.")
    raw=dict(body="These bosses share the same arena. https://example.org/clip\n![img](abc1234567890)",
             nsfw=False,is_self=True)
    rt=Obj(setup_id=m.SECOND_GAME,reddit=Obj(review_state=AsyncMock(return_value=raw),review_item=lambda _:p))
    store=Obj(reserve_advice=AsyncMock(return_value=True))
    rules=dict(removal_reasons=[dict(rule="8a",title="Quick question")],public={})
    monkeypatch.setattr(m,"current_rules",AsyncMock(return_value=rules))
    check=AsyncMock(side_effect=[TimeoutError(),dict(action="review",recommendation="approve",rule=None,
        text_checked=True,why="They compare two arenas and explain why they feel too similar.")])
    monkeypatch.setattr(m,"assess",check)
    assert m.missing_review(p,rt)
    asyncio.run(m.enrich(p,rt,store))
    assert check.call_args_list[0].kwargs["images"]==["https://i.redd.it/abc1234567890.png"]
    assert check.await_args.args[1]["references"] and check.await_args.args[1]["unseen_media"]
    assert p.advice["action"]=="review" and suggests_approval(p)
    assert not m.missing_review(p,rt)


def test_uncited_linked_feedback_gets_one_new_read(monkeypatch):
    import time
    from types import SimpleNamespace
    from reddit_mod_from_discord.discord_ui import post_advice as m
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS",m.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY","sample")
    p=payload(created_utc=time.time(),num_reports=0,removed_by_category="reddit",subreddit=m.SECOND_GAME)
    rt=SimpleNamespace(setup_id=m.SECOND_GAME)
    p.advice=dict(action="review",rule="3b",text_checked=True,checked_references=True)
    assert m.missing_review(p,rt)
    p.advice["checked_references"]=2
    assert not m.missing_review(p,rt)
    p.advice.update(checked_references=True,quote="a cited issue")
    assert not m.missing_review(p,rt)
