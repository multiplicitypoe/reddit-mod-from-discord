"""/condense is a dry run unless asked for real, and its button publishes that draft and no other."""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import discord  # noqa: E402

from reddit_mod_from_discord.acting import acting_discord_user  # noqa: E402
from reddit_mod_from_discord.discord_ui import condense  # noqa: E402

DRAFTED_AT = "2026-01-01T00:00:00.000Z"


def setup(answer, *, enabled=True):
    asked_by = []

    async def request_feedback(*_args):
        asked_by.append(acting_discord_user.get())
        return "r1"

    runtime = SimpleNamespace(
        setup_id="example", allowed_role_ids={1}, asked_by=asked_by,
        settings=SimpleNamespace(reddit_subreddit="ExampleSub", feedback_requests=enabled),
        reddit=SimpleNamespace(
            request_feedback=AsyncMock(side_effect=request_feedback),
            # The first read finds the previous request's answer, which the client drops.
            feedback_answer=AsyncMock(side_effect=[None, RuntimeError("busy"), answer]),
        ),
    )
    message = SimpleNamespace(reply=AsyncMock(), edit=AsyncMock())
    response = SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock())
    user = Mock(spec=discord.Member)
    user.id, user.mention, user.roles = 42, "<@42>", [SimpleNamespace(id=1)]
    user.guild_permissions = discord.Permissions.none()
    interaction = SimpleNamespace(
        user=user, guild_id=7, response=response, message=message,
        app_permissions=discord.Permissions.all(),
        client=SimpleNamespace(_get_runtimes_for_guild=lambda _guild: [runtime]),
        original_response=AsyncMock(return_value=SimpleNamespace(fetch=AsyncMock(return_value=message))),
    )
    return runtime, message, interaction


async def finish():
    while condense_tasks := [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
        await asyncio.gather(*condense_tasks)


def button_of(message):
    view = message.reply.await_args.kwargs.get("view")
    return view.children[0] if view else None


def run(monkeypatch, body):
    monkeypatch.setattr(condense, "_POLL_S", 0)
    asyncio.run(body())


def test_it_is_a_dry_run_without_a_button_by_default(monkeypatch):
    async def body():
        runtime, message, interaction = setup({"isDone": True, "message": "3 topics"})
        await condense.condense_command(interaction.client).callback(interaction, "ExampleSub")
        await finish()
        runtime.reddit.request_feedback.assert_awaited_once_with("preview", None)
        message.reply.assert_awaited_once()
        assert button_of(message) is None

    run(monkeypatch, body)


def test_a_draft_gets_a_button_that_publishes_it(monkeypatch):
    async def body():
        runtime, message, interaction = setup({"isDone": True, "message": "3 topics", "draftedAt": DRAFTED_AT})
        await condense.condense_command(interaction.client).callback(interaction, "r/examplesub", for_real=True)
        await finish()
        runtime.reddit.request_feedback.assert_awaited_once_with("draft", None)
        assert runtime.asked_by == [42]
        button = button_of(message)

        runtime, message, interaction = setup({"isDone": True, "message": "Applied"})
        match = button.template.fullmatch(button.custom_id)
        restored = await condense.PublishDraftButton.from_custom_id(interaction, button.item, match)
        await restored.callback(interaction)
        await finish()
        runtime.reddit.request_feedback.assert_awaited_once_with("publish", DRAFTED_AT)
        interaction.response.edit_message.assert_awaited_once_with(view=None)
        assert button_of(message) is None
        message.edit.assert_not_awaited()

    run(monkeypatch, body)


def test_a_failed_publish_gives_the_button_back(monkeypatch):
    async def body():
        _runtime, message, interaction = setup({"isDone": False, "message": "Still running"})
        await condense.PublishDraftButton("example", DRAFTED_AT).callback(interaction)
        await finish()
        assert message.edit.await_args.kwargs["view"].children
        message.reply.assert_awaited_once()

    run(monkeypatch, body)


def test_people_without_the_role_and_other_servers_are_refused(monkeypatch):
    async def body():
        for enabled, roles in ((False, [1]), (True, [2])):
            runtime, _message, interaction = setup({}, enabled=enabled)
            interaction.user.roles = [SimpleNamespace(id=role) for role in roles]
            await condense.condense_command(interaction.client).callback(interaction, "ExampleSub")
            await condense.PublishDraftButton("example", DRAFTED_AT).callback(interaction)
            await finish()
            runtime.reddit.request_feedback.assert_not_awaited()

    run(monkeypatch, body)


def test_dm_picker_and_persistent_button_verify_membership_and_only_preview(monkeypatch):
    async def body():
        runtime, message, i=setup({"isDone":True,"message":"Preview only","draftedAt":DRAFTED_AT})
        runtime.settings.feedback_dm_user_id=i.user.id
        runtime.settings.reddit_mod_accounts={42:"ExampleModerator"}
        runtime.guild_id=7
        i.guild_id=None
        i.channel=Mock(spec=discord.DMChannel)
        message.channel=i.channel
        message.channel.send=AsyncMock()
        message.to_reference=Mock()
        i.response.defer=AsyncMock()
        i.edit_original_response=AsyncMock(return_value=message)
        i.client._runtimes={"example":runtime}
        guild=SimpleNamespace(fetch_member=AsyncMock(return_value=i.user))
        i.client.get_guild=lambda _:guild
        cmd=condense.condense_command(i.client)
        await cmd.callback(i)
        picker=i.response.send_message.await_args.kwargs["view"].children[0]
        assert [x.value for x in picker.options]==["examplesub"]
        picker._values=["examplesub"]
        await picker.callback(i)
        await finish()
        runtime.reddit.request_feedback.assert_awaited_once_with("preview",None)
        assert guild.fetch_member.await_count==2
        assert "view" not in message.channel.send.await_args.kwargs
        await cmd.callback(i,"ExampleSub",True)
        assert runtime.reddit.request_feedback.await_count==1
        button=condense.preview_view("example").children[0]
        restored=await condense.PreviewButton.from_custom_id(i,button.item,button.template.fullmatch(button.custom_id))
        i.user.roles=[]
        await restored.callback(i)
        await finish()
        assert runtime.reddit.request_feedback.await_count==1
        i.user.id=43
        await cmd.callback(i,"ExampleSub")
        assert runtime.reddit.request_feedback.await_count==1
    run(monkeypatch,body)
