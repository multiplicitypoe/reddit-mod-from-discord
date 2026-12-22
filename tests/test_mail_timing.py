"""Members write while filters and automatic approvals are still catching up."""
import asyncio
import os
import sys
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import mail_advice, mail_cards  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail import add_history  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail_plan import crossed_approval, plan_for  # noqa: E402

HELD = "2026-12-22 19:37 UTC - u/reddit: removelink [modlog] (Reputation Filter)"
UP = "2026-12-22 19:44 UTC - u/poe-mod-bot-2: approvelink [modlog] (unspam)"


def mail(text="Not sure why my post was removed. Please approve it, my Chaos Orb is lonely.", *, at="2026-12-22T19:42:11.664000+00:00",
         log=(HELD, UP), linked=False, **kw):
    item = dict(id="t3_a", label="Rip Mageblood", status="approved", linked=linked, excerpt="", differentAuthor=False)
    thread = dict(dict(id="x", subject="Post removed", member="exile", canReply=True, single=True, community="pathofexile2",
                       revision="1/1/m/t3_a:approved:1", messages=[dict(mod=False, date=at, text=text)], context=[item]), **kw)
    asyncio.run(add_history(Obj(list_modlog_entries=AsyncMock(return_value=list(log))), "pathofexile2", thread))
    return thread


def test_a_post_approved_while_they_wrote_gets_a_ready_reply():
    thread = mail()
    assert thread["context"][0]["timeline"] == ["held by Reddit’s reputation filter 5 minutes before they wrote", "approved 2 minutes after they wrote"]
    plan = plan_for(thread)
    assert "approved 2 minutes later" in plan.why and "timing fits" in plan.why
    assert plan.draft.startswith("Hey! Sorry your post got caught in Reddit’s filters.") and "redd.it/a" in plan.draft and plan.close


def test_a_second_question_is_pointed_out():
    plan = plan_for(mail("My post was removed, what's the rule on trade screenshots?"))
    assert "answer their other question" in plan.why and plan.draft and not plan.close
    assert "other question" not in plan_for(mail("Can you approve my post? If it doesn't violate any rules of course")).why


def test_the_order_of_events_beats_an_unrelated_check():
    proposal = dict(action="answer", why="The divine orb post is up.", reply="Your other post is approved.")
    checks = dict(grounded=.95, reply=.95, resolve=.95, account=.95, approval_only=.31)
    assert "approved 2 minutes later" in mail_advice.choose(mail(), proposal, checks).why
    assert mail_advice.choose(mail("Approve my post, and also my flair is broken"), proposal, dict(checks, approval_only=.05)).draft == proposal["reply"]


def test_an_approval_just_before_they_sent_it_counts_too():
    assert "approved 6 minutes before they sent this" in plan_for(mail(at="2026-12-22T19:50:30+00:00")).why
    assert crossed_approval(mail(at="2026-12-22T21:30:00+00:00")) is None


def test_a_follow_up_about_a_second_post_is_not_tied_to_the_first():
    earlier = [dict(mod=False, date="2026-12-22T19:06:00+00:00", text="Why was my post removed?"),
               dict(mod=True, date="2026-12-22T19:13:00+00:00", text="Approved it!")]
    now = dict(mod=False, date="2026-12-22T19:42:00+00:00", text="Can you approve this one? https://www.reddit.com/r/PathOfExile2/comments/a/")
    thread = mail(linked=True, single=False, messages=earlier + [now], sources=[dict(id="t3_b", status="approved", linked=True, label="First divine")])
    assert "approved 2 minutes later" in plan_for(thread).why and "timing fits" not in plan_for(thread).why


def test_timing_never_guesses_when_it_does_not_fit():
    assert crossed_approval(mail("How do I get flair?", subject="Flair")) is None
    assert crossed_approval(mail("Is https://redd.it/zzz removed? That's my post")) is None
    # Removed again, or never held before they wrote.
    assert crossed_approval(mail(log=(HELD, UP, "2026-12-22 19:50 UTC - u/mod: removelink [modlog] (remove)"))) is None
    assert crossed_approval(mail(log=(HELD.replace("19:37", "19:43"), UP))) is None
    assert crossed_approval(mail(log=(UP,))) is None
    assert "timeline" not in mail(at=None)["context"][0]


def test_the_reviewer_sees_the_order_of_events():
    facts = mail_advice.evidence(mail(), [])
    assert facts["items"][0]["timeline"][-1] == "approved 2 minutes after they wrote"


def test_open_modmail_refreshes_when_its_post_changes():
    rows = [dict(cid="mine", answered=0, revision="1/1/m/t3_b:removed:1,t3_a:filtered:1"), dict(cid="done", answered=1, revision="1/1/m/t3_a:filtered:1"),
            dict(cid="other", answered=0, revision="1/1/m/t3_ab:filtered:1")]
    rt = Obj(setup_id="pathofexile2", settings=Obj(discord_mail_channel_id=5))
    cards = mail_cards.MailCards(Obj(store=Obj(tracked_mail=AsyncMock(return_value=rows))))
    cards.refresh = AsyncMock()
    asyncio.run(cards.posts_changed(rt, "guild", {"t3_a"}))
    assert [c.args[2] for c in cards.refresh.await_args_list] == ["mine"]


def test_a_new_approval_in_the_log_refreshes_open_modmail():
    from reddit_mod_from_discord.bot import RedditModBot

    async def go():
        entries = [("t3_a", 20.0, UP), ("t3_b", 21.0, "2026-12-22 19:45 UTC - u/mod: lock [modlog]")]
        bot = Obj(settings=Obj(demo_mode=False), get_guild=lambda _: "guild", mail_cards=Obj(posts_changed=AsyncMock()),
                  store=Obj(get_modlog_state=AsyncMock(return_value=10.0), save_modlog_entries=AsyncMock(), update_modlog_state=AsyncMock()))
        rt = Obj(setup_id="pathofexile2", guild_id=1, modlog_disabled=False, reddit=Obj(fetch_recent_modlog_entries=AsyncMock(return_value=entries)),
                 settings=Obj(modlog_fetch_limit=50, reddit_subreddit="PathOfExile2", modlog_max_age_days=0))
        await RedditModBot._refresh_modlog_cache(bot, rt)
        await asyncio.sleep(0)
        bot.mail_cards.posts_changed.assert_awaited_once_with(rt, "guild", {"t3_a"})
    asyncio.run(go())
