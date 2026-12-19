import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import discord

from reddit_mod_from_discord.bot import RedditModBot
from reddit_mod_from_discord.discord_ui.mail_cards import MailCards
from reddit_mod_from_discord.store import BotStore


def test_incoming_card_lifecycle(tmp_path):
    async def run():
        store = BotStore(str(tmp_path / "mail.db"))
        await store.connect()
        try:
            partial = Obj(id=65, edit=AsyncMock())
            visible = Obj(view_channel=False)
            channel = Obj(get_partial_message=lambda i: partial, permissions_for=lambda r: visible,
                          send=AsyncMock(side_effect=[partial, Obj(id=66)]))
            settings = Obj(reddit_subreddit="examplesub", discord_mail_channel_id=22,
                           discord_mod_channel_id=11, reddit_mod_accounts={42:"ExampleMod"})
            client = Obj(inbox=AsyncMock(),open_mail=AsyncMock(return_value=dict(
                member="Guest",messages=[{"text":"private example","mod":False}],subject="Test",
                canReply=True,id="abc",revision="now/1/xyz")))
            runtime = Obj(setup_id="s",reddit=client,settings=settings,allowed_role_ids={10})
            bot = Obj(user=Obj(id=41),_get_runtimes_for_guild=lambda i: [runtime],store=store,
                      _delete_webhook_message=AsyncMock(),_devvit_webhook_ids=lambda:{45})
            guild = Obj(id=5,default_role=1,get_channel=lambda i:channel if i==22 else None)
            bot.mail_cards=MailCards(bot)

            async def deliver(idx,event,webhook=45,sub="examplesub"):
                embed = discord.Embed().set_footer(text=f"rmfd:mail1 {sub} abc {event}")
                msg = Obj(id=idx,webhook_id=webhook,guild=guild,embeds=[embed],
                          created_at=datetime.now(timezone.utc),channel=Obj(id=12))
                await RedditModBot.on_message(bot,msg)

            await deliver(1,"ab",webhook=9)
            await deliver(2,"ab",sub="another")
            visible.view_channel=True
            await deliver(3,"ab")
            visible.view_channel=False
            channel.send.assert_not_awaited()
            await asyncio.gather(deliver(5,"xyz"),deliver(6,"xyz"))
            channel.send.assert_awaited_once()
            card=channel.send.await_args.kwargs
            assert card["silent"] and card["view"].is_persistent()
            assert "abc" not in str(card["embed"].to_dict())
            client.open_mail.assert_not_awaited()
            assert await store.mail_for_card("other",65) is None
            assert await store.mail_for_card("s",65) == "abc"
            interaction = Obj(guild_id=5,channel_id=22,message=Obj(id=65,author=bot.user),
                              user=Mock(spec=discord.Member,id=42,roles=[]),
                              response=AsyncMock(),followup=AsyncMock())
            await MailCards(bot).view().children[0].callback(interaction)
            client.open_mail.assert_not_awaited()
            interaction.user.roles=[Obj(id=10)]
            await MailCards(bot).view().children[0].callback(interaction)
            client.open_mail.assert_awaited_once_with("abc")
            assert interaction.followup.send.await_args.kwargs["ephemeral"]
            await deliver(7,"later")
            await deliver(4,"older")
            partial.edit.assert_awaited_once()
            await bot.mail_cards.answered(runtime,guild,"abc","xyz")
            assert not (await store.mail_card("s","abc"))["answered"]
            await bot.mail_cards.answered(runtime,guild,"abc","later")
            assert (await store.mail_card("s","abc"))["answered"]
            await deliver(9,"again")
            assert await store.mail_for_card("s",66) == "abc"
        finally:
            await store.close()
    asyncio.run(run())
