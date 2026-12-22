from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

ThingKind = Literal["submission", "comment"]


# Who is holding an item that nobody has decided on yet, by the category Reddit gives it.
_HELD_BY = {"automod_filtered": "AutoModerator", "reddit": "Reddit's filters"}


@dataclass(frozen=True)
class ReportedItem:
    fullname: str
    kind: ThingKind
    subreddit: str
    author: str
    permalink: str
    link_url: str | None
    media_url: str | None
    thumbnail_url: str | None
    title: str
    snippet: str
    num_reports: int
    created_utc: float
    num_comments: int | None
    locked: bool
    reports_ignored: bool
    removed: bool
    approved: bool
    user_reports: list[str] = field(default_factory=list)
    mod_reports: list[str] = field(default_factory=list)
    score: int | None = None
    removed_by_category: str | None = None


@dataclass
class ReportViewPayload:
    fullname: str
    kind: ThingKind
    subreddit: str
    author: str
    permalink: str
    link_url: str | None
    media_url: str | None
    thumbnail_url: str | None
    title: str
    snippet: str
    num_reports: int
    created_utc: float
    num_comments: int | None
    locked: bool
    reports_ignored: bool
    removed: bool
    approved: bool
    user_reports: list[str]
    mod_reports: list[str]
    # The following are only ever set for kind == "comment", fetched once
    # (RedditApi.fetch_comment_extras) when the report is first turned into
    # a message, then persisted on the payload rather than refetched.
    parent_author: str | None = None
    parent_body: str | None = None
    # True when parent_author is itself a reply to another comment, i.e.
    # there's a grandparent beyond what's shown.
    parent_is_nested: bool = False
    # None: not fetched. True: the post is a text/self post (post_selftext
    # holds its body, possibly empty). False: a link post (link_url/
    # media_url/thumbnail_url hold where it points).
    post_is_self: bool | None = None
    post_selftext: str | None = None
    handled: bool = False
    action_log: list[str] = field(default_factory=list)
    view_version: int = 1
    setup_id: str | None = None

    score: int | None = None
    removed_by_category: str | None = None
    advice: dict | None = None
    evidence: dict | None = None
    review_reason: str | None = None
    reopened_at: float | None = None
    # Saved, but the Discord message still shows an older version.
    undrawn: bool = False

    @property
    def held_by(self) -> str | None:
        """What is holding this for a moderator, or None if nothing is."""
        return _HELD_BY.get(self.removed_by_category or "")

    @classmethod
    def from_reported_item(
        cls, item: ReportedItem, *, setup_id: str | None = None
    ) -> "ReportViewPayload":
        return cls(
            fullname=item.fullname,
            kind=item.kind,
            subreddit=item.subreddit,
            author=item.author,
            permalink=item.permalink,
            link_url=item.link_url,
            media_url=item.media_url,
            thumbnail_url=item.thumbnail_url,
            title=item.title,
            snippet=item.snippet,
            score=item.score,
            num_reports=item.num_reports,
            created_utc=item.created_utc,
            num_comments=item.num_comments,
            locked=item.locked,
            reports_ignored=item.reports_ignored,
            removed=item.removed,
            removed_by_category=item.removed_by_category,
            approved=item.approved,
            user_reports=list(item.user_reports),
            mod_reports=list(item.mod_reports),
            setup_id=setup_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "view_version": self.view_version,
            "undrawn": self.undrawn,
            "fullname": self.fullname,
            "kind": self.kind,
            "subreddit": self.subreddit,
            "author": self.author,
            "permalink": self.permalink,
            "link_url": self.link_url,
            "media_url": self.media_url,
            "thumbnail_url": self.thumbnail_url,
            "title": self.title,
            "snippet": self.snippet,
            "num_reports": self.num_reports,
            "created_utc": self.created_utc,
            "num_comments": self.num_comments,
            "locked": self.locked,
            "reports_ignored": self.reports_ignored,
            "removed": self.removed,
            "removed_by_category": self.removed_by_category,
            "review_reason": self.review_reason,
            "score": self.score,
            "advice": self.advice,
            "evidence": self.evidence,
            "reopened_at": self.reopened_at,
            "approved": self.approved,
            "user_reports": self.user_reports,
            "mod_reports": self.mod_reports,
            "parent_author": self.parent_author,
            "parent_body": self.parent_body,
            "parent_is_nested": self.parent_is_nested,
            "post_is_self": self.post_is_self,
            "post_selftext": self.post_selftext,
            "handled": self.handled,
            "action_log": self.action_log,
            "setup_id": self.setup_id,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ReportViewPayload":
        kind = payload.get("kind")
        if kind not in {"submission", "comment"}:
            kind = "submission"
        user_reports = payload.get("user_reports")
        if not isinstance(user_reports, list):
            user_reports = []
        mod_reports = payload.get("mod_reports")
        if not isinstance(mod_reports, list):
            mod_reports = []
        action_log = payload.get("action_log")
        if not isinstance(action_log, list):
            action_log = []
        setup_id = payload.get("setup_id")
        if setup_id is not None and not isinstance(setup_id, str):
            setup_id = str(setup_id)

        link_url = payload.get("link_url")
        if not isinstance(link_url, str) or not link_url.strip():
            link_url = None
        media_url = payload.get("media_url")
        if not isinstance(media_url, str) or not media_url.strip():
            media_url = None
        thumbnail_url = payload.get("thumbnail_url")
        if not isinstance(thumbnail_url, str) or not thumbnail_url.strip():
            thumbnail_url = None
        parent_author = payload.get("parent_author")
        if not isinstance(parent_author, str) or not parent_author.strip():
            parent_author = None
        parent_body = payload.get("parent_body")
        if not isinstance(parent_body, str):
            parent_body = None
        post_is_self = payload.get("post_is_self")
        if not isinstance(post_is_self, bool):
            post_is_self = None
        post_selftext = payload.get("post_selftext")
        if not isinstance(post_selftext, str):
            post_selftext = None

        return cls(
            view_version=int(payload.get("view_version", 1)),
            undrawn=payload.get("undrawn") is True,
            fullname=str(payload.get("fullname", "")),
            kind=kind,
            subreddit=str(payload.get("subreddit", "")),
            author=str(payload.get("author", "[deleted]")),
            permalink=str(payload.get("permalink", "")),
            link_url=link_url,
            media_url=media_url,
            thumbnail_url=thumbnail_url,
            title=str(payload.get("title", "")),
            snippet=str(payload.get("snippet", "")),
            num_reports=int(payload.get("num_reports", 0)),
            created_utc=float(payload.get("created_utc", 0.0)),
            num_comments=payload.get("num_comments") if payload.get("num_comments") is not None else None,
            locked=bool(payload.get("locked", False)),
            reports_ignored=bool(payload.get("reports_ignored", False)),
            removed=bool(payload.get("removed", False)),
            removed_by_category=payload.get("removed_by_category"),
            review_reason=payload.get("review_reason"),
            score=payload.get("score"),
            advice=payload.get("advice"),
            evidence=payload.get("evidence"),
            reopened_at=payload.get("reopened_at"),
            approved=bool(payload.get("approved", False)),
            user_reports=[str(value) for value in user_reports],
            mod_reports=[str(value) for value in mod_reports],
            parent_author=parent_author,
            parent_body=parent_body,
            parent_is_nested=bool(payload.get("parent_is_nested", False)),
            post_is_self=post_is_self,
            post_selftext=post_selftext,
            handled=bool(payload.get("handled", False)),
            action_log=[str(value) for value in action_log],
            setup_id=setup_id,
        )
