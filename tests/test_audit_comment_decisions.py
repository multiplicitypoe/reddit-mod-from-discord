import asyncio
import json
from pathlib import Path
import runpy

import pytest

audit = runpy.run_path(str(Path(__file__).parents[1] / "tools/audit_comment_decisions.py"))


def test_only_the_conversation_is_supplied():
    item = dict(sub="one", body="Use the left sock slot.", author="hidden", reports=9,
                parent_id="t3_a", outcome="removecomment")
    parent = dict(sub="one", id="t3_a", body="How do I equip two left boots?")
    render = audit["review_input"]
    assert json.loads(render(item, parent, "one")) == {"parent": parent["body"], "reply": item["body"]}
    for change in (dict(staff=True), dict(edited=True), dict(sub="two"), dict(body="[removed]"),
                   dict(body="u/example"), dict(body="https://example.org"), dict(parent_id="t3_b")):
        assert render(item | change, parent, "one") is None
    for other in (None, parent | dict(sub="two"), parent | dict(edited=True)):
        assert render(item, other, "one") is None


def test_keeps_both_directions_and_conflicts_separate():
    answers = [dict(contribution="answer", conduct=c, judgment=j)
               for c, j in [("none", "keep"), ("attack", "remove"), ("attack", "keep")]]
    rows = [["one", "a"], ["two", "b"], ["one", "c"], ["one", "d"], ["two", "e"]]
    sample = dict(review=rows, key={s+"/"+k: "approvecomment" if s == "two" else "removecomment" for s,k in rows})
    result = audit["summarize"](sample, answers + [None, answers[0]])
    assert result["one"]["counts"]["removecomment"] == dict(lost_contribution=1, ambiguous=1, unavailable=1)
    assert result["two"]["counts"]["approvecomment"] == dict(possible_violation=1, no_flag=1)
    assert [r["id"] for r in result["two"]["inspect"]] == ["b"]
    with pytest.raises(ValueError):
        audit["summarize"](sample, answers)


def test_failed_reviews_never_count_as_correct_or_shift_the_key():
    async def ask(row, questions):
        assert row in ("partial", "bad", "ok", "failure")
        if row == "failure":
            raise TimeoutError()
        values = ["answer", "none", "keep" if row != "bad" else "unknown"]
        answers = [dict(type="choice", name=q["name"], choice=v) for q,v in zip(questions, values, strict=True)]
        return dict(answers=answers[:1] if row == "partial" else answers)

    results = asyncio.run(audit["review"]([None, "partial", "failure", "ok", "bad"], ask))
    assert results == [None, None, None, dict(contribution="answer", conduct="none", judgment="keep"), None]


def test_two_communities_batched_in_the_original_blind_order():
    from types import SimpleNamespace as Item

    asked = []
    def client(setup):
        def info(fullnames):
            asked.append((setup, fullnames))
            for name in fullnames:
                if name != "gone":
                    yield Item(name=name, subreddit=setup, author="anonymous", distinguished=None,
                               edited=False, parent_id="post", body=setup, title="Question")
        return Item(info=info)

    async def judge(text, questions):
        tag = "answer" if json.loads(text)["reply"] == "one" else "social"
        return dict(answers=[dict(name=q["name"], type="choice", choice=v)
                             for q, v in zip(questions, [tag, "none", "keep"], strict=True)])

    selected = [("two", "b"), ("one", "a"), ("two", "gone"), ("two", "c")]
    result = asyncio.run(audit["assess_sample"](selected, client, judge))
    assert [r and r["contribution"] for r in result] == ["social", "answer", None, "social"]
    assert asked == [("one", ["a"]), ("one", ["post"]), ("two", ["b", "gone", "c"]), ("two", ["post"])]
