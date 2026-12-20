import asyncio
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from reddit_mod_from_discord import report_preview as p
from reddit_mod_from_discord.store import BotStore


def item(**changes):
    return dict(
        dict(
            name="t3_one",
            author="example",
            kind="submission",
            title="Orchids",
            body="I made a greenhouse.",
            subreddit="testsub",
            num_reports=1,
            user_reports=[["Spam", 1]],
            mod_reports=[],
            is_self=True,
            created_utc=50,
            score=500,
            num_comments=100,
        ),
        **changes,
    )


def test_version():
    r = item()
    base = p.fingerprint(r, ["one"])
    assert base == p.fingerprint(
        item(user_reports=[[" SPAM ", 2]], num_reports=2, score=501), ["one"]
    )
    for change in [
        dict(title="new"),
        dict(body="different"),
        dict(gallery_urls=["another"]),
        dict(user_reports=["other"]),
    ]:
        assert p.fingerprint(item(**change), ["one"])[1] != base[1]
    assert p.fingerprint(r, ["two"])[1] != base[1]
    assert p.priority(r, 1) == "ordinary"
    assert p.priority(item(num_comments=101), 1) == "busy"
    assert p.priority(item(score=501), 1) == "busy"
    assert p.priority(item(mod_reports=[["example", "example"]]), 1) == "urgent"
    assert p.priority(item(user_reports=["Threats"]), 1) == "urgent"
    assert p.priority(item(num_reports=2), 2) == "incomplete"
    assert p.priority(item(approved=True), 5) == "five"
    assert p.priority(item(approved=True), 1) == "prior"


def test_media_and_cost():
    assert p.panels(item()) == []
    for url in [
        "https://example.org/a.png",
        "https://i.redd.it.example.org/b.jpg",
        "https://i.redd.it/a.mp4",
    ]:
        assert p.panels(item(is_self=False, url=url)) is None
    assert p.panels(item(gallery_urls=["https://i.redd.it/a.jpg"] * 5)) is None
    assert p.facts_for(item(nsfw=True), ["rule"]) is None
    assert p.facts_for(item(mod_reports=[["x", "y"]]), ["rule"]) is None
    media = p.facts_for(item(is_self=False, url="https://i.redd.it/b.png"), ["rule"])
    approved = dict(rule="none", action="approve", why="Discusses the topic.", quote="")
    tests = [dict(type="predicate", probability=0.99, name=k) for k in p.advice.CHECKS]
    assert p.classify(media, approved, tests)[0] == "review"
    assert (
        p.classify(
            p.facts_for(item(user_reports=["Content must feature plants"]), ["test"]),
            approved,
            tests,
        )[0]
        == "clear"
    )
    assert p.billed([{}]) is None
    assert (
        p.billed([dict(prompt_tokens=100, completion_tokens=10), dict(input_tokens=50)])
        == 20
    )


def test_repeated_reports_and_new_round(tmp_path):
    async def run():
        s = BotStore(str(tmp_path / "test.db"))
        await s.connect()
        c = s._require_conn()
        try:
            now = 100

            async def arrive(n, **changes):
                nonlocal now
                now += 70
                raw = item(num_reports=n, user_reports=[["Spam", n]] if n else [])
                return await p.observe(c, "sub", dict(raw, **changes), ["rules"], now)

            assert (await arrive(1))[0] == "group"
            status, _, digest, version = await arrive(2)
            assert status == "pending"
            assert await p.reserve(c, "sub", "t3_one", digest, version, now)
            assert not await p.reserve(c, "sub", "t3_one", digest, version, now)
            await c.execute("UPDATE preview_reads SET status='clear'")
            assert (await arrive(2))[0] == "wait"
            assert (await arrive(1))[1] == "prior"
            assert (await arrive(2))[1] == "ordinary"
            assert (await arrive(2))[0] == "clear"
            assert (await arrive(0, approved=True))[0] == "cleared"
            assert (await arrive(1))[1] == "prior"
            assert (await arrive(3))[1] == "five"
            assert await p.reserve(c, "sub", "t3_one", "b", version, now)
            assert not await p.reserve(c, "sub", "t3_one", "c", version, now)
            await c.execute("UPDATE preview_reads SET status='accounting'")
            assert not await p.reserve(c, "other", "t3_one", "x", version, now)
        finally:
            await s.close()

    asyncio.run(run())


def test_edit_during_review(tmp_path, monkeypatch):
    async def run():
        s = BotStore(str(tmp_path / "db"))
        await s.connect()
        try:
            c = s._require_conn()
            raw = item()
            version, digest = p.fingerprint(raw, ["test"])
            rt = Obj(
                setup_id="sub",
                reddit=Obj(review_state=AsyncMock(return_value=item(body="changed"))),
            )

            async def evaluate(key, facts, urls, usage):
                usage.append(dict(input_tokens=200))
                return "clear", {}

            monkeypatch.setenv("MAIL_ADVICE_KEY", "test")
            monkeypatch.setattr(p, "evaluate", evaluate)
            await p.score(c, rt, raw, ["test"], digest, version, 120)
            assert (await p.one(c, "select status from preview_reads"))[0] == "changed"
            assert (await p.one(c, "select outcome from preview_cases"))[0] == "group"
            await c.execute("update preview_reads set status='invalid'")
            assert (await p.observe(c, "sub", raw, ["test"], 200))[0] == "review"
        finally:
            await s.close()

    asyncio.run(run())


def test_real_poll_shape_folds_counts_and_rechecks_new_evidence(tmp_path, monkeypatch):
    async def run():
        store = BotStore(str(tmp_path / "db"))
        await store.connect()
        raw = item(user_reports=["Content must feature plants"])
        client = Obj(
            _call=AsyncMock(
                side_effect=lambda op: (
                    {"signals": []}
                    if op == "reportSignals"
                    else {
                        "rules": [
                            {"short_name": "Relevance", "description": "Trees only"}
                        ]
                    }
                )
            ),
            review_state=AsyncMock(side_effect=lambda name: raw),
        )
        rt = Obj(
            setup_id="sub", reddit=client, settings=Obj(reddit_subreddit="testsub")
        )
        monkeypatch.setenv("MAIL_ADVICE_KEY", "test")
        calls = []

        async def evaluate(key, facts, urls, usage):
            usage.append(dict(input_tokens=300))
            calls.append(facts["reports"])
            return "clear", {}

        monkeypatch.setattr(p, "evaluate", evaluate)
        clock = [200]
        monkeypatch.setattr(p, "time", Obj(time=lambda: clock[0]))

        async def poll():
            await p.sample(rt, store, {raw["name"]: raw})
            clock[0] += 70

        try:
            await poll()
            assert not calls
            await poll()
            c = store._require_conn()
            assert (await p.one(c, "select outcome from preview_cases"))[0] == "wait"
            assert (await p.one(c, "select outcome from preview_events order by rowid desc"))[0] == "wait"
            raw.update(num_reports=2, user_reports=[["Content must feature plants", 2]])
            await poll()
            assert len(calls) == 1
            raw.update(
                num_reports=3,
                user_reports=[["Content must feature plants", 2], "Another allegation"],
            )
            await poll()
            assert len(calls) == 2
            raw.update(
                num_reports=5,
                user_reports=[["Content must feature plants", 4], "Another allegation"],
            )
            await poll()
            row = await p.one(store._require_conn(), "select * from preview_cases")
            assert (
                len(calls) == 2
                and row["priority"] == "five"
                and row["outcome"] == "review"
            )
        finally:
            await store.close()

    asyncio.run(run())


def test_no_automatic_clear_for_unseen_evidence():
    plan = dict(
        rule="none", action="approve", why="This explains a garden issue.", quote=""
    )
    scores = [dict(type="predicate", name=k, probability=0.98) for k in p.advice.CHECKS]
    for reason in (
        "Misinformation",
        "Spam",
        "Duplicate topics",
        "Self-promotion",
        "Free form text",
    ):
        facts = p.facts_for(item(user_reports=[reason]), ["rule"])
        assert p.classify(facts, plan, scores)[0] == "review"
    assert p.panels(item(parent_id="t3_two")) is None
    assert p.panels(item(body="![image]")) is None


def test_budget_shared_across_setups(tmp_path):
    async def run():
        s = BotStore(str(tmp_path / "db"))
        await s.connect()
        try:
            c = s._require_conn()
            assert await p.reserve(c, "a", "t3_one", "first", "v", 1)
            await c.execute(
                "UPDATE preview_reads SET cost=?", (p.MONTH - p.RESERVE + 1,)
            )
            assert not await p.reserve(c, "b", "t3_one", "second", "v", 2)
        finally:
            await s.close()

    asyncio.run(run())


def test_inconsistent_counts_escalate_without_changing_reddit_total():
    r = item(user_reports=[["A", 5], ["B", 1]])
    assert p.priority(r, 1) == "five"
    assert not p.allegations(r)[1]
    assert p.priority(dict(r, removed=True), 1) == "hold"
    assert p.priority(item(user_reports=[None, ["Threat", 1]]), 1) == "urgent"
    assert p.priority(item(user_reports=["Misleading content"]), 1) == "disputed"
