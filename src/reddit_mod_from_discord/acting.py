"""Who is acting: the Discord mod whose button press or form the current task is handling."""

from __future__ import annotations

from contextvars import ContextVar

acting_discord_user: ContextVar[int | None] = ContextVar("acting_discord_user", default=None)

# Set while the bot acts without a press. The Reddit calls still need a linked mod, but that mod did nothing and gets no credit.
unprompted: ContextVar[bool] = ContextVar("unprompted", default=False)
