"""Redraw cards one at a time. Discord allows few edits to messages over an hour old in a channel."""
from __future__ import annotations

import asyncio
import logging

import discord

log = logging.getLogger(__name__)
_ATTEMPTS = 12
_RETRY_S = 10
_PRESS_TIMEOUT_S = 10
_YIELD_S = 30


async def through_press(interaction, message_id, **content) -> bool:
    """Edit the card with the button press itself, which has its own allowance."""
    answered = (discord.InteractionResponseType.deferred_message_update, discord.InteractionResponseType.message_update)
    message = getattr(interaction, "message", None)
    if not message or message.id != message_id or interaction.response.type not in answered or interaction.is_expired():
        return False
    try:
        async with asyncio.timeout(_PRESS_TIMEOUT_S):
            await interaction.edit_original_response(**content)
        return True
    except (discord.HTTPException, TimeoutError) as exc:
        log.info("Card %s not updated through the press (%s)", message_id, type(exc).__name__)
        return False


class CardEdits:
    def __init__(self) -> None:
        self._waiting = {}
        self._task = None
        self._channel = asyncio.Lock()

    def later(self, message_id, draw) -> None:
        """Queue a redraw. draw() reads the saved card, so a newer request replaces an older one."""
        self._waiting[message_id] = draw
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def background(self, edit):
        """Routine refreshes let moderators' cards go first, without holding up the queue for long."""
        for _ in range(_YIELD_S):
            if not self._waiting:
                break
            await asyncio.sleep(1)
        async with self._channel:
            return await edit()

    async def _run(self) -> None:
        tries = {}
        while self._waiting:
            message_id = next(iter(self._waiting))
            draw = self._waiting.pop(message_id)
            try:
                async with self._channel:
                    done = await draw()
            except Exception:
                log.exception("Card %s redraw failed", message_id)
                done = False
            if done or message_id in self._waiting:
                continue
            tries[message_id] = tries.get(message_id, 0) + 1
            if tries[message_id] >= _ATTEMPTS:
                log.error("Card %s could not be redrawn. It will be tried again after a restart.", message_id)
                continue
            self._waiting[message_id] = draw
            await asyncio.sleep(_RETRY_S)


EDITS = CardEdits()
