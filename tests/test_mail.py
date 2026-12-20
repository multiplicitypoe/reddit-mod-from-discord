import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from reddit_mod_from_discord.acting import acting_discord_user
from reddit_mod_from_discord.discord_ui.mail import dispatch, mail_command, suggestion, UNCERTAIN


def fixture():
    api = SimpleNamespace(inbox=AsyncMock(return_value={"items": [
        {"subject": "Example", "id": "a1", "updated": "today"}]}),
        open_mail=AsyncMock(return_value={
            "member": "Guest_Example", "id": "a1", "revision": "v1", "subject": "Question",
            "messages": [{"mod": False, "text": "Why was my post removed?"}], "canReply": True, "single": True,
        }), reply_to_mail=AsyncMock(return_value=True))
    settings = SimpleNamespace(discord_mod_channel_id=11, reddit_subreddit="examplesub",
                               reddit_mod_accounts={42:"Mod_Example"})
    r = SimpleNamespace(settings=settings, reddit=api, allowed_role_ids={4})
    bot = SimpleNamespace(_get_runtimes_for_guild=lambda guild: [r] if guild == 1 else [])
    i = SimpleNamespace(guild_id=1, channel_id=11, user=Mock(spec=discord.Member, id=42, roles=[SimpleNamespace(id=4)]),
                        response=AsyncMock(), followup=AsyncMock())
    return bot, i, r


def test_private_inbox_and_form():
    async def check():
        bot, i, r = fixture()
        await mail_command(bot).callback(i, "r/ExampleSub", True)
        r.reddit.inbox.assert_awaited_once_with(appeals=True)
        assert i.response.defer.await_args.kwargs["ephemeral"]
        envelope = i.followup.send.await_args.kwargs
        assert envelope["ephemeral"] and envelope["suppress_embeds"]
        menu = envelope["view"].children[0]
        menu._values = ["a1"]
        await menu.callback(i)
        assert i.followup.send.await_args.kwargs["ephemeral"]
        button = i.followup.send.await_args.kwargs["view"].children[-1]
        await button.callback(i)
        modal = i.response.send_modal.await_args.args[0]
        assert "link" in modal.body.default
        r.reddit.reply_to_mail.assert_not_awaited()
        modal.body._value = "Thanks for the link"
        await modal.on_submit(i)
        r.reddit.reply_to_mail.assert_awaited_once_with("a1", "v1", "Thanks for the link")
        assert all(c.kwargs["ephemeral"] for c in i.followup.send.await_args_list)
        assert acting_discord_user.get() is None
    asyncio.run(check())


def test_recheck_role_channel_sub_and_account_on_every_action():
    async def check():
        for bad in ["role", "channel", "guild", "account", "subreddit", "owner", "no roles configured"]:
            bot, i, r = fixture()
            if bad == "role": i.user.roles = []
            if bad == "no roles configured": r.allowed_role_ids = set()
            if bad == "channel": i.channel_id = 22
            if bad == "guild": i.guild_id = 2
            if bad == "account": r.settings.reddit_mod_accounts.clear()
            if bad == "subreddit": r.settings.reddit_subreddit = "another"
            if bad == "owner": i.user.id = 55
            for opts in [{}, {"conversation":"a1"}, {"conversation":"a1","reply":("v","example")}]:
                await dispatch(bot, i, "examplesub", 42, **opts)
            for fn in vars(r.reddit).values():
                fn.assert_not_awaited()
            assert all(x.kwargs["ephemeral"] for x in i.followup.send.await_args_list)
    asyncio.run(check())


def test_errors_and_content_stay_private():
    async def check():
        bot, i, r = fixture()
        r.reddit.reply_to_mail.side_effect = TimeoutError("private example")
        await dispatch(bot, i, "examplesub", 42, conversation="a1", reply=("v", "Example"))
        assert i.followup.send.await_args.args[0] == UNCERTAIN
        r.reddit.open_mail.return_value["messages"][0]["text"] = "@everyone <@12> " + "!" * 4000
        await dispatch(bot, i, "examplesub", 42, conversation="a1")
        args = i.followup.send.await_args
        assert args.kwargs["ephemeral"] and args.kwargs["allowed_mentions"].everyone is False
        assert len(args.args[0]) < 2000 and "@everyone" not in args.args[0] and "<@12>" not in args.args[0]
    asyncio.run(check())


def test_no_link_request_for_appeals_or_extra_context():
    for text in ["Appeal", "Why was my post removed? https://example.org", "Report", "My post was removed for spam"]:
        assert suggestion(text) is None


def test_drafts_use_only_verified_single_member_links():
    from reddit_mod_from_discord.discord_ui.mail import draft_for
    item = dict(linked=True, id="t3_x", status="approved")
    thread = dict(single=True, subject="My post", context=[item], messages=[{"text":"https://redd.it/x"}])
    approved = draft_for(thread)
    filtered = draft_for(dict(thread, context=[dict(item, status="filtered")]))
    assert approved and filtered and filtered != approved and "approved" not in filtered
    for override in [{"context":[dict(item, linked=False)]}, {"subject":"Ban appeal"}, {"single":False},
                     {"messages":[{"text":"https://redd.it/x https://redd.it/y"}]}, {"context":[item,item]}]:
        assert draft_for(dict(thread, **override)) is None


def test_mod_log_context_excludes_private_reasons_and_names():
    from reddit_mod_from_discord.discord_ui.mail import add_history, conversation_pages
    item = dict(id="t3_x", status="approved", label="Example", linked=True)
    thread = dict(context=[item], subject="Post", member="Guest", messages=[dict(mod=False,text="Hi")])
    store = SimpleNamespace(list_modlog_entries=AsyncMock(return_value=[
        "2026 UTC - u/AutoModerator: removelink [modlog] (private details)",
        "2026 UTC - u/ExampleMod: approvelink [modlog]"]))
    asyncio.run(add_history(store, "sample", thread))
    text = conversation_pages(thread)[0]
    assert "AutoModerator removed → approved" in text
    assert "private" not in text and "ExampleMod" not in text


def test_possible_post_shortcut_and_optional_draft_are_private_and_separate():
    async def check():
        bot, i, r = fixture()
        thread = r.reddit.open_mail.return_value
        bot.store = SimpleNamespace(list_modlog_entries=AsyncMock(return_value=[]))
        r.setup_id = "example"
        thread["context"] = [dict(id="t3_abc", linked=False, label="Example", status="removed")]
        await dispatch(bot, i, "examplesub", 42, conversation="a1")
        kwargs = i.followup.send.await_args.kwargs
        assert kwargs["ephemeral"]
        buttons = {x.label:x for x in kwargs["view"].children}
        assert "Possible match" in i.followup.send.await_args.args[0] and all(not b.url for b in buttons.values())
        await buttons["Write reply"].callback(i)
        assert not i.response.send_modal.await_args.args[0].body.default
        assert "Ask for link" not in buttons
        r.reddit.reply_to_mail.assert_not_awaited()
    asyncio.run(check())


def test_ask_for_link_only_on_first_missing_item_with_no_link():
    from reddit_mod_from_discord.discord_ui.mail import offer_link_request
    t = dict(single=True, canReply=True, subject="Missing post", messages=[{"text":"Hi, my post got filtered earlier."}])
    assert offer_link_request(t)
    for change in (dict(single=False), dict(canReply=False), dict(context=[{"linked":True}]),
                   dict(subject="Ban appeal"),dict(subject="https://example.org"), dict(subject="Harassment"),
                   dict(subject="/r/examplesub/comments/a"), dict(subject="removed post redd.it/a")):
        assert not offer_link_request(dict(t, **change))


def test_conversation_earlier_and_later_stay_in_discord():
    async def check():
        bot, i, r = fixture()
        latest = dict(r.reddit.open_mail.return_value, before=1)
        earlier = dict(latest, before=None, messages=[dict(mod=True, text="a"*4000)])
        r.reddit.open_mail.side_effect = [latest, earlier]
        await dispatch(bot, i, "examplesub", 42, conversation="a1")
        view = i.followup.send.await_args.kwargs["view"]
        buttons = {b.label: b for b in view.children}
        assert buttons["Later"].disabled
        await buttons["Earlier"].callback(i)
        assert "aaaaa" in i.response.edit_message.await_args.kwargs["content"]
        assert not buttons["Later"].disabled
        await buttons["Later"].callback(i)
        assert buttons["Later"].disabled
        assert all(not b.url for b in view.children)
    asyncio.run(check())


def test_later_reason_prevents_approval_based_on_a_stale_filter():
    from reddit_mod_from_discord.discord_ui.mail import add_history
    from reddit_mod_from_discord.discord_ui.mail_plan import eligible_item
    item = dict(id="t3_x", status="removed", linked=True, restorable=True)
    thread = dict(context=[item], canReply=True)
    rows = ["2026 UTC - u/AutoModerator: removelink [modlog] (Possible sale)"]
    store = SimpleNamespace(list_modlog_entries=AsyncMock(return_value=rows))
    asyncio.run(add_history(store, "sample", thread))
    assert eligible_item(thread) == item["id"]
    rows.append("2026 UTC - u/ExampleMod: addremovalreason [modlog] (12345)")
    asyncio.run(add_history(store, "sample", thread))
    assert eligible_item(thread) is None
    assert not item.get("filter") and not item.get("previous_filter")
    assert "12345" not in item["history"] and "ExampleMod" not in item["history"]
