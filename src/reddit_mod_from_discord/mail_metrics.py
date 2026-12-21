"""Anonymous counts of mail actions, never individual interaction records."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
import logging
import time

_current = ContextVar("mail_attempt", default=None)


def form_usage(started, draft, body):
    seconds = time.monotonic() - started
    duration = "lt10" if seconds < 10 else "10-29" if seconds < 30 else "30-59" if seconds < 60 else "60+"
    edit = "custom" if not draft else "unchanged" if draft.strip() == body.strip() else "edited"
    return edit, duration


def checking(retry=False):
    current = _current.get()
    if current is not None:
        current["path"] = "retry" if retry or current["path"] == "retry" else "verified_again"


def delivery(ok):
    current = _current.get()
    if current is not None:
        current["result"] = "confirmed" if ok else "incomplete"


@asynccontextmanager
async def measure(store, action, usage=None):
    counts = {"path": "direct", "result": "stopped"}
    token = _current.set(counts)
    try:
        yield
    except Exception:
        if counts["result"] == "stopped":
            counts["result"] = "error"
        raise
    finally:
        _current.reset(token)
        if hasattr(store, "count_mail_action"):
            try:
                await store.count_mail_action(action, *(usage or ("none", "none")), counts["path"], counts["result"])
            except Exception:
                logging.getLogger(__name__).warning("Could not save aggregate mail counts")
