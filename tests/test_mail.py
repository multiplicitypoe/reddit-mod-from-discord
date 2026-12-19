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
