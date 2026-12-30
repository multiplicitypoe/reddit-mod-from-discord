import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from reddit_mod_from_discord.discord_ui import curses  # noqa: E402

CURSE = dict(answers=[dict(probability=.99), dict(choice="community")])


@pytest.mark.parametrize("body,asked", [
    ("My bow dropped a mirror. All these 'WTFF' and 'fuck you' were well appreciated. Love you, frogs.", False),
    ("The boss basically says \u201cfuck you\u201d to every bow.", False),
    ("It's a bow, isn't it? Fuck you, that's why.", True),
    ("Fuck you, and I don't care what the 'experts' say about bows.", True),
])
def test_repeating_what_somebody_said_is_not_a_curse(monkeypatch, body, asked):
    request = AsyncMock(return_value=CURSE)
    monkeypatch.setattr(curses, "request", request)
    assert asyncio.run(curses.at_person("key", "My bow", body)) is asked
    assert request.await_count == asked
