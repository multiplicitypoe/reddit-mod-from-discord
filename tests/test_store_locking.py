import asyncio
import os
import sqlite3
import sys

import aiosqlite
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.store import BotStore  # noqa: E402


def test_a_write_works_while_another_task_is_partway_through_a_read(tmp_path):
    async def go():
        store = BotStore(str(tmp_path / "a.db"))
        await store.connect()
        for i in range(3):
            await store.update_modlog_state(f"minion{i}", i)
        async with aiosqlite.connect(store.db_path, timeout=5) as preview:
            reading = await store._require_conn().execute("SELECT * FROM modlog_state")
            await reading.fetchone()
            await preview.execute("UPDATE modlog_state SET last_seen_utc=9 WHERE setup_id='minion0'")
            await preview.commit()
            await store.update_modlog_state("minion1", 5)
            assert len(await reading.fetchall()) == 2
        assert (await store.get_modlog_state("minion0"), await store.get_modlog_state("minion1")) == (9, 5)
        await store.close()
    asyncio.run(go())


def test_one_locked_write_does_not_block_the_next(tmp_path):
    async def go():
        store = BotStore(str(tmp_path / "a.db"))
        await store.connect()
        await store._require_conn().execute_fetchall("PRAGMA busy_timeout=50")
        async with aiosqlite.connect(store.db_path, timeout=5) as preview:
            await preview.execute("INSERT INTO modlog_state VALUES('tent',1)")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                await store.update_modlog_state("portal", 2)
            await store.get_modlog_state("portal")
            await preview.commit()
            await store.update_modlog_state("portal", 3)
        assert (await store.get_modlog_state("tent"), await store.get_modlog_state("portal")) == (1, 3)
        await store.close()
    asyncio.run(go())
