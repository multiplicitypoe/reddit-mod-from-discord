"""Who is acting: the Discord mod whose button press or form the current task is handling."""

from __future__ import annotations

from contextvars import ContextVar

acting_discord_user: ContextVar[int | None] = ContextVar("acting_discord_user", default=None)
