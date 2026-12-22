import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.store import BotStore, ViewRecord  # noqa: E402


async def archived(store):
    async with store._require_conn().execute("SELECT kind,key,data FROM card_archive") as cur:
        return {(r["kind"], r["key"]): json.loads(r["data"]) for r in await cur.fetchall()}


def test_pruned_post_cards_are_kept(tmp_path):
    async def go():
        store = BotStore(str(tmp_path / "a.db"))
        await store.connect()
        payload = {"title": "My minions unionised", "advice": {"recommendation": "remove", "rule": "8a"}}
        await store.save_view(ViewRecord(message_id=7, channel_id=1, guild_id=1, payload=payload, created_at=1))
        await store.prune_views(60)
        assert await store.load_views() == []
        assert (await archived(store))["post", "7"]["payload"] == payload
        await store.close()
    asyncio.run(go())


def test_each_mail_suggestion_survives_an_answer_and_the_next_message(tmp_path):
    async def go():
        path = str(tmp_path / "m.db")
        store = BotStore(path)
        await store.connect()
        await store.save_mail_card("s", "c", "one", 1, 10, suggestion="Ask for the link", decision="reply/x")
        await store.mark_mail_answered("s", "c", "one", closed=True)
        await store.save_mail_card("s", "c", "two", 2, 11, suggestion="Close it", decision="close/y")
        await store.save_mail_card("s", "c", "three", 3, 12)
        kept = await archived(store)
        assert set(kept) == {("mail", "s/c/one"), ("mail", "s/c/two")}
        assert kept["mail", "s/c/one"]["suggestion"] == "Ask for the link"
        assert kept["mail", "s/c/one"]["decision"] == "reply/x"
        assert kept["mail", "s/c/one"]["closed"] == "yes"
        assert kept["mail", "s/c/two"]["suggestion"] == "Close it"
        await store.close()
        again = BotStore(path)
        await again.connect()
        assert await archived(again) == kept
        await again.close()
    asyncio.run(go())
