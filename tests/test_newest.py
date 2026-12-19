"""The action that decides a card's status is the newest one, not the first.

modlog lines arrive oldest first, because that is the order they read in on the
card. The resolver walked them front to back and returned the oldest action that
said anything, so a post removed at 13:23 and put back at 13:25 resolved as
removed, and the card said removed for as long as it existed.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.bot import newest_resolving_action  # noqa: E402

REMOVED = "2026-08-20 13:23 UTC - u/TestSubject1: removelink [modlog] (remove)"
APPROVED = "2026-08-20 13:25 UTC - u/TestSubject1: approvelink [modlog] (unspam)"
REASON = "2026-08-20 13:24 UTC - u/TestSubject1: addremovalreason [modlog] (14)"


class TheNewestActionWins(unittest.TestCase):
    def test_the_pax_post_reads_as_approved(self):
        # the real sequence, oldest first, which is how the store hands it over
        self.assertEqual(newest_resolving_action([REMOVED, APPROVED]), "approvelink")

    def test_a_post_put_back_and_removed_again_reads_as_removed(self):
        self.assertEqual(newest_resolving_action([REMOVED, APPROVED, REMOVED]), "removelink")

    def test_a_removal_reason_after_the_removal_does_not_hide_it(self):
        self.assertEqual(newest_resolving_action([REMOVED, REASON]), "removelink")

    def test_nothing_conclusive_returns_nothing(self):
        self.assertIsNone(newest_resolving_action([REASON]))
        self.assertIsNone(newest_resolving_action([]))


if __name__ == "__main__":
    unittest.main()


def test_a_hold_blocks_older_decisions_but_a_new_decision_wins():
    hold = "2026-08-20 13:30 UTC - u/AutoModerator: removelink [modlog] (threshold)"
    assert newest_resolving_action([APPROVED, hold, REASON]) is None
    assert newest_resolving_action([hold, APPROVED]) == "approvelink"
    assert newest_resolving_action([hold, REMOVED]) == "removelink"


def test_reopening_ignores_prior_decisions_but_keeps_the_audit_log(tmp_path):
    import asyncio
    from reddit_mod_from_discord.store import BotStore

    async def run():
        store = BotStore(str(tmp_path / "test.db"))
        await store.connect()
        try:
            await store.save_modlog_entries("test", [("t3_a", 10, APPROVED), ("t3_a", 15, REMOVED)])
            assert await store.list_modlog_entries("test", "t3_a", after=10) == [REMOVED]
            assert await store.list_modlog_entries("test", "t3_a") == [APPROVED, REMOVED]
        finally:
            await store.close()

    asyncio.run(run())


def test_polls_reach_old_cards_even_when_the_first_page_never_changes():
    from reddit_mod_from_discord.bot import refresh_batch
    refs = [(f"t3_{i}", 1, i) for i in range(200, 0, -1)]
    skip = {ref[0] for ref in refs[:50]}
    seen = set()
    cursor = 0
    for _ in range(5):
        batch, cursor = refresh_batch(refs, skip, cursor)
        assert len(set(batch)) == len(batch) == 50
        assert batch[:25] == refs[50:75]
        seen.update(batch)
    assert seen == set(refs[50:])
    assert refresh_batch(refs[:37], skip, cursor) == ([], 0)
