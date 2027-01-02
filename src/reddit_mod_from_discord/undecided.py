"""Notices when held posts or comments stop getting decisions, whatever the cause.

Filters hide them until a moderator or an app decides. When an app that does that breaks, nothing looks wrong: they just
stay hidden, and a busy queue looks busy. So this compares the latest holds in the mod log with how it normally goes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

DAY_S = 86400
GRACE_S = 45 * 60  # most are decided well before this
LATEST, FEWEST = 20, 10  # a quiet subreddit needs longer to tell
BROKEN = 0.4  # the share decided
NORMAL = 0.7
HISTORY_S = 21 * DAY_S
KINDS = {"t1_": "comments", "t3_": "posts"}

HELD = re.compile(r"- u/(?:AutoModerator|reddit): remove(?:link|comment)\b")
FILTERS = re.compile(r"- u/(?:AutoModerator|reddit|Anti-Evil Operations): ")


@dataclass(frozen=True)
class Hold:
    at: float
    decided: float | None


@dataclass(frozen=True)
class Stuck:
    hidden: int
    latest: int
    since: float


def holds(entries: list[tuple[str, float, str]]) -> list[Hold]:
    """What filters held, oldest first. Shadowbanned accounts stay hidden on purpose."""
    lines: dict[str, list[tuple[float, str]]] = {}
    for fullname, at, line in entries:
        lines.setdefault(fullname, []).append((at, line))
    found = []
    for history in lines.values():
        held = [at for at, line in history if HELD.search(line)]
        if not held or any("shadowban" in line.casefold() for _, line in history):
            continue
        first = min(held)
        found.append(Hold(first, min((at for at, line in history if at >= first and not FILTERS.search(line)), default=None)))
    return sorted(found, key=lambda hold: hold.at)


def decided(some: list[Hold], now: float) -> float:
    return sum(hold.decided is not None and hold.decided <= now for hold in some) / len(some)


def stuck(all_holds: list[Hold], now: float, known: bool = False) -> Stuck | None:
    """The latest holds, if most are still hidden although most of the earlier ones weren't.

    A `known` problem is over only once decisions are back to normal, so a few stray ones don't count as a recovery.
    """
    latest = [hold for hold in all_holds if now - DAY_S < hold.at < now - GRACE_S][-LATEST:]
    if len(latest) < FEWEST or decided(latest, now) >= (NORMAL if known else BROKEN):
        return None
    # A break can last for days before anyone looks, so any earlier day that went well is enough.
    days: dict[int, list[Hold]] = {}
    for hold in all_holds:
        if hold.at < latest[0].at:
            days.setdefault(int(hold.at // DAY_S), []).append(hold)
    if not any(len(day) >= FEWEST and decided(day, now) >= NORMAL for day in days.values()):
        return None
    hidden = [hold for hold in latest if hold.decided is None]
    return Stuck(len(hidden), len(latest), hidden[0].at) if hidden else None
