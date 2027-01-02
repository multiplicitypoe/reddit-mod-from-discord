from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from reddit_mod_from_discord.models import ReportedItem


# Live rows are pruned, replaced and cleared when answered. Triggers keep a copy whichever way that happens.
ARCHIVE = """
CREATE TABLE IF NOT EXISTS card_archive (
    kind TEXT NOT NULL, key TEXT NOT NULL, archived_at INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(kind, key)
);
CREATE TRIGGER IF NOT EXISTS archive_view AFTER DELETE ON alert_views BEGIN
    INSERT OR REPLACE INTO card_archive VALUES('post', OLD.message_id, CAST(strftime('%s','now') AS INTEGER), json_object(
        'channel', OLD.channel_id, 'created', OLD.created_at, 'payload', json(OLD.payload_json)));
END;
CREATE TRIGGER IF NOT EXISTS archive_mail_answered AFTER UPDATE OF answered ON mail_cards
WHEN OLD.answered=0 AND NEW.answered=1 BEGIN
    INSERT OR REPLACE INTO card_archive VALUES('mail', OLD.setup||'/'||OLD.cid||'/'||OLD.event, CAST(strftime('%s','now') AS INTEGER), json_object(
        'card', OLD.card, 'changed', OLD.changed, 'suggestion', OLD.suggestion, 'decision', OLD.decision,
        'result', NEW.decision, 'closed', NEW.closed, 'note_kind', OLD.note_kind));
END;
CREATE TRIGGER IF NOT EXISTS archive_mail_deleted AFTER DELETE ON mail_cards WHEN OLD.answered=0 BEGIN
    INSERT OR REPLACE INTO card_archive VALUES('mail', OLD.setup||'/'||OLD.cid||'/'||OLD.event, CAST(strftime('%s','now') AS INTEGER), json_object(
        'card', OLD.card, 'changed', OLD.changed, 'suggestion', OLD.suggestion, 'decision', OLD.decision,
        'result', NULL, 'closed', OLD.closed, 'note_kind', OLD.note_kind));
END;
CREATE TRIGGER IF NOT EXISTS archive_mail_replaced BEFORE INSERT ON mail_cards BEGIN
    INSERT OR REPLACE INTO card_archive SELECT 'mail', setup||'/'||cid||'/'||event, CAST(strftime('%s','now') AS INTEGER), json_object(
        'card', card, 'changed', changed, 'suggestion', suggestion, 'decision', decision,
        'result', NULL, 'closed', closed, 'note_kind', note_kind)
    FROM mail_cards WHERE setup=NEW.setup AND cid=NEW.cid AND event<>NEW.event AND answered=0;
END;
"""


@dataclass
class ViewRecord:
    message_id: int
    channel_id: int
    guild_id: int
    payload: dict[str, Any]
    created_at: float


class _Cursor(sqlite3.Cursor):
    """Reads every row up front, so no read stays open between awaits."""

    _rows: list = []

    def execute(self, sql, params=()):
        super().execute(sql, params)
        self._rows = super().fetchall() if self.description else []
        return self

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchmany(self, size=1):
        rows, self._rows = self._rows[:size], self._rows[size:]
        return rows

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows


class _Connection(sqlite3.Connection):
    """The connection every task shares.

    Report previews write through a second connection. A write here fails as
    locked if a read is still open from before that write, and sqlite3 leaves
    the failed transaction open, so every later write fails too.
    """

    def cursor(self, factory=_Cursor):
        return super().cursor(factory)

    def execute(self, *args):
        return self._run(self.cursor().execute, *args)

    def executemany(self, *args):
        return self._run(self.cursor().executemany, *args)

    def _run(self, run, *args):
        try:
            return run(*args)
        except sqlite3.OperationalError as e:
            # A transaction that already wrote something holds the lock, so one
            # that was refused it has nothing to lose
            if self.in_transaction and "locked" in str(e):
                self.rollback()
            raise


class BotStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        try:  # written by the deploy script, so an action can be traced to the code that took it
            self.version: str | None = Path(db_path).with_name("version").read_text().strip() or None
        except OSError:
            self.version = None

    async def connect(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path, timeout=12, factory=_Connection)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute_fetchall("PRAGMA journal_mode=WAL")
        from .report_preview import SCHEMA
        await self._ensure_schema()
        await self._conn.executescript(SCHEMA)
        await self._ensure_handled_at()

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("BotStore is not connected")
        return self._conn

    async def reserve_advice(self, setup, limit=50, *, partner=None):
        """A bounded daily budget, including failed checks. No message data."""
        conn=self._require_conn()
        day=int(time.time()//86400)
        # Check and book in one statement even if two relays race for the last slot.
        # A paired inbox keeps at least a fifth of its own allowance.
        cap=2*limit-max(1,limit//5) if partner else limit
        async with conn.execute(
            """INSERT INTO advice_usage
               SELECT ?,?,1 WHERE ? > 0 AND
                   (SELECT COALESCE(SUM(calls),0) FROM advice_usage
                    WHERE day=? AND setup IN (?,?)) < ?
               ON CONFLICT(setup,day) DO UPDATE SET calls=calls+1 WHERE calls < ?""",
            (setup,day,cap,day,setup,partner,limit*2 if partner else limit,cap),
        ) as cursor:
            ok=cursor.rowcount==1
        await conn.execute("DELETE FROM advice_usage WHERE day<?",(day-30,))
        await conn.commit()
        return ok

    async def claim_notice(self, setup: str, fullname: str) -> bool:
        """One public notice per item, even across concurrent modals and restarts."""
        conn = self._require_conn()
        now = int(time.time())
        await conn.execute("DELETE FROM removal_notices WHERE sent_at <= ?", (now - 86400,))
        async with conn.execute(
            "INSERT OR IGNORE INTO removal_notices VALUES (?, ?, ?)", (setup, fullname, now)
        ) as cursor:
            claimed = cursor.rowcount == 1
        await conn.commit()
        return claimed

    async def release_notice(self, setup: str, fullname: str) -> None:
        """Undo a claim whose notice was never sent."""
        conn = self._require_conn()
        await conn.execute("DELETE FROM removal_notices WHERE setup=? AND fullname=?", (setup, fullname))
        await conn.commit()

    async def reserve_topic_scan(self, setup_id: str, window: int, now: int) -> bool:
        """Pay at most once per window. Skip a setup that already received today's alert."""
        conn=self._require_conn()
        async with conn.execute(
            """INSERT INTO feedback_scans (setup_id, slot)
               SELECT ?, ? WHERE NOT EXISTS
               (SELECT 1 FROM feedback_suggestions WHERE setup_id=? AND sent_at>?)
               ON CONFLICT(setup_id) DO UPDATE SET slot=excluded.slot
               WHERE feedback_scans.slot<excluded.slot""",
            (setup_id,window,setup_id,now-86400),
        ) as cursor:
            claimed = cursor.rowcount==1
        await conn.commit()
        return claimed

    async def claim_topic_suggestion(self, setup_id: str, now: int) -> bool:
        """One suggestion per setup per day, including across restarts."""
        conn = self._require_conn()
        async with conn.execute(
            """INSERT INTO feedback_suggestions VALUES (?, ?)
               ON CONFLICT(setup_id) DO UPDATE SET sent_at = excluded.sent_at
               WHERE feedback_suggestions.sent_at <= excluded.sent_at - 86400""",
            (setup_id, now),
        ) as cursor:
            claimed = cursor.rowcount == 1
        await conn.commit()
        return claimed

    async def _ensure_schema(self) -> None:
        conn = self._require_conn()
        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reported_items (
                setup_id TEXT NOT NULL,
                guild_id INTEGER NOT NULL,
                fullname TEXT NOT NULL,
                thing_kind TEXT NOT NULL,
                subreddit TEXT NOT NULL,
                first_reported_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                report_count INTEGER NOT NULL,
                handled INTEGER NOT NULL DEFAULT 0,
                discord_channel_id INTEGER,
                discord_message_id INTEGER,
                PRIMARY KEY (setup_id, fullname)
            );

            CREATE TABLE IF NOT EXISTS alert_views (
                message_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS modlog_entries (
                setup_id TEXT NOT NULL,
                fullname TEXT NOT NULL,
                created_utc REAL NOT NULL,
                line TEXT NOT NULL,
                PRIMARY KEY (setup_id, fullname, created_utc, line)
            );

            CREATE INDEX IF NOT EXISTS modlog_entries_lookup
            ON modlog_entries (setup_id, fullname, created_utc);

            CREATE TABLE IF NOT EXISTS advice_usage (
                setup TEXT NOT NULL, day INTEGER NOT NULL, calls INTEGER NOT NULL,
                PRIMARY KEY(setup,day)
            );
            CREATE TABLE IF NOT EXISTS mail_topics (
                setup TEXT NOT NULL, cid TEXT NOT NULL, starter INTEGER UNIQUE NOT NULL,
                panel INTEGER, tail TEXT, notice INTEGER, PRIMARY KEY(setup,cid)
            );
            CREATE TABLE IF NOT EXISTS appeal_routes (
                participant TEXT NOT NULL, cid TEXT NOT NULL, stamp TEXT NOT NULL,
                PRIMARY KEY(participant,cid)
            );
            CREATE TABLE IF NOT EXISTS note_events (
                message INTEGER PRIMARY KEY, created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, setup TEXT NOT NULL, op TEXT NOT NULL, target TEXT,
                actor TEXT NOT NULL, why TEXT NOT NULL, sent TEXT NOT NULL, outcome TEXT NOT NULL, version TEXT
            );
            CREATE INDEX IF NOT EXISTS actions_target ON actions(target);
            CREATE TABLE IF NOT EXISTS mail_action_counts (
                day TEXT NOT NULL, action TEXT NOT NULL, edit TEXT NOT NULL, duration TEXT NOT NULL,
                path TEXT NOT NULL, result TEXT NOT NULL, total INTEGER NOT NULL,
                PRIMARY KEY(day,action,edit,duration,path,result)
            );
            CREATE TABLE IF NOT EXISTS mail_cards (
                setup TEXT NOT NULL, cid TEXT NOT NULL, event TEXT NOT NULL,
                source INTEGER NOT NULL, card INTEGER NOT NULL, changed REAL NOT NULL,
                answered INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(setup, cid)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS mail_card_lookup ON mail_cards(setup, card);

            CREATE TABLE IF NOT EXISTS removal_notices (
                setup TEXT NOT NULL, fullname TEXT NOT NULL, sent_at INTEGER NOT NULL,
                PRIMARY KEY(setup, fullname)
            );

            CREATE TABLE IF NOT EXISTS feedback_scans (
                setup_id TEXT PRIMARY KEY,
                slot INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feedback_suggestions (
                setup_id TEXT PRIMARY KEY,
                sent_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS modlog_state (
                setup_id TEXT PRIMARY KEY,
                last_seen_utc REAL NOT NULL
            );
            """
        )
        await conn.commit()

        async with conn.execute("PRAGMA table_info(mail_cards)") as cur:
            columns = {row["name"] for row in await cur.fetchall()}
        for column in ("revision", "suggestion", "decision", "initial_digest", "closed", "duplicate_of", "note_kind"):
            if column not in columns:
                await conn.execute(f"ALTER TABLE mail_cards ADD COLUMN {column} TEXT")
        await conn.executescript(ARCHIVE)
        cursor = await conn.execute("PRAGMA table_info(reported_items)")
        columns = [row["name"] for row in await cursor.fetchall()]
        await cursor.close()
        if columns and "setup_id" not in columns:
            has_guild_id = "guild_id" in columns
            await conn.executescript(
                """
                CREATE TABLE reported_items_new (
                    setup_id TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    fullname TEXT NOT NULL,
                    thing_kind TEXT NOT NULL,
                    subreddit TEXT NOT NULL,
                    first_reported_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    report_count INTEGER NOT NULL,
                    handled INTEGER NOT NULL DEFAULT 0,
                    discord_channel_id INTEGER,
                    discord_message_id INTEGER,
                    PRIMARY KEY (setup_id, fullname)
                );
                """
            )
            if has_guild_id:
                await conn.execute(
                    """
                    INSERT INTO reported_items_new (
                        setup_id,
                        guild_id,
                        fullname,
                        thing_kind,
                        subreddit,
                        first_reported_at,
                        last_seen_at,
                        report_count,
                        handled,
                        discord_channel_id,
                        discord_message_id
                    )
                    SELECT
                        CAST(COALESCE(av.guild_id, ri.guild_id, 0) AS TEXT) AS setup_id,
                        COALESCE(av.guild_id, ri.guild_id, 0) AS guild_id,
                        ri.fullname,
                        ri.thing_kind,
                        ri.subreddit,
                        ri.first_reported_at,
                        ri.last_seen_at,
                        ri.report_count,
                        ri.handled,
                        ri.discord_channel_id,
                        ri.discord_message_id
                    FROM reported_items AS ri
                    LEFT JOIN alert_views AS av
                        ON av.message_id = ri.discord_message_id
                    """
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO reported_items_new (
                        setup_id,
                        guild_id,
                        fullname,
                        thing_kind,
                        subreddit,
                        first_reported_at,
                        last_seen_at,
                        report_count,
                        handled,
                        discord_channel_id,
                        discord_message_id
                    )
                    SELECT
                        CAST(COALESCE(av.guild_id, 0) AS TEXT) AS setup_id,
                        COALESCE(av.guild_id, 0) AS guild_id,
                        ri.fullname,
                        ri.thing_kind,
                        ri.subreddit,
                        ri.first_reported_at,
                        ri.last_seen_at,
                        ri.report_count,
                        ri.handled,
                        ri.discord_channel_id,
                        ri.discord_message_id
                    FROM reported_items AS ri
                    LEFT JOIN alert_views AS av
                        ON av.message_id = ri.discord_message_id
                    """
                )
            await conn.executescript(
                """
                DROP TABLE reported_items;
                ALTER TABLE reported_items_new RENAME TO reported_items;
                """
            )
            await conn.commit()

    async def _ensure_handled_at(self) -> None:
        """When a card was closed, so it can be watched for a while afterwards."""
        conn = self._require_conn()
        try:
            await conn.execute("ALTER TABLE reported_items ADD COLUMN handled_at REAL")
        except Exception:
            return  # already there, so the backfill below has already run too
        # Cards closed before this column existed get the last time they were
        # seen, which is close enough to put the recent ones back under watch.
        await conn.execute(
            "UPDATE reported_items SET handled_at = last_seen_at "
            "WHERE handled = 1 AND handled_at IS NULL"
        )
        await conn.commit()

    async def list_recently_handled_alerts(
        self, setup_id: str, since_ts: float, limit: int = 50
    ) -> list[tuple[str, int, int]]:
        """Cards closed since the given time, still worth a second look.

        A moderator removing something and putting it back a minute later is
        ordinary, and the second action lands after the card has stopped being
        refreshed, leaving it claiming the opposite of what is true.
        """
        conn = self._require_conn()
        cursor = await conn.execute(
            """
            SELECT ri.fullname, ri.discord_channel_id, ri.discord_message_id
            FROM reported_items AS ri
            INNER JOIN alert_views AS av
                ON av.message_id = ri.discord_message_id
            WHERE
                ri.setup_id = ?
                AND ri.handled = 1
                AND ri.handled_at IS NOT NULL
                AND ri.handled_at >= ?
                AND ri.discord_message_id IS NOT NULL
                AND ri.discord_channel_id IS NOT NULL
            ORDER BY ri.handled_at DESC
            LIMIT ?
            """,
            (setup_id, since_ts, limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [
            (row["fullname"], int(row["discord_channel_id"]), int(row["discord_message_id"]))
            for row in rows
        ]

    async def should_alert(self, item: ReportedItem, setup_id: str, guild_id: int) -> bool:
        conn = self._require_conn()
        now = time.time()
        cursor = await conn.execute(
            """
            SELECT discord_message_id, handled
            FROM reported_items
            WHERE setup_id = ? AND fullname = ?
            """,
            (setup_id, item.fullname),
        )
        row = await cursor.fetchone()
        await cursor.close()

        if row is None:
            await conn.execute(
                """
                INSERT INTO reported_items (
                    setup_id,
                    guild_id,
                    fullname,
                    thing_kind,
                    subreddit,
                    first_reported_at,
                    last_seen_at,
                    report_count,
                    handled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    setup_id,
                    guild_id,
                    item.fullname,
                    item.kind,
                    item.subreddit,
                    now,
                    now,
                    item.num_reports,
                ),
            )
            await conn.commit()
            return True

        await conn.execute(
            """
            UPDATE reported_items
            SET last_seen_at = ?, report_count = ?
            WHERE setup_id = ? AND fullname = ?
            """,
            (now, item.num_reports, setup_id, item.fullname),
        )
        await conn.commit()

        message_id = row["discord_message_id"]
        handled = bool(row["handled"])
        if message_id is None:
            return True
        if handled:
            return False
        return False

    async def get_view(self, message_id: int) -> ViewRecord | None:
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT message_id, channel_id, guild_id, payload_json, created_at FROM alert_views WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        return ViewRecord(
            message_id=row["message_id"],
            channel_id=row["channel_id"],
            guild_id=row["guild_id"],
            payload=json.loads(row["payload_json"]),
            created_at=row["created_at"],
        )

    async def related_holds(self, setup_id, author, created):
        """Only other open submissions from this author in the same setup."""
        async with self._require_conn().execute(
            """SELECT av.message_id, av.channel_id, av.guild_id, av.payload_json FROM reported_items ri
               JOIN alert_views av ON av.message_id=ri.discord_message_id
               WHERE ri.setup_id=? AND ri.handled=0 AND ri.fullname LIKE 't3_%'
                 AND json_extract(av.payload_json,'$.author')=? COLLATE NOCASE
                 AND abs(json_extract(av.payload_json,'$.created_utc')-?)<=3600
               ORDER BY av.message_id DESC LIMIT 6""", (setup_id,author,created)
        ) as cursor:
            return [(r["guild_id"],r["channel_id"],r["message_id"],json.loads(r["payload_json"]))
                    for r in await cursor.fetchall()]

    async def open_posts(self, setup_id, since):
        """Posts still waiting on a card, with a link to it."""
        async with self._require_conn().execute(
            """SELECT av.message_id, av.channel_id, av.guild_id, av.payload_json FROM reported_items ri
               JOIN alert_views av ON av.message_id=ri.discord_message_id
               WHERE ri.setup_id=? AND ri.handled=0 AND ri.fullname LIKE 't3_%'
                 AND json_extract(av.payload_json,'$.created_utc')>=?""", (setup_id, since),
        ) as cursor:
            return [(f"https://discord.com/channels/{r['guild_id']}/{r['channel_id']}/{r['message_id']}",
                     json.loads(r["payload_json"])) for r in await cursor.fetchall()]

    async def removed_post(self, setup_id, author, before, days=3):
        """The latest post by this member that a moderator removed shortly before they wrote."""
        async with self._require_conn().execute(
            """SELECT payload_json FROM alert_views WHERE json_extract(payload_json,'$.setup_id')=?
               AND json_extract(payload_json,'$.author')=? COLLATE NOCASE AND json_extract(payload_json,'$.kind')='submission'
               AND json_extract(payload_json,'$.handled')=1 AND json_extract(payload_json,'$.removed')=1
               AND created_at BETWEEN ? AND ? ORDER BY json_extract(payload_json,'$.created_utc') DESC LIMIT 1""",
            (setup_id, author, before - days * 86400, before),
        ) as cursor:
            row = await cursor.fetchone()
            return json.loads(row["payload_json"]) if row else None

    async def note_post_action(self, setup_id, fullname, person, action):
        """Credit a moderator on the post's card for something done elsewhere in Discord."""
        _, message_id, _ = await self.get_alert_message(fullname, setup_id)
        record = await self.get_view(message_id) if message_id else None
        if record:
            stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
            record.payload.setdefault("action_log", []).append(f"{stamp} - {person}: {action}")
            await self.save_view(record)

    async def list_unhandled_alerts(
        self, setup_id: str
    ) -> list[tuple[str, int, int]]:
        conn = self._require_conn()
        cursor = await conn.execute(
            """
            SELECT ri.fullname, ri.discord_channel_id, ri.discord_message_id
            FROM reported_items AS ri
            INNER JOIN alert_views AS av
                ON av.message_id = ri.discord_message_id
            WHERE
                ri.setup_id = ?
                AND ri.handled = 0
                AND ri.discord_message_id IS NOT NULL
                AND ri.discord_channel_id IS NOT NULL
            ORDER BY ri.last_seen_at DESC, ri.discord_message_id DESC
            """,
            (setup_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        out: list[tuple[str, int, int]] = []
        for row in rows:
            out.append((row["fullname"], int(row["discord_channel_id"]), int(row["discord_message_id"])))
        return out

    async def set_discord_message(
        self, fullname: str, setup_id: str, channel_id: int, message_id: int
    ) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            UPDATE reported_items
            SET discord_channel_id = ?, discord_message_id = ?, handled = 0
            WHERE setup_id = ? AND fullname = ?
            """,
            (channel_id, message_id, setup_id, fullname),
        )
        await conn.commit()

    async def clear_discord_message(self, fullname: str, setup_id: str) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            UPDATE reported_items
            SET discord_channel_id = NULL, discord_message_id = NULL
            WHERE setup_id = ? AND fullname = ?
            """,
            (setup_id, fullname),
        )
        await conn.commit()

    async def get_alert_message(
        self, fullname: str, setup_id: str
    ) -> tuple[int | None, int | None, bool]:
        conn = self._require_conn()
        cursor = await conn.execute(
            """
            SELECT discord_channel_id, discord_message_id, handled
            FROM reported_items
            WHERE setup_id = ? AND fullname = ?
            """,
            (setup_id, fullname),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None, None, False
        channel_id = row["discord_channel_id"]
        message_id = row["discord_message_id"]
        handled = bool(row["handled"])
        return (
            int(channel_id) if channel_id is not None else None,
            int(message_id) if message_id is not None else None,
            handled,
        )

    async def log_action(self, *, setup: str, op: str, target: str | None, moderator: str | None,
                         why: dict[str, Any], sent: dict[str, Any]) -> int:
        """Every change made on Reddit: who or what set it off, and why. `actor` is 'bot' unless a moderator pressed something."""
        conn = self._require_conn()
        person = why.get("by") == "moderator"
        async with conn.execute(
            "INSERT INTO actions(at, setup, op, target, actor, why, sent, outcome, version) VALUES (?, ?, ?, ?, ?, ?, ?, 'started', ?)",
            (time.time(), setup, op, target, "u/" + moderator if person and moderator else "moderator" if person else "bot",
             json.dumps(why, default=str), json.dumps(sent, default=str), self.version)) as cursor:
            entry = cursor.lastrowid
        await conn.commit()
        return entry

    async def finish_action(self, entry: int, outcome: str) -> None:
        conn = self._require_conn()
        await conn.execute("UPDATE actions SET outcome = ? WHERE id = ?", (outcome, entry))
        await conn.commit()

    async def explained_removals(self, setup: str, since: float) -> list[tuple[str, str | None, float, str]]:
        """Posts removed under Rule 11 or 14 through this app, with the comment that told the author what to add."""
        cursor = await self._require_conn().execute("""
            SELECT target, (SELECT json_extract(r.outcome, '$.permalink') FROM actions r WHERE r.op = 'reply' AND r.target = a.target
                            AND r.setup = a.setup AND r.at >= a.at AND json_valid(r.outcome) ORDER BY r.at LIMIT 1) link, max(at) removed,
                CASE json_extract(why, '$.rule') WHEN '14' THEN '14' ELSE '11' END rule
            FROM actions a WHERE op = 'remove' AND outcome = 'ok' AND setup = ? AND at > ? AND target LIKE 't3_%'
              AND (json_extract(why, '$.rule') IN ('11', '14') OR json_extract(why, '$.button') LIKE '%notice-11') GROUP BY target""", (setup, since))
        found = []
        for target, link, removed, rule in await cursor.fetchall():
            comment = re.search(r"/comments/\w+/[^/]*/(\w+)", link or "")
            found.append((target, "t1_" + comment[1] if comment else None, removed, rule))
        return found

    async def archived(self, kind: str, key: str) -> dict[str, Any] | None:
        cursor = await self._require_conn().execute("SELECT data FROM card_archive WHERE kind = ? AND key = ?", (kind, key))
        row = await cursor.fetchone()
        return json.loads(row["data"]) if row else None

    async def archive(self, kind: str, key: str, data: dict[str, Any]) -> None:
        conn = self._require_conn()
        await conn.execute("INSERT OR REPLACE INTO card_archive VALUES (?, ?, ?, ?)", (kind, key, int(time.time()), json.dumps(data)))
        await conn.commit()

    async def mark_handled(self, fullname: str, setup_id: str) -> None:
        conn = self._require_conn()
        await conn.execute(
            "UPDATE reported_items SET handled = 1, handled_at = ? "
            "WHERE setup_id = ? AND fullname = ?",
            (time.time(), setup_id, fullname),
        )
        await conn.commit()

    async def mark_unhandled(self, fullname: str, setup_id: str) -> None:
        """Put an item back in the queue, so it is refreshed and chased again."""
        conn = self._require_conn()
        await conn.execute(
            "UPDATE reported_items SET handled = 0, handled_at = NULL "
            "WHERE setup_id = ? AND fullname = ?",
            (setup_id, fullname),
        )
        await conn.commit()

    async def save_view(self, record: ViewRecord) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO alert_views (message_id, channel_id, guild_id, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                created_at = excluded.created_at
            """,
            (
                record.message_id,
                record.channel_id,
                record.guild_id,
                json.dumps(record.payload, ensure_ascii=True),
                record.created_at,
            ),
        )
        await conn.commit()

    async def load_views(self) -> list[ViewRecord]:
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT message_id, channel_id, guild_id, payload_json, created_at FROM alert_views"
        )
        rows = await cursor.fetchall()
        await cursor.close()
        records: list[ViewRecord] = []
        for row in rows:
            records.append(
                ViewRecord(
                    message_id=row["message_id"],
                    channel_id=row["channel_id"],
                    guild_id=row["guild_id"],
                    payload=json.loads(row["payload_json"]),
                    created_at=row["created_at"],
                )
            )
        return records

    async def delete_view(self, message_id: int) -> None:
        conn = self._require_conn()
        await conn.execute("DELETE FROM alert_views WHERE message_id = ?", (message_id,))
        await conn.commit()

    async def prune_views(self, ttl_s: float) -> None:
        if ttl_s <= 0:
            return
        cutoff = time.time() - ttl_s
        conn = self._require_conn()
        await conn.execute("DELETE FROM alert_views WHERE created_at < ?", (cutoff,))
        await conn.commit()

    async def get_modlog_state(self, setup_id: str) -> float | None:
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT last_seen_utc FROM modlog_state WHERE setup_id = ?",
            (setup_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        return float(row["last_seen_utc"])

    async def update_modlog_state(self, setup_id: str, last_seen_utc: float) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO modlog_state (setup_id, last_seen_utc)
            VALUES (?, ?)
            ON CONFLICT(setup_id) DO UPDATE SET last_seen_utc = excluded.last_seen_utc
            """,
            (setup_id, float(last_seen_utc)),
        )
        await conn.commit()

    async def save_modlog_entries(
        self, setup_id: str, entries: list[tuple[str, float, str]]
    ) -> None:
        if not entries:
            return
        conn = self._require_conn()
        await conn.executemany(
            """
            INSERT OR IGNORE INTO modlog_entries (setup_id, fullname, created_utc, line)
            VALUES (?, ?, ?, ?)
            """,
            [(setup_id, fullname, created_utc, line) for fullname, created_utc, line in entries],
        )
        await conn.commit()

    async def mail_topic(self,setup,cid):
        async with self._require_conn().execute(
                "SELECT * FROM mail_topics WHERE setup=? AND cid=?",(setup,cid)) as cursor:
            return await cursor.fetchone()

    async def set_topic(self,setup,cid,starter,panel=None,tail=None):
        conn=self._require_conn()
        await conn.execute("INSERT INTO mail_topics(setup,cid,starter,panel,tail) VALUES(?,?,?,?,?) "
                           "ON CONFLICT(setup,cid) DO UPDATE SET starter=excluded.starter,panel=excluded.panel,tail=excluded.tail",
                           (setup,cid,starter,panel,tail))
        await conn.commit()

    async def topic_notice(self,setup,cid,mid):
        conn=self._require_conn()
        await conn.execute("UPDATE mail_topics SET notice=? WHERE setup=? AND cid=?",(mid,setup,cid))
        await conn.commit()

    async def claim_note(self,mid):
        conn=self._require_conn()
        await conn.execute("DELETE FROM note_events WHERE created<?",(time.time()-30*86400,))
        async with conn.execute("INSERT OR IGNORE INTO note_events VALUES(?,?)",(mid,time.time())) as cur:
            claimed=cur.rowcount==1
        await conn.commit()
        return claimed

    async def notice_ids(self,key):
        async with self._require_conn().execute(
                "SELECT cid FROM appeal_routes WHERE participant=? ORDER BY stamp DESC LIMIT 8",(key,)) as cur:
            return [row["cid"] for row in await cur.fetchall()]

    async def remember_notice(self,key,cid,date):
        conn=self._require_conn()
        await conn.execute("INSERT OR IGNORE INTO appeal_routes VALUES(?,?,?)",(key,cid,date))
        await conn.commit()

    async def mail_card(self, setup, cid):
        async with self._require_conn().execute("SELECT * FROM mail_cards WHERE setup=? AND cid=?",
                                               (setup, cid)) as cursor:
            return await cursor.fetchone()

    async def mail_for_card(self, setup, card):
        async with self._require_conn().execute("SELECT cid FROM mail_cards WHERE setup=? AND card=?",
                                               (setup, card)) as cursor:
            row = await cursor.fetchone()
            return row["cid"] if row else None

    async def save_mail_card(self, setup, cid, event, source, card, *, revision=None, suggestion=None, decision=None, duplicate_of=None, note_kind=None):
        conn = self._require_conn()
        now = time.time()
        await conn.execute("DELETE FROM mail_cards WHERE changed < ?", (now - 30*86400,))
        await conn.execute("INSERT OR REPLACE INTO mail_cards(setup,cid,event,source,card,changed,revision,suggestion,decision,duplicate_of,note_kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (setup, cid, event, source, card, now, revision, suggestion, decision, duplicate_of,note_kind))
        await conn.commit()

    async def find_repeat(self,setup,cid,digest,source):
        async with self._require_conn().execute(
            "SELECT cid, card FROM mail_cards WHERE setup=? AND cid<>? AND initial_digest=? "
            "AND abs(source-?)<=? ORDER BY source LIMIT 1",
            (setup,cid,digest,source,120000<<22)) as cursor:
            row=await cursor.fetchone()
            return (row["cid"],row["card"]) if row else None

    async def remember_digest(self,setup,cid,event,digest):
        conn=self._require_conn()
        await conn.execute("UPDATE mail_cards SET initial_digest=? WHERE setup=? AND cid=? AND event=?",
                           (digest,setup,cid,event))
        await conn.commit()

    async def count_mail_action(self,action,edit,duration,path,result):
        conn=self._require_conn()
        await conn.execute("DELETE FROM mail_action_counts WHERE day<date('now','-29 days')")
        await conn.execute("""INSERT INTO mail_action_counts VALUES(date('now'),?,?,?,?,?,1)
                            ON CONFLICT DO UPDATE SET total=total+1""",(action,edit,duration,path,result))
        await conn.commit()

    async def recently_closed_mail(self,setup):
        async with self._require_conn().execute(
            "SELECT * FROM mail_cards WHERE setup=? AND closed IS NOT NULL AND changed>? ORDER BY card DESC",
            (setup,time.time()-14*86400)) as cursor:
            return await cursor.fetchall()

    async def tracked_mail(self,setup):
        async with self._require_conn().execute(
            "SELECT * FROM mail_cards WHERE setup=? AND closed IS NULL AND changed>? ORDER BY answered ASC,card DESC",
            (setup,time.time()-14*86400)) as cursor:
            return await cursor.fetchall()

    async def update_mail_plan(self,setup,cid,event,revision,draft,decision,note_kind=None):
        conn=self._require_conn()
        await conn.execute("UPDATE mail_cards SET revision=?,suggestion=?,decision=?,note_kind=? WHERE setup=? AND cid=? AND event=? AND answered=0",
                           (revision,draft,decision,note_kind,setup,cid,event))
        await conn.commit()

    async def mark_mail_answered(self, setup, cid, event, *, closed=False, revision=None):
        conn = self._require_conn()
        await conn.execute("UPDATE mail_cards SET answered=1, closed=?, revision=?, suggestion=NULL, decision=? WHERE setup=? AND cid=? AND event=?",
                           ("yes" if closed else None,revision,"after" if revision else None,setup,cid,event))
        await conn.commit()

    async def recent_post_actions(self, setup_id: str, since: float) -> list[tuple[str, float, str]]:
        async with self._require_conn().execute(
            """SELECT fullname, created_utc, line FROM modlog_entries
               WHERE setup_id = ? AND created_utc >= ? AND fullname GLOB 't3_*'
               ORDER BY created_utc, rowid""", (setup_id, since),
        ) as cursor:
            return [(row["fullname"], row["created_utc"], row["line"]) for row in await cursor.fetchall()]

    async def actions_since(self, setup_id: str, kind: str, since: float) -> list[tuple[str, float, str]]:
        async with self._require_conn().execute(
            "SELECT fullname, created_utc, line FROM modlog_entries WHERE setup_id = ? AND created_utc >= ? AND substr(fullname, 1, 3) = ?",
            (setup_id, since, kind),
        ) as cursor:
            return [tuple(row) for row in await cursor.fetchall()]

    async def list_modlog_entries(
        self,
        setup_id: str,
        fullname: str,
        *,
        max_age_s: float | None = None,
        limit: int = 50,
        after: float | None = None,
        since_report: bool = False,
    ) -> list[str]:
        conn = self._require_conn()
        params: list[object] = [setup_id, fullname]
        where = "setup_id = ? AND fullname = ?"
        if max_age_s is not None:
            cutoff = time.time() - max_age_s
            where += " AND created_utc >= ?"
            params.append(cutoff)
        if since_report:
            # Keep earlier decisions in the audit trail, but never let one
            # close a new report. A missing report is also inconclusive.
            where += (
                " AND created_utc > (SELECT first_reported_at FROM reported_items"
                " WHERE setup_id = ? AND fullname = ?)"
            )
            params.extend([setup_id, fullname])
        if after is not None:
            where += " AND created_utc > ?"
            params.append(after)
        params.append(limit)
        cursor = await conn.execute(
            f"""
            SELECT line
            FROM modlog_entries
            WHERE {where}
            ORDER BY created_utc DESC
            LIMIT ?
            """,
            tuple(params),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        lines = [str(row["line"]) for row in rows]
        lines.reverse()
        return lines

    async def prune_modlog_entries(self, setup_id: str, max_age_s: float) -> None:
        if max_age_s <= 0:
            return
        cutoff = time.time() - max_age_s
        conn = self._require_conn()
        await conn.execute(
            "DELETE FROM modlog_entries WHERE setup_id = ? AND created_utc < ?",
            (setup_id, cutoff),
        )
        await conn.commit()

    async def clear_setup_history(self, setup_id: str) -> None:
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT DISTINCT discord_message_id FROM reported_items WHERE setup_id = ?",
            (setup_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        message_ids = [row["discord_message_id"] for row in rows if row["discord_message_id"]]
        if message_ids:
            placeholders = ",".join("?" for _ in message_ids)
            await conn.execute(
                f"DELETE FROM alert_views WHERE message_id IN ({placeholders})",
                tuple(message_ids),
            )
        await conn.execute("DELETE FROM reported_items WHERE setup_id = ?", (setup_id,))
        await conn.execute("DELETE FROM modlog_entries WHERE setup_id = ?", (setup_id,))
        await conn.execute("DELETE FROM modlog_state WHERE setup_id = ?", (setup_id,))
        await conn.commit()
