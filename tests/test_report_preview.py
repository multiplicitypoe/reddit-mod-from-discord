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
    tests = [
        dict(type="predicate", probability=0.01 if k == "scope" else 0.99, name=k)
        for k in p.advice.CHECKS
    ]
    assert p.classify(media, approved, tests)[0] == "review"
    assert (
        p.classify(
            p.facts_for(
                item(user_reports=["Content must feature Path of Exile"]), ["test"]
            ),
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
        raw = item(user_reports=["Content must feature Path of Exile"])
        client = Obj(
            fetch_removal_reasons=AsyncMock(return_value=Obj(source="toolbox_wiki",
                applicable_reasons=lambda _: [Obj(key="4",title="Scope",text="Trees only")])),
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
            assert (
                await p.one(c, "select outcome from preview_events order by rowid desc")
            )[0] == "wait"
            raw.update(
                num_reports=2, user_reports=[["Content must feature Path of Exile", 2]]
            )
            await poll()
            assert len(calls) == 1
            monkeypatch.setattr(p.advice, "PROMPT", "new reviewer instructions")
            await poll()
            await poll()
            assert len(calls) == 1
            assert (await p.one(c, "select outcome from preview_cases"))[
                0
            ] == "policy changed"
            raw.update(
                num_reports=3,
                user_reports=[
                    ["Content must feature Path of Exile", 2],
                    "Another allegation",
                ],
            )
            await poll()
            assert len(calls) == 2
            raw.update(
                num_reports=5,
                user_reports=[
                    ["Content must feature Path of Exile", 4],
                    "Another allegation",
                ],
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


def test_rule_and_flair_changes_and_freeform_report():
    raw = item(user_reports=["Proper use of Path of Exile and the Subreddit"])
    facts = p.facts_for(raw, ["rules"])
    plan = dict(
        action="approve", rule="none", quote="", why="A detailed gameplay discussion."
    )
    answers = [
        dict(name=k, type="predicate", probability=0.01 if k == "scope" else 0.99)
        for k in p.advice.CHECKS
    ]
    assert p.classify(facts, plan, answers)[0] == "clear"
    assert (
        p.classify(
            dict(
                facts,
                reports=["short, common, or clickbait content plus another violation"],
            ),
            plan,
            answers,
        )[0]
        == "review"
    )
    assert p.source_key(raw, ["old"]) != p.source_key(raw, ["new"])
    assert p.source_key(raw, ["old"]) != p.source_key(
        dict(raw, link_flair_text="Question"), ["old"]
    )
    assert not p.facts_for(dict(raw, body="[removed]"), ["rules"])


def test_blind_image_check_stays_separate_from_text_clears():
    import json

    flags = dict(
        readable=True, fits_game=True, answers_report=True, no_other_issue=True
    )
    facts = p.facts_for(
        item(
            user_reports=["Content must feature Path of Exile"],
            is_self=False,
            url="https://i.redd.it/a.jpg",
        ),
        ["rules"],
    )
    content = [dict(text=json.dumps(facts)), dict(type="image_url")]
    plan = dict(action="approve", rule="none", why="Testing hidden draft")

    def result(**kw):
        return dict(
            choices=[
                dict(
                    finish_reason="stop",
                    message=dict(content=json.dumps(dict(flags, **kw))),
                )
            ]
        )

    call = AsyncMock(
        side_effect=[result(), result(fits_game=False), result(readable=1)]
    )

    async def run():
        for expected in ("agreement", "review", "review"):
            assert await p.media_check(call, facts, content, plan) == expected
        assert "Testing hidden draft" not in str(call.await_args)
        assert await p.media_check(call, facts, content + [{}], plan) == "not eligible"
        assert (
            await p.media_check(call, facts, content, dict(plan, action="remove"))
            == "not eligible"
        )
        assert call.await_count == 3

    asyncio.run(run())


def test_limited_cases_use_rolling_read_times_and_record_transitions(tmp_path):
    async def run():
        store = BotStore(str(tmp_path / "db"))
        await store.connect()
        c = store._require_conn()
        try:
            raw = item(num_reports=3, user_reports=[["Spam", 3]])
            _, _, evidence, version = await p.observe(c, "sub", raw, ["old"], 100)
            assert await p.reserve(c, "sub", raw["name"], evidence, version, 100)
            assert await p.reserve(c, "sub", raw["name"], "other", version, 200)
            await c.execute("UPDATE preview_reads SET status='review'")
            for t in [30000, p.DAY + 99]:
                state = await p.observe(c, "sub", raw, ["new"], t)
                assert state[0] == "limited"
            events = await c.execute_fetchall("select outcome from preview_events order by rowid")
            assert [x[0] for x in events] == ["pending", "limited"]
            assert (await p.observe(c, "sub", raw, ["new"], p.DAY + 100))[0] == "pending"
            assert await p.reserve(c, "sub", raw["name"], state[2], version, p.DAY + 100)
            assert not await p.reserve(c, "sub", raw["name"], "another", version, p.DAY + 101)
        finally:
            await store.close()

    asyncio.run(run())


def test_negative_report_counts_neither_clear_nor_inflate_new_reports():
    assert p.advance(None, 100, -3) == ([], 0)
    assert p.advance(dict(increases="[]", total=-3), 200, 1) == ([[200, 1, 1]], 1)
    assert p.advance(dict(increases="[[50,2,2]]", total=2), 100, -1) == ([[50, 2, 2]], 2)
    assert p.open_report(item(created_utc=p.time.time()))
    for change in (dict(num_reports=-1), dict(num_reports=None), dict(num_reports=True),
                   dict(removed_by_category="moderator"), dict(reports_ignored=True),
                   dict(kind="comment"), dict(num_reports=0)):
        assert not p.open_report(item(created_utc=p.time.time(), **change))
    assert not p.open_report(item(created_utc=p.time.time() - 15 * p.DAY))


def test_quiet_list_reaches_every_page_and_rechecks_permissions(monkeypatch):
    from reddit_mod_from_discord.discord_ui import report_list as ui

    async def run():
        rows = [dict(name=f"t3_{i}", first=i) for i in range(43)]
        batch = [item(name=r["name"], created_utc=p.time.time()) for r in rows]
        batch[20].update(removed=True)
        batch[21].update(num_reports=-1)
        batch[22].update(subreddit="elsewhere")
        batch[-1].update(user_reports=["Threats"])
        client = Obj(_call=AsyncMock(return_value=dict(items=batch)),
                     review_state=AsyncMock(side_effect=ValueError))
        rt = Obj(reddit=client, settings=Obj(reddit_subreddit="testsub"))
        _, view = await ui.report_page(None, rt, rows, 0)
        assert len(view.children[0].options) == 20
        assert view.children[1].label == "Next"
        client.review_state.assert_not_awaited()
        i = Obj(response=AsyncMock(), edit_original_response=AsyncMock())
        monkeypatch.setattr(ui, "allowed", lambda *_: False)
        await view.children[1].callback(i)
        i.edit_original_response.assert_not_called()
        assert client._call.await_count == 1
        monkeypatch.setattr(ui, "allowed", lambda *_: True)
        await view.children[1].callback(i)
        page = i.edit_original_response.call_args.kwargs
        assert "21–40 of 43 · 17 open · 2 could not be verified" in page["content"]
        client.review_state.assert_awaited_once_with("t3_22")
        assert [x.label for x in page["view"].children[1:]] == ["Previous", "Next", "Refresh list"]
        await page["view"].children[2].callback(i)
        last = i.edit_original_response.call_args.kwargs["view"]
        assert last.children[0].options[-1].value == "t3_42"
        assert last.children[0].options[-1].label == "Priority #43 · Safety or moderator report"
        assert last.children[1].label == "Previous"
        monkeypatch.setattr(ui, "recent_reports", AsyncMock(return_value=rows[:2]))
        await last.children[-1].callback(i)
        fresh = i.edit_original_response.call_args.kwargs
        assert "1–2 of 2" in fresh["content"]
        assert len(fresh["view"].children) == 2
        pick = fresh["view"].children[0]
        pick.bot = Obj(_poll_once=AsyncMock(), store=Obj(
            get_alert_message=AsyncMock(return_value=(5, 6, False))))
        rt.setup_id = "sub"
        i.guild, i.guild_id, i.channel_id = Obj(), 4, 5
        monkeypatch.setattr(ui.Pick, "values", property(lambda self: ["t3_1"]))
        await pick.callback(i)
        updated = i.edit_original_response.call_args.kwargs
        assert "/4/5/6" in updated["content"] and "1–2 of 2" in updated["content"]
        assert len(updated["view"].children[0].options) == 2
        i.response.defer.assert_awaited_with()
        for raw in batch[20:40]:
            raw.update(num_reports=0, subreddit="testsub")
        await last.children[1].callback(i)
        back = i.edit_original_response.call_args.kwargs["view"]
        assert [x.label for x in back.children] == ["Previous", "Next", "Refresh list"]

    asyncio.run(run())
