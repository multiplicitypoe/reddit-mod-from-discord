from pathlib import Path
import runpy

lookup = runpy.run_path(str(Path(__file__).parents[1] / "tools/compare_comment_decisions.py"))["precedents"]


def test_candidates_are_older_distinct_and_independent_of_target_outcome():
    def case(key, **changes):
        return dict(dict(sub="one", author=key, post=key, at=1, created=0,
                         human=True, outcome="app"), **changes)

    cases = {
        "a": case("a"),
        "b": case("b", at=2, outcome="rem"),
        "c": case("c", at=3),
        "reply": case("d", post="focus"),
        "self": case("d", author="focus"),
        "late": case("d", at=10),
        "same": case("d", post="a", at=0),
        "automatic": case("d", human=False),
        "elsewhere": case("d", sub="two"),
        "different": case("d"),
        "missing": case("d"),
        "focus": case("focus", at=15, created=10, human=False),
    }
    features = {key: dict(target="game", act="compare", tone="plain") for key in cases}
    features["different"]["target"] = "group"
    del features["missing"]
    expected = dict(examples=["c", "b"], counts={"app": 2, "rem": 1})
    assert lookup(cases, features)["focus"] == expected
    cases["focus"]["outcome"] = "rem"
    assert lookup(cases, features)["focus"] == expected
    features["focus"]["tone"] = "ambiguous"
    assert "focus" not in lookup(cases, features)
