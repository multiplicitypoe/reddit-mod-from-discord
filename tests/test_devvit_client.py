import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.acting import acting_discord_user  # noqa: E402
from reddit_mod_from_discord.devvit_client import DevvitApiError, DevvitRedditService, NoLinkedRedditMod  # noqa: E402

POST = {
    "name": "t3_p1", "kind": "submission", "subreddit": "examplesub", "author": "Carol_Example",
    "permalink": "/r/examplesub/comments/p1/a/", "title": "Nobody gave   Carol a color", "body": "see title",
    "url": "https://i.redd.it/abc.png", "thumbnail": None, "is_self": False, "num_comments": 4,
    "num_reports": 2, "user_reports": ["Spam", "Rule 1"], "mod_reports": [["look", "somemod"]],
    "created_utc": 2000.0, "locked": False, "ignore_reports": False, "removed": False, "approved": False,
    "parent_id": None,
}
COMMENT = dict(POST, name="t1_c1", kind="comment", body="hello", url=None, num_comments=None, created_utc=1000.0)


def run(coro_fn, responses, settings_extra=None, fallback=None, acting=42):
    """Serve the given op -> response map on localhost and run coro_fn(service)."""
    calls = []

    async def handler(request):
        assert request.headers.get("Authorization") == "Bearer devvit_at_test"
        body = await request.json()
        calls.append(body)
        status, payload = responses.get(body["op"], (200, {}))
        if isinstance(status, list):  # a different answer for each try
            status, payload = status.pop(0), payload.pop(0)
        return web.json_response(payload, status=status)

    async def main():
        app = web.Application()
        app.router.add_post("/external/rpc", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        values = dict(
            devvit_external_url=f"http://127.0.0.1:{port}/external/rpc", devvit_external_token="devvit_at_test",
            devvit_removal_messages=False, reddit_subreddit="examplesub", max_reports_per_poll=100,
            reddit_mod_accounts={42: "Erin_Example"},
        )
        acting_discord_user.set(acting)
        settings = SimpleNamespace(**{**values, **(settings_extra or {})})
        service = DevvitRedditService(settings, fallback=fallback)
        try:
            return await coro_fn(service)
        finally:
            await service.close()
            await runner.cleanup()

    return asyncio.run(main()), calls


def test_reports_become_report_items_oldest_first():
    items, _ = run(lambda s: s.fetch_reports(), {"reports": (200, {"items": [POST, COMMENT]})})
    assert [i.fullname for i in items] == ["t1_c1", "t3_p1"]
    post = items[1]
    assert post.kind == "submission"
    assert post.title == "Nobody gave Carol a color"
    assert post.num_reports == 3
    assert post.media_url == "https://i.redd.it/abc.png"
    assert post.permalink.startswith("https://www.reddit.com/r/examplesub/")
    assert items[0].kind == "comment"


def test_actions_are_sent_to_the_app():
    async def act(s):
        await s.approve_item("t3_p1")
        await s.remove_item("t1_c1", spam=True, mod_note=" rule 2 ")
        await s.set_lock("t3_p1", True)
        await s.set_ignore_reports("t3_p1", False)
        return await s.reply("t3_p1", "Removed", sticky=True, lock=False)

    link, calls = run(act, {"reply": (200, {"permalink": "/r/examplesub/comments/p1/a/r1/"})})
    assert [c["op"] for c in calls] == ["approve", "remove", "lock", "ignoreReports", "reply"]
    assert calls[1]["args"] == {"id": "t1_c1", "spam": True, "modNote": "rule 2", "actingMod": "Erin_Example"}
    assert all(c["args"]["actingMod"] == "Erin_Example" for c in calls)
    assert link == "https://www.reddit.com/r/examplesub/comments/p1/a/r1/"


def test_a_mod_without_a_linked_reddit_account_cant_act():
    for acting in (None, 7):
        with pytest.raises(NoLinkedRedditMod):
            _, calls = run(lambda s: s.approve_item("t3_p1"), {}, acting=acting)
    items, calls = run(lambda s: s.fetch_reports(), {"reports": (200, {"items": [POST]})}, acting=None)
    assert len(items) == 1 and "actingMod" not in calls[0]["args"]


def test_a_setup_without_mod_accounts_acts_as_before():
    _, calls = run(lambda s: s.approve_item("t3_p1"), {}, settings_extra={"reddit_mod_accounts": {}}, acting=None)
    assert calls[0]["args"] == {"id": "t3_p1"}


def test_a_refused_call_raises():
    with pytest.raises(DevvitApiError) as err:
        run(lambda s: s.approve_item("t3_other"), {"approve": (403, {"error": "t3_other is not in r/examplesub"})})
    assert err.value.status == 403


def test_a_failure_on_reddits_side_is_retried_once_for_safe_ops(monkeypatch):
    import reddit_mod_from_discord.devvit_client as mod
    monkeypatch.setattr(mod, "RETRY_DELAY_S", 0)
    items, calls = run(lambda s: s.fetch_reports(), {"reports": ([502, 200], [{"error": "app invocation failed"}, {"items": [POST]}])})
    assert len(items) == 1 and len(calls) == 2
    with pytest.raises(DevvitApiError):
        run(lambda s: s.reply("t3_p1", "hi", sticky=False, lock=False), {"reply": (502, {"error": "app invocation failed"})})


def test_removal_messages_use_the_data_api_while_it_is_available():
    fallback = SimpleNamespace(send_removal_message=AsyncMock())
    _, calls = run(lambda s: s.send_removal_message("t3_p1", "Rule 1", "Removed", "", True), {}, fallback=fallback)
    fallback.send_removal_message.assert_awaited_once()
    assert calls == []

    _, calls = run(
        lambda s: s.send_removal_message("t3_p1", "Rule 1", "Removed", "", True),
        {}, settings_extra={"devvit_removal_messages": True}, fallback=fallback,
    )
    assert [c["op"] for c in calls] == ["remove", "reply"]


def test_modlog_keeps_our_decisions_but_skips_our_other_actions():
    entries, _ = run(
        lambda s: s.fetch_recent_modlog_entries("examplesub", limit=10),
        {
            "whoami": (200, {"appUser": "Example-Modqueue"}),
            "modlog": (200, {"entries": [
                {"action": "ignorereports", "mod": "example-modqueue", "created_utc": 3010.0, "target_fullname": "t3_p1"},
                {"action": "removelink", "mod": "example-modqueue", "created_utc": 3000.0, "target_fullname": "t3_p1"},
                {"action": "approvecomment", "mod": "some_mod_123", "created_utc": 2000.0, "target_fullname": "t1_c1"},
                {"action": "banuser", "mod": "some_mod_123", "created_utc": 1500.0, "target_fullname": "t2_u1"},
            ]}),
        },
    )
    assert [e[0] for e in entries] == ["t3_p1","t1_c1"]
    assert "u/some_mod_123: approvecomment" in entries[1][2]


def test_setups_with_a_devvit_url_use_the_app():
    from reddit_mod_from_discord.bot import RedditModBot

    settings = SimpleNamespace(
        devvit_external_url="https://example.invalid/external/rpc", devvit_external_token="devvit_at_test",
        reddit_client_id=None, reddit_client_secret=None, reddit_refresh_token=None,
        reddit_username=None, reddit_password=None,
    )
    assert isinstance(RedditModBot._reddit_for(settings), DevvitRedditService)


def test_a_setup_can_bring_its_own_devvit_token(tmp_path, monkeypatch):
    import json

    from reddit_mod_from_discord.config import load_settings, resolve_settings

    config = tmp_path / "multi.json"
    config.write_text(json.dumps({
        "main": {"discord_guild_id": 1, "reddit_subreddit": "examplesub",
                 "devvit_external_url": "https://a.invalid/external/rpc"},
        "other": {"discord_guild_id": 2, "reddit_subreddit": "lyokofans",
                  "devvit_external_url": "https://b.invalid/external/rpc", "devvit_external_token": "devvit_at_other",
                  "reddit_mod_accounts": {"42": "u/Erin_Example"}},
    }))
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("DEVVIT_EXTERNAL_TOKEN", "devvit_at_main")
    monkeypatch.setenv("MULTI_SERVER_CONFIG_PATH", str(config))
    base = load_settings()
    tokens = {setup_id: resolve_settings(base, setup.overrides).devvit_external_token
              for setup_id, setup in base.multi_server_config.items()}
    assert tokens == {"main": "devvit_at_main", "other": "devvit_at_other"}
    accounts = {setup_id: resolve_settings(base, setup.overrides).reddit_mod_accounts
                for setup_id, setup in base.multi_server_config.items()}
    assert accounts == {"main": {}, "other": {42: "Erin_Example"}}


def test_hold_survives_both_read_paths_and_card_restore():
    from reddit_mod_from_discord.models import ReportViewPayload
    post = dict(POST, removed=True, removed_by_category="automod_filtered")
    items, _ = run(lambda s: s.fetch_reports(), {"reports": (200, {"items": [post]})})
    data = ReportViewPayload.from_reported_item(items[0]).to_dict()
    assert ReportViewPayload.from_dict(data).removed_by_category == "automod_filtered"
    data.pop("removed_by_category")
    assert ReportViewPayload.from_dict(data).removed_by_category is None
    state, _ = run(lambda s: s.refresh_state(post["name"]), {"state": (200, {"item": post})})
    assert state["removed_by_category"] == "automod_filtered"


def test_a_rate_limited_call_is_repeated_even_for_an_action_that_is_not_safe_to_repeat(monkeypatch):
    monkeypatch.setattr("reddit_mod_from_discord.devvit_client.RETRY_DELAY_S", 0)
    responses = {"ban": ([429, 200], [{"error": "rate limit exceeded"}, {}])}
    _, calls = run(lambda s: s._call("ban", username="someone"), responses)
    assert [c["op"] for c in calls] == ["ban", "ban"]


def test_feedback_answers_only_match_their_own_request():
    async def ask(service):
        request_id = await service.request_feedback("publish", "2026-01-01")
        return request_id, await service.feedback_answer(request_id), await service.feedback_answer("r1")

    page = {"content": '{"id": "r1", "isDone": true, "message": "Trade &amp; crafting"}'}
    (request_id, others_answer, answer), calls = run(ask, {"wiki": (200, page)})
    assert others_answer is None
    assert answer["message"] == "Trade & crafting"
    sent = {"id": request_id, "action": "publish", "draftedAt": "2026-01-01", "actingMod": "Erin_Example"}
    assert calls[0] == {"op": "feedbackRequest", "args": sent}
    # Nothing useful on the page yet
    assert run(lambda s: s.feedback_answer("r1"), {"wiki": (200, {"content": None})})[0] is None


def test_mail_needs_a_link_even_if_the_mapping_is_empty():
    with pytest.raises(NoLinkedRedditMod):
        run(lambda s: s.inbox(appeals=False), {}, settings_extra={"reddit_mod_accounts": {}})


def test_mail_passes_actor_and_does_not_resend_on_rate_limit():
    async def exercise(s):
        await s.inbox(appeals=True)
        await s.open_mail("abc")
        with pytest.raises(DevvitApiError):
            await s.reply_to_mail("abc", "v", "example")
    _, calls = run(exercise, {"mailList": (200, {"items":[]}), "mailOpen": (200, {}),
                              "mailReply": (429, {"error":"busy"})})
    assert len(calls) == 3
    assert all(args["actingMod"] == "Erin_Example" and args["subreddit"] == "examplesub" for args in (call["args"] for call in calls))


def test_crosspost_preview_links_to_the_source_but_actions_stay_local():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    from reddit_mod_from_discord.models import ReportViewPayload
    items,_=run(lambda s:s.fetch_reports(),{"reports":(200,{"items":[dict(POST,parent_id="t3_xyz")]})})
    payload=ReportViewPayload.from_reported_item(items[0])
    embed=build_report_embed(payload,has_card=True)
    assert "Crosspost" in embed.description and "/comments/xyz/" in embed.description
    assert payload.fullname==POST["name"] and embed.url==payload.permalink


def test_mail_delivery_reconciles_lost_response_before_any_retry(monkeypatch):
    monkeypatch.setattr("reddit_mod_from_discord.devvit_client.RETRY_DELAY_S", 0)
    old=dict(id="abc",revision="d/1/m",lastMemberId="m",canReply=True,archived=False)
    sent=dict(old,revision="e/2/team",canReply=False,canArchive=True,messages=[dict(mod=True,text="Done!")])
    def send(s):
        return s.resolve_mail("abc","d/1/m",close=True,body="Done!",post="t3_p1")
    approved={"item":dict(POST,approved=True)}
    done=dict(approved=True,sent=True,closed=True)
    result,calls=run(send,{"mailResolve":(503,{}),"mailOpen":(200,dict(sent,archived=True)),"state":(200,approved)})
    assert result==done and [c["op"] for c in calls]==["mailResolve","mailOpen","state"]
    result,calls=run(send,{"mailResolve":([502,200],[{},done]),"mailOpen":(200,old),"state":(200,{"item":POST})})
    assert result==done and calls[0]==calls[-1] and len(calls)==4
    result,calls=run(send,{"mailResolve":([502,200],[{},{"closed":True}]),"mailOpen":(200,sent),"state":(200,approved)})
    assert result==done
    assert calls[-1]["args"]["revision"]=="e/2/team"
    assert "post" not in calls[-1]["args"] and "body" not in calls[-1]["args"]
    result,calls=run(send,{"mailResolve":(503,{}),"mailOpen":(200,old),"state":(200,approved)})
    assert result=={"approved":True} and len(calls)==3
    for changed in [dict(sent,lastMemberId="new"),dict(sent,privateUpdate=True),
                    dict(sent,messages=[dict(mod=True,text="Another answer")]),
                    dict(sent,revision="e/4/team")]:
        result,calls=run(send,{"mailResolve":(503,{}),"mailOpen":(200,changed),"state":(200,{"item":POST})})
        assert result=={"changed":True} and len(calls)==3
    result,calls=run(send,{"mailResolve":(409,{}),"mailOpen":(200,old),"state":(200,{"item":POST})})
    assert result=={"blocked":True} and len(calls)==3


def test_reply_and_close_only_recovery(monkeypatch):
    monkeypatch.setattr("reddit_mod_from_discord.devvit_client.RETRY_DELAY_S", 0)
    state=dict(id="abc",revision="d/1/m",lastMemberId="m",canReply=True,archived=False)
    sent=dict(state,revision="e/2/team",canReply=False,messages=[dict(mod=True,text="Thanks")])
    ok,calls=run(lambda s:s.reply_to_mail("abc","d/1/m","Thanks"),
                 {"mailReply":(502,{}),"mailOpen":([503,200],[{},sent])})
    assert ok and [c["op"] for c in calls]==["mailReply","mailOpen","mailOpen"]
    close=lambda s:s.resolve_mail("abc","d/1/m",close=True)
    result,calls=run(close,{"mailResolve":(503,{}),"mailOpen":(200,dict(state,archived=True))})
    assert result=={"closed":True} and len(calls)==2
    result,calls=run(close,{"mailResolve":(503,{}),"mailOpen":(200,state)})
    assert result=={"unconfirmed":True} and len(calls)==4
    result,calls=run(close,{"mailResolve":(503,{}),"mailOpen":(200,sent)})
    assert result=={"changed":True} and len(calls)==2


def test_only_retry_preclaim_conflict_on_same_eligible_post(monkeypatch):
    monkeypatch.setattr("reddit_mod_from_discord.devvit_client.RETRY_DELAY_S", 0)
    original = dict(id="abc",revision="d/1/m",lastMemberId="m",canReply=True,archived=False,
                    context=[dict(id="t3_p1",restorable=True)])
    def deliver(live, reason="approval preflight conflict"):
        return run(lambda s: s.resolve_mail("abc","d/1/m",close=True,body="Done!",post="t3_p1"),
                   {"mailResolve":([409,200],[dict(error=reason),dict(approved=True,sent=True,closed=True)]),
                    "mailOpen":(200,live),"state":(200,{"item":dict(POST,removed_by_category="moderator")})})
    result,calls=deliver(original)
    assert result.get("closed") and calls[0]==calls[-1] and len(calls)==4
    for live in [dict(original,revision="d/2/new"),dict(original,lastMemberId="other"),
                 dict(original,context=[]),dict(original,context=[dict(id="t3_other",restorable=True)]),
                 dict(original,context=[dict(id="t3_p1",restorable=True,restoreBlock="duplicate")])]:
        result,calls=deliver(live)
        assert not result.get("sent") and len(calls)==3
    result,calls=deliver(original,"turn already claimed")
    assert result=={"claimed":True} and len(calls)==3


def test_rate_limited_receipt_rechecks_without_duplicate_reply(monkeypatch, caplog):
    from reddit_mod_from_discord import mail_metrics
    caplog.set_level("INFO", logger="reddit_mod_from_discord")
    monkeypatch.setattr("reddit_mod_from_discord.devvit_client.RETRY_DELAY_S", 0)
    private = "A private draft for one member"
    state = dict(id="xyz", revision="later/2/team", lastMemberId="turn",
                 messages=[dict(mod=True, text=private)], archived=True)
    async def exercise(s):
        async with mail_metrics.measure(None, "explain", card=123456789):
            return await s.resolve_mail("xyz", "earlier/1/turn", close=True, body=private)
    result, calls = run(exercise, {
        "mailResolve": (502, {"error": "private server error"}),
        "mailOpen": ([429, 429, 200], [{}, {}, state]),
    })
    assert result == {"sent": True, "closed": True}
    assert [c["op"] for c in calls] == ["mailResolve", "mailOpen", "mailOpen", "mailOpen"]
    assert "case=456789" in caplog.text and "status=429" in caplog.text
    assert "stage=outcome" in caplog.text and "flags=sent,closed" in caplog.text
    for secret in [private, "123456789", "private server error", "earlier/1/turn", "Erin_Example"]:
        assert secret not in caplog.text


def test_busy_verification_stops_without_another_write(monkeypatch, caplog):
    from reddit_mod_from_discord import mail_metrics
    monkeypatch.setattr("reddit_mod_from_discord.devvit_client.RETRY_DELAY_S", 0)
    async def exercise(s):
        async with mail_metrics.measure(None, "reply"):
            await s.reply_to_mail("xyz", "earlier/1/turn", "Hello")
    with pytest.raises(DevvitApiError):
        run(exercise, {"mailReply": (429, {}), "mailOpen": (429, {})})
    assert caplog.text.count("stage=mailReply ") == 1
    assert caplog.text.count("stage=mailOpen ") == 4
    assert not mail_metrics.active()
