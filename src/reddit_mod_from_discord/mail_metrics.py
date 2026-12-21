"""Anonymous aggregate counts and short-lived operational traces without message content."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
import logging
import time
import secrets

_current = ContextVar("mail_attempt", default=None)


def form_usage(started, draft, body):
    seconds = time.monotonic() - started
    duration = "lt10" if seconds < 10 else "10-29" if seconds < 30 else "30-59" if seconds < 60 else "60+"
    edit = "custom" if not draft else "unchanged" if draft.strip() == body.strip() else "edited"
    return edit, duration


def event(stage, *, error=None, status=None, attempt=0, delay=0, result=None):
    info = _current.get()
    if info is None:
        return
    if error is not None:
        status = getattr(error, "status", None)
    flags = ",".join(k for k in ("sent", "approved", "closed", "noted", "unbanned", "changed",
                                  "blocked", "claimed", "unconfirmed") if (result or {}).get(k) is True)
    # The suffix is the six digits already in the moderator's thread title.
    # Never log the thread, participant, actor, payload, exception text or revision.
    logging.getLogger("reddit_mod_from_discord").log(
        logging.WARNING if error or stage in ("unsynced", "incomplete", "stopped") else logging.INFO,
        "mail case=%s trace=%s op=%s stage=%s try=%d path=%s status=%s error=%s flags=%s wait=%.1f elapsed_ms=%d",
        info["case"], info["trace"], info["action"], stage, attempt, info["path"],
        status if isinstance(status, int) else "-", type(error).__name__ if error else "-",
        flags or "-", delay, (time.monotonic()-info["start"])*1000)


def active():
    return _current.get() is not None


def checking(retry=False):
    current = _current.get()
    if current is not None:
        current["path"] = "retry" if retry or current["path"] == "retry" else "verified_again"


def delivery(ok):
    current = _current.get()
    if current is not None:
        current["result"] = "confirmed" if ok else "incomplete"


@asynccontextmanager
async def measure(store, action, usage=None, *, card=None):
    counts = {"path": "direct", "result": "stopped", "trace": secrets.token_hex(4),
              "action": action, "case": str(card)[-6:] if isinstance(card, int) else "-", "start": time.monotonic()}
    token = _current.set(counts)
    try:
        event("start")
        yield
    except Exception as exc:
        event("exception", error=exc)
        if counts["result"] == "stopped":
            counts["result"] = "error"
        raise
    finally:
        event(counts["result"])
        _current.reset(token)
        if hasattr(store, "count_mail_action"):
            try:
                await store.count_mail_action(action, *(usage or ("none", "none")), counts["path"], counts["result"])
            except Exception:
                logging.getLogger(__name__).warning("Could not save aggregate mail counts")
