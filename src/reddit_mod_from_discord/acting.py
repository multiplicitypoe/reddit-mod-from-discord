"""Who or what is acting: the moderator the Reddit calls are made for, and what set the current task off."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

acting_discord_user: ContextVar[int | None] = ContextVar("acting_discord_user", default=None)

# The Reddit calls always need a linked moderator, so the bot borrows the server owner's link when it acts by itself.
# Only a task that says so here was started by a person. Everything else is the bot's own doing.
cause: ContextVar[dict[str, Any] | None] = ContextVar("cause", default=None)


def pressed(interaction: Any, button: str | None = None) -> None:
    """A moderator pressed something, so the rest of this task is theirs."""
    data = getattr(interaction, "data", None)
    data = data if isinstance(data, dict) else {}
    cause.set(dict(by="moderator", user=interaction.user.id, button=button or data.get("custom_id") or data.get("name"),
                   card=getattr(getattr(interaction, "message", None), "id", None)))


def by_moderator() -> bool:
    return (cause.get() or {}).get("by") == "moderator"
