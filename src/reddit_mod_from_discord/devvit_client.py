"""Reddit access through the Devvit app's external endpoint.

The Devvit app (devvit/src/server/rpc.ts) answers {op, args} calls with items in the field names of
Reddit's JSON, so this reads them the same way RedditService reads Data API results. Actions are
taken by the app's account in the subreddit the app is installed in. A setup with
reddit_mod_accounts also names the Reddit account of the mod who asked for each action, for an app
that checks it against the subreddit's mod list.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import aiohttp

from reddit_mod_from_discord import mail_metrics
from reddit_mod_from_discord.acting import acting_discord_user, by_moderator, cause
from reddit_mod_from_discord.models import ReportedItem, ThingKind
from reddit_mod_from_discord.reddit_client import (
    RedditService,
    _squash_body_whitespace,
    _squash_whitespace,
    _truncate,
)
from reddit_mod_from_discord.removal_reasons import (
    RemovalReasonSet,
    parse_subreddit_rules,
    parse_toolbox_wiki_payload,
)
from reddit_mod_from_discord.safety import sanitize_http_url

logger = logging.getLogger("reddit_mod_from_discord")

REQUEST_TIMEOUT_S = 35  # Devvit server calls are cut off at 30s.
# About 1% of calls fail on Reddit's side with a 5xx ("app invocation failed", "token validation
# failed"). These ops are safe to repeat, so they get one retry; replies, bans and modmail don't.
RETRYABLE_OPS = {"mailOpen", "topicCheck", "whoami", "reports", "state", "commentExtras", "wiki", "rules", "modlog", "recentPosts", "authorComments", "approve", "remove", "lock", "ignoreReports"}
RETRY_DELAY_S = 1.0
# Calls that act on Reddit. Setups with reddit_mod_accounts send the acting mod with these.
MAIL_WRITES = {"mailReply", "mailResolve", "mailUnban", "mailNote", "mailFollowup", "mailReopen"}
ACTING_OPS = {"approve", "remove", "lock", "ignoreReports", "reply", "ban", "modmail", "feedbackRequest"}


class NoLinkedRedditMod(RuntimeError):
    pass


class DevvitApiError(RuntimeError):
    def __init__(self, op: str, status: int, message: str, *, retry_after: float = 0) -> None:
        super().__init__(f"Devvit {op} failed ({status}): {message}")
        self.op = op
        self.reason = message
        self.status = status
        self.retry_after = retry_after


class DevvitRedditService:
    def __init__(self, settings: Any, *, fallback: RedditService | None = None) -> None:
        if not settings.devvit_external_url or not settings.devvit_external_token:
            raise ValueError("Devvit mode needs DEVVIT_EXTERNAL_TOKEN and devvit_external_url")
        self.settings = settings
        self._url = settings.devvit_external_url
        self._token = settings.devvit_external_token
        # Removal messages go through the Data API while it lasts (see config.devvit_removal_messages).
        self._fallback = fallback
        self.log_action: Any = None  # keeps a record of every change made on Reddit
        self.finish_action: Any = None
        self._session: aiohttp.ClientSession | None = None
        self._app_username: str | None = None
        self._removal_reasons_cache: dict[tuple[str, str], tuple[float, RemovalReasonSet]] = {}

    def _acting_mod(self) -> str:
        discord_id = acting_discord_user.get()
        name = self.settings.reddit_mod_accounts.get(discord_id) if discord_id is not None else None
        if not name:
            raise NoLinkedRedditMod(
                f"your Discord account isn't linked to a Reddit mod account for r/{self.settings.reddit_subreddit}. "
                "Ask an admin to add it to the bot's reddit_mod_accounts."
            )
        return name

    async def _call(self, op: str, **args: Any) -> dict[str, Any]:
        if op not in ACTING_OPS | MAIL_WRITES or self.log_action is None:
            return await self._attempt(op, **args)
        return await self._logged(op, args, self._attempt(op, **args))

    async def _logged(self, op: str, args: dict[str, Any], call: Any) -> Any:
        entry = await self._log_start(op, args) if self.log_action else None
        try:
            result = await call
        except BaseException as exc:
            await self._log_end(entry, f"{type(exc).__name__}: {exc}"[:300])
            raise
        # A reply's body or a conversation doesn't belong in the outcome, only what happened.
        done = {k: v for k, v in (result if isinstance(result, dict) else {}).items() if isinstance(v, bool) or k in ("id", "permalink", "conversationId")}
        await self._log_end(entry, json.dumps(done) if done else "ok")
        return result

    async def _log_start(self, op: str, args: dict[str, Any]) -> int | None:
        """Written before the call, so that a crash halfway still leaves a trace. A failure here never stops the action."""
        try:
            why = dict(cause.get() or dict(by="bot", rule="not recorded"))
            user = acting_discord_user.get()
            sent = {k: v for k, v in args.items() if k not in ("subreddit", "id", "revision", "event") and v is not None}
            if op in MAIL_WRITES and by_moderator():  # their own words to a member stay on Reddit
                sent = {k: f"{len(v)} characters" if isinstance(v, str) and k in ("body", "note", "threadNote") else v
                        for k, v in sent.items()}
            return await self.log_action(
                op=op, target=args.get("id") or args.get("username") or args.get("recipient"),
                moderator=self.settings.reddit_mod_accounts.get(user) if by_moderator() else None, why=why, sent=sent)
        except Exception:
            logger.warning("Could not log %s before it ran", op, exc_info=True)
            return None

    async def _log_end(self, entry: int | None, outcome: str) -> None:
        try:
            if entry is not None:
                await self.finish_action(entry, outcome)
        except Exception:
            logger.warning("Could not log how an action ended", exc_info=True)

    async def _attempt(self, op: str, **args: Any) -> dict[str, Any]:
        if op in {"mailList", "mailOpen", "mailReply", "mailResolve", "mailUnban","mailNote","mailFollowup","mailReopen"} or (op in ACTING_OPS and self.settings.reddit_mod_accounts):
            args["actingMod"] = self._acting_mod()
        # A busy read may be the only way to verify an earlier write. Give
        # interactive checks time to recover without backing up inbox polls.
        receipt = mail_metrics.active() and op in {"mailOpen", "state"}
        attempts = 4 if receipt else 2
        for attempt in range(1, attempts + 1):
            try:
                result = await self._call_once(op, args)
                mail_metrics.event(op, attempt=attempt, result=result, status=200)
                return result
            except (DevvitApiError, aiohttp.ClientError, TimeoutError) as exc:
                mail_metrics.event(op, attempt=attempt, error=exc)
                if op in MAIL_WRITES:
                    raise  # Only _deliver_checked may retry a write, after reading the same turn.
                limited = isinstance(exc, DevvitApiError) and exc.status == 429
                if attempt == attempts or (not limited and (op not in RETRYABLE_OPS or
                        (isinstance(exc, DevvitApiError) and exc.status < 500))):
                    raise
                delay = RETRY_DELAY_S
                if receipt:
                    delay = max(getattr(exc, "retry_after", 0), delay * (2**attempt - 1))
                    if delay > 30 or (not limited and attempt >= 2):
                        raise
                    mail_metrics.checking()
                    mail_metrics.event("backoff", attempt=attempt, delay=delay)
                await asyncio.sleep(delay)
        raise AssertionError("Unreachable request state")

    async def _call_once(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S))
        start = time.monotonic()
        async with self._session.post(
            self._url,
            json={"op": op, "args": args},
            headers={"Accept": "application/json", "Authorization": f"Bearer {self._token}"},
        ) as resp:
            text = await resp.text()
            elapsed = time.monotonic() - start
            if elapsed >= 5:
                logger.info("Devvit slow call %s %.2fs subreddit=r/%s", op, elapsed, self.settings.reddit_subreddit)
            if resp.status != 200:
                try:
                    message = str((await resp.json(content_type=None)).get("error") or text)
                except Exception:
                    message = text[:200]
                retry = resp.headers.get("Retry-After", "")
                raise DevvitApiError(op, resp.status, message,
                                     retry_after=float(retry) if retry.isdecimal() else 0)
            data = await resp.json(content_type=None)
            return data if isinstance(data, dict) else {}

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    # --- reading -------------------------------------------------------------------------------

    def _media(self, raw: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
        link_url = sanitize_http_url(str(raw.get("url") or "")) if raw.get("url") else None
        thumbnail_url = sanitize_http_url(str(raw["thumbnail"])) if isinstance(raw.get("thumbnail"), str) else None
        media_url = link_url if link_url and RedditService._looks_like_image_url(link_url) else None
        return link_url, media_url, thumbnail_url

    def review_item(self, raw: dict[str, Any]) -> ReportedItem:
        kind: ThingKind = "comment" if raw.get("kind") == "comment" else "submission"
        link_url = media_url = thumbnail_url = None
        num_comments: int | None = None
        if kind == "submission":
            link_url, media_url, thumbnail_url = self._media(raw)
            parent = raw.get("parent_id")
            if isinstance(parent, str) and re.fullmatch(r"t3_[a-z0-9]{1,16}",parent):
                link_url = "https://www.reddit.com/comments/" + parent[3:] + "/"
            num_comments = int(raw.get("num_comments") or 0)
        subreddit = str(raw.get("subreddit") or self.settings.reddit_subreddit)
        permalink = sanitize_http_url(f"https://www.reddit.com{raw.get('permalink', '')}") or f"https://www.reddit.com/r/{subreddit}/"
        num_reports = int(raw.get("num_reports") or 0)
        user_reports, user_total = RedditService._parse_reports(raw.get("user_reports", []))
        mod_reports, mod_total = RedditService._parse_reports(raw.get("mod_reports", []))
        computed_total = user_total + mod_total
        if (num_reports <= 0 or num_reports < computed_total) and computed_total > 0:
            num_reports = computed_total
        return ReportedItem(
            fullname=str(raw.get("name")),
            kind=kind,
            subreddit=subreddit,
            author=str(raw.get("author") or "[deleted]"),
            permalink=permalink,
            link_url=link_url,
            media_url=media_url,
            thumbnail_url=thumbnail_url,
            title=_truncate(_squash_whitespace(str(raw.get("title") or ("Comment" if kind == "comment" else "Submission"))), 300),
            snippet=_truncate(_squash_body_whitespace(str(raw.get("body") or "")), 800),
            score=raw.get("score"),
            num_reports=num_reports,
            created_utc=float(raw.get("created_utc") or time.time()),
            num_comments=num_comments,
            locked=bool(raw.get("locked")),
            reports_ignored=bool(raw.get("ignore_reports")),
            removed=bool(raw.get("removed")),
            removed_by_category=raw.get("removed_by_category"),
            approved=bool(raw.get("approved")),
            user_reports=user_reports,
            mod_reports=mod_reports,
        )

    async def request_feedback(self, action: str, drafted_at: str | None = None) -> str:
        """Ask the app that keeps the feedback megathread for a dry run or a draft, or to publish a draft.

        Returns an ID for `feedback_answer`.
        """
        request_id = uuid.uuid4().hex
        args = {"draftedAt": drafted_at} if drafted_at else {}
        await self._call("feedbackRequest", id=request_id, action=action, **args)
        return request_id

    async def feedback_answer(self, request_id: str) -> dict[str, Any] | None:
        answer = await self._feedback_page("feedback_request_status")
        return answer if answer and answer.get("id") == request_id else None

    async def discussion_evidence(self, fullname):
        return await self._call("discussionEvidence", id=fullname)

    async def crosspost_context(self, fullname: str):
        return (await self._call("crosspostContext", id=fullname)).get("source")

    async def recent_posts(self) -> list[dict[str, Any]]:
        return (await self._call("recentPosts")).get("items", [])

    async def author_comments(self, fullname: str) -> list[str]:
        return (await self._call("authorComments", id=fullname)).get("items", [])

    async def review_state(self, fullname: str) -> dict[str, object]:
        raw = (await self._call("state", id=fullname)).get("item") or {}
        if raw.get("name") != fullname or raw.get("subreddit", "").casefold() != self.settings.reddit_subreddit.casefold():
            raise ValueError("Unexpected review target")
        return raw

    async def mail_signals(self) -> list[dict[str, Any]]:
        return (await self._call("mailSignals")).get("items", [])

    async def review_attention(self) -> dict[str, Any] | None:
        return await self._call("reviewQueue")

    async def feedback_topics(self) -> dict[str, Any] | None:
        return await self._call("topicCheck")

    async def _feedback_page(self, page: str) -> dict[str, Any] | None:
        content = (await self._call("wiki", page=page)).get("content")
        if not isinstance(content, str):
            return None
        try:
            # Reddit escapes &, < and > in wiki pages.
            answer = json.loads(html.unescape(content))
        except ValueError:
            return None
        return answer if isinstance(answer, dict) else None

    async def fetch_reports(self) -> list[ReportedItem]:
        data = await self._call("reports", limit=min(self.settings.max_reports_per_poll, 100))
        self.report_sample = {r["name"]: r for r in data.get("items", []) if isinstance(r,dict) and r.get("kind")=="submission" and r.get("name")}
        items = [self.review_item(raw) for raw in data.get("items", []) if isinstance(raw, dict) and raw.get("name")]
        items.sort(key=lambda item: item.created_utc)
        return items

    async def refresh_state(self, fullname: str) -> dict[str, object]:
        raw = (await self._call("state", id=fullname)).get("item") or {}
        state: dict[str, object] = {
            "locked": bool(raw.get("locked")),
            "reports_ignored": bool(raw.get("ignore_reports")),
            "removed": bool(raw.get("removed")),
            "removed_by_category": raw.get("removed_by_category"),
            "approved": bool(raw.get("approved")),
            "num_reports": max(0, int(raw.get("num_reports") or 0)),
        }
        if (fullname.startswith("t3_") and raw.get("name")==fullname and
                raw.get("author")=="[deleted]" and raw.get("body")=="[deleted]" and
                raw.get("subreddit","").casefold()==self.settings.reddit_subreddit.casefold()):
            state["author_deleted"]=True
            state["escalated"]=bool(raw.get("mod_reports") or (raw.get("score") or 0)>500
                                    or (raw.get("num_comments") or 0)>100 or (raw.get("num_reports") or 0)>=5)
        if isinstance(raw.get("num_comments"), (int, float)):
            state["num_comments"] = max(0, int(raw["num_comments"]))
        return state

    async def fetch_comment_extras(self, fullname: str) -> dict[str, object]:
        if not fullname.startswith("t1_"):
            return {}
        try:
            data = await self._call("commentExtras", id=fullname)
        except Exception:
            logger.exception("Failed to fetch comment context for %s", fullname)
            return {}
        extras: dict[str, object] = {"parent_author": None, "parent_body": None, "parent_is_nested": False}
        parent = data.get("parent")
        if isinstance(parent, dict):
            extras["parent_author"] = str(parent.get("author") or "[deleted]")
            extras["parent_body"] = _truncate(_squash_body_whitespace(str(parent.get("body") or "")), 300)
            extras["parent_is_nested"] = str(parent.get("parent_id") or "").startswith("t1_")
        post = data.get("post")
        if isinstance(post, dict):
            is_self = bool(post.get("is_self"))
            extras["post_is_self"] = is_self
            if is_self:
                extras["post_selftext"] = _truncate(_squash_body_whitespace(str(post.get("body") or "")), 300)
            else:
                extras["link_url"], extras["media_url"], extras["thumbnail_url"] = self._media(post)
        return extras

    # --- acting --------------------------------------------------------------------------------

    async def approve_item(self, fullname: str) -> None:
        await self._call("approve", id=fullname)

    async def remove_item(self, fullname: str, spam: bool, mod_note: str = "") -> None:
        await self._call("remove", id=fullname, spam=spam, modNote=mod_note.strip())

    async def set_lock(self, fullname: str, locked: bool) -> None:
        await self._call("lock", id=fullname, locked=locked)

    async def set_ignore_reports(self, fullname: str, ignored: bool) -> None:
        await self._call("ignoreReports", id=fullname, ignored=ignored)

    async def reply(self, fullname: str, body: str, sticky: bool, lock: bool) -> str | None:
        data = await self._call("reply", id=fullname, body=body, sticky=sticky, lock=lock)
        permalink = data.get("permalink")
        return sanitize_http_url(f"https://www.reddit.com{permalink}") if isinstance(permalink, str) and permalink else None

    async def ban_user(
        self,
        subreddit_name: str,
        username: str,
        duration_days: int | None,
        ban_reason: str,
        mod_note: str,
        ban_message: str,
    ) -> str | None:
        await self._call(
            "ban",
            subreddit=subreddit_name,
            username=username,
            durationDays=duration_days,
            reason=ban_reason,
            note=mod_note,
            message=ban_message,
        )
        return f"https://www.reddit.com/r/{subreddit_name}/about/log/?type=banuser"

    async def inbox(self, *, appeals: bool) -> dict[str, Any]:
        return await self._call("mailList", subreddit=self.settings.reddit_subreddit, appeals=appeals)

    async def open_mail(self, conversation: str, *, before: int | None = None) -> dict[str, Any]:
        return await self._call("mailOpen", subreddit=self.settings.reddit_subreddit, id=conversation,
                                **({"before": before} if before else {}))

    async def _deliver(self, op, cid, revision, *, close=False, body=None, post=None):
        result = await self._deliver_checked(op,cid,revision,close=close,body=body,post=post)
        mail_metrics.event("outcome", result=result)
        mail_metrics.delivery((not post or result.get("approved")) and (not body or result.get("sent"))
                              and (not close or result.get("closed")))
        return result

    async def _deliver_checked(self, op, cid, revision, *, close, body, post):
        """A lost response may hide a successful write. Reconcile each step on the same turn."""
        args = dict(subreddit=self.settings.reddit_subreddit, id=cid, revision=revision)
        if op == "mailResolve":
            args["close"] = close
        if body:
            args["body"] = body
        if post:
            args["post"] = post
        parts = revision.split("/")
        confirmed = {}
        for attempt in range(2):
            if attempt:
                mail_metrics.checking(retry=True)
            failure = None
            try:
                result = await self._call(op, **args)
                confirmed.update({k: True for k in ("approved","sent","closed") if result.get(k) is True})
                if (not post or confirmed.get("approved")) and (not body or confirmed.get("sent")) and (
                        not close or confirmed.get("closed")):
                    return confirmed
            except (aiohttp.ClientError, TimeoutError, DevvitApiError, json.JSONDecodeError) as exc:
                failure = exc
                if isinstance(exc, DevvitApiError) and exc.status < 500 and exc.status not in (409,429):
                    raise
                if len(parts)<3 or not parts[1].isdigit():
                    raise
            if len(parts)<3 or not parts[1].isdigit():
                return confirmed
            mail_metrics.checking()
            wait = RETRY_DELAY_S
            if isinstance(failure, DevvitApiError) and failure.status == 429:
                if failure.retry_after > 30:
                    return dict(confirmed, unconfirmed=True)
                wait = max(failure.retry_after, RETRY_DELAY_S * (3 if attempt == 0 else 7))
            mail_metrics.event("verify", attempt=attempt+1, delay=wait)
            await asyncio.sleep(wait)
            try:
                live = await self.open_mail(cid)
                if live.get("id") != cid or not live.get("revision"):
                    return dict(confirmed, changed=True)
                if post and not confirmed.get("approved"):
                    item = await self.review_state(post)
                    if item.get("approved") and not item.get("removed") and not item.get("removed_by_category"):
                        confirmed["approved"] = True
                current = live["revision"].split("/")
                same_turn = live.get("lastMemberId") == parts[2]
                tail = (live.get("messages") or [{}])[-1]
                exact = (same_turn and body and len(current)>=3 and current[1]==str(int(parts[1])+1)
                         and tail.get("mod") and not live.get("privateUpdate")
                         and (tail.get("text") or "").strip()==body.strip())
                if exact:
                    confirmed["sent"] = True
                if live.get("archived") and (exact or (not body and current[1:3]==parts[1:3])):
                    confirmed["closed"] = True
                if close and exact and live.get("canArchive") and not live.get("archived") and not confirmed.get("closed"):
                    # Only archive the exact reply on this turn. Never re-submit its text.
                    try:
                        mail_metrics.checking(retry=True)
                        ack = await self._call("mailResolve", subreddit=self.settings.reddit_subreddit,
                                               id=cid,revision=live["revision"],close=True)
                        if ack.get("closed"):
                            confirmed["closed"] = True
                    except (DevvitApiError, aiohttp.ClientError, TimeoutError, json.JSONDecodeError):
                        check = await self.open_mail(cid)
                        if (check.get("archived") and check.get("id")==cid and
                                check["revision"].split("/")[1:3]==current[1:3]):
                            confirmed["closed"] = True
                if confirmed:
                    return confirmed
                if live["revision"]!=revision or live.get("archived") or not (
                        live.get("canReply") or (live.get("canArchive") and close and not post and not body)):
                    return {"changed":True}
                if not failure:
                    return {"blocked":True}
                if isinstance(failure, DevvitApiError) and failure.status==409:
                    candidates = live.get("context") or []
                    retryable = (failure.reason == "approval preflight conflict" and op == "mailResolve"
                                 and post and post.startswith("t3_") and same_turn and live.get("canReply")
                                 and len(candidates) == 1 and candidates[0].get("id") == post
                                 and candidates[0].get("restorable") and not candidates[0].get("restoreBlock")
                                 and not candidates[0].get("differentAuthor") and not item.get("approved")
                                 and item.get("removed_by_category") in ("moderator", "automod_filtered"))
                    if not retryable or attempt:
                        if failure.reason == "turn already claimed":
                            return {"claimed": True}
                        return {"blocked":True}
                # Same immutable request only. Devvit atomically claims the turn and approval
                # before writes. Even a slow first request cannot send a second reply.
            except (DevvitApiError, aiohttp.ClientError, TimeoutError, json.JSONDecodeError, ValueError):
                if confirmed:
                    return confirmed
                raise
        return {"unconfirmed":True}

    async def resolve_mail(self, cid, revision, *, close, body=None, post=None):
        return await self._deliver("mailResolve",cid,revision,close=close,body=body,post=post)

    async def reopen_mail(self, cid, revision, event):
        return await self._call("mailReopen", subreddit=self.settings.reddit_subreddit,
                                id=cid, revision=revision, event=event)

    async def followup_mail(self, cid, revision, event, body):
        return await self._call("mailFollowup", subreddit=self.settings.reddit_subreddit,
                                id=cid, revision=revision, event=event, body=body)

    async def private_mail_note(self, cid, revision, note, *, close):
        return await self._call("mailNote", subreddit=self.settings.reddit_subreddit,
                                id=cid, revision=revision, close=close, note=note)

    async def appeal_reply(self, cid, revision, ban_key, body, thread_note, *, lift):
        return await self._call("mailUnban" if lift else "mailResolve", subreddit=self.settings.reddit_subreddit,
                                id=cid, revision=revision, close=True, body=body, banKey=ban_key,
                                threadNote=thread_note)

    async def lift_ban(self, cid, revision, ban_key, body, note):
        return await self._call("mailUnban", subreddit=self.settings.reddit_subreddit,
                                id=cid, revision=revision, close=True, body=body, banKey=ban_key,
                                **({"note":note} if note else {}))

    async def reply_to_mail(self, conversation: str, revision: str, body: str) -> bool:
        result = await self._deliver("mailReply",conversation,revision,body=body)
        return result.get("sent") is True

    async def send_modmail(
        self,
        subreddit_name: str,
        recipient: str,
        subject: str,
        body: str,
        author_hidden: bool,
    ) -> str | None:
        data = await self._call(
            "modmail", subreddit=subreddit_name, recipient=recipient, subject=subject, body=body, authorHidden=author_hidden
        )
        conv_id = data.get("conversationId")
        return f"https://mod.reddit.com/mail/perma/{conv_id}" if isinstance(conv_id, str) and conv_id else None

    async def send_removal_message(
        self,
        fullname: str,
        message_body: str,
        message_title: str,
        mod_note: str,
        public_as_subreddit: bool,
    ) -> None:
        if self._fallback is not None and not self.settings.devvit_removal_messages:
            await self._logged("remove", dict(id=fullname, body=message_body, modNote=mod_note), self._fallback.send_removal_message(
                fullname, message_body, message_title, mod_note, public_as_subreddit))
            return
        # Without the Data API the message is a distinguished reply from the app's account,
        # stickied on posts.
        await self.remove_item(fullname, spam=False, mod_note=mod_note)
        await self.reply(fullname, message_body.strip(), sticky=True, lock=False)

    async def fetch_removal_reasons(self, subreddit_name: str, *, kind: ThingKind) -> RemovalReasonSet:
        normalized = ((subreddit_name or "").strip() or (self.settings.reddit_subreddit or "")).strip()
        cache_key = (normalized.lower(), kind)
        now = time.time()
        cached = self._removal_reasons_cache.get(cache_key)
        if cached is not None and cached[0] > now:
            return cached[1]
        ttl_ok_s, ttl_fail_s = 7 * 24 * 3600, 10 * 60

        try:
            toolbox_raw = (await self._call("wiki", subreddit=normalized, page="toolbox")).get("content")
        except Exception:
            toolbox_raw = None
        if isinstance(toolbox_raw, str) and toolbox_raw.strip():
            parsed = parse_toolbox_wiki_payload(toolbox_raw, kind=kind)
            if parsed is not None:
                if kind=="submission":
                    from .discord_ui.stream_promo import with_title_reason
                    parsed=with_title_reason(parsed)
                self._removal_reasons_cache[cache_key] = (now + ttl_ok_s, parsed)
                return parsed

        try:
            rules_raw = (await self._call("rules", subreddit=normalized)).get("rules") or []
        except Exception:
            rules_raw = []
        parsed_rules = parse_subreddit_rules(rules_raw, kind=kind)
        if parsed_rules is not None:
            self._removal_reasons_cache[cache_key] = (now + ttl_ok_s, parsed_rules)
            return parsed_rules

        empty = RemovalReasonSet(source="none", header="", footer="", reasons=[])
        self._removal_reasons_cache[cache_key] = (now + ttl_fail_s, empty)
        return empty

    async def _own_username(self) -> str:
        """The app's account. Its actions are already on the cards that asked for them."""
        if self._app_username is None:
            try:
                self._app_username = str((await self._call("whoami")).get("appUser") or "").lower()
            except Exception:
                return ""
        return self._app_username

    async def fetch_recent_modlog_entries(
        self,
        subreddit_name: str,
        *,
        limit: int,
        min_created_utc: float | None = None,
    ) -> list[tuple[str, float, str]]:
        own = await self._own_username()
        data = await self._call("modlog", subreddit=subreddit_name, limit=limit)
        entries: list[tuple[str, float, str]] = []
        for raw in data.get("entries", []):
            if not isinstance(raw, dict):
                continue
            created_utc = float(raw.get("created_utc") or 0.0)
            if min_created_utc is not None and created_utc and created_utc < min_created_utc:
                break
            mod_name = str(raw.get("mod") or "unknown")
            # The state read immediately after a decision can still be stale.
            # Keep our final decisions so the next poll can reconcile the card.
            if mod_name.lower() == own and raw.get("action") not in (
                "removelink", "approvelink", "removecomment", "approvecomment"
            ):
                continue
            target = raw.get("target_fullname")
            if not isinstance(target, str) or not target.startswith(("t1_", "t3_")):
                continue
            stamp = (
                datetime.fromtimestamp(created_utc, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if created_utc
                else "unknown time"
            )
            details = raw.get("details")
            extra = f" ({details})" if details else ""
            entries.append((target, created_utc, f"{stamp} - u/{mod_name}: {raw.get('action') or 'unknown'} [modlog]{extra}"))
        return entries

    async def test_auth(self) -> str:
        data = await self._call("whoami")
        return f"Devvit app u/{data.get('appUser')} reachable in r/{data.get('subreddit')}"
