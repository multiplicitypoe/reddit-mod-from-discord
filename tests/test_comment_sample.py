import sqlite3
from pathlib import Path
import runpy

sample = runpy.run_path(str(Path(__file__).parents[1] / "tools/sample_comment_decisions.py"))["sample"]


def test_sample_is_blind_repeatable_and_allows_a_full_day_for_reversals():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE modlog_entries (setup_id, fullname, created_utc, line)")
    for setup in ("one", "two"):
        for name, at, actor, action in [
            ("a", 1, "helper", "remove"), ("a", 2, "helper", "remove"),
            ("b", 86200, "helper", "approve"), ("b", 172599, "other", "remove"),
            ("c", 33, "helper", "approve"), ("c", 86433, "other", "remove"),
            ("d", 86400, "helper", "remove"), ("e", 34, "other", "remove"),
        ]:
            db.execute("INSERT INTO modlog_entries VALUES (?,?,?,?)",
                       (setup, "t1_"+name, at, f"Date UTC - u/{actor}: {action}comment [modlog] (detail)"))
    db.execute("PRAGMA query_only=ON")
    result = sample(db, ["one"], "Helper", 0, 5)
    assert sorted(result["review"]) == [["one","t1_a"],["one","t1_c"]]
    assert result["key"] == {"one/t1_a":"removecomment","one/t1_c":"approvecomment"}
    assert result["counts"]["one"]["opposite_within_day"] == 1
    assert result == sample(db, ["one"], "helper", 0, 5)
