"""All SQL lives here.

Uses the standard library's synchronous sqlite3 on purpose: queries take well under a
millisecond at team scale, and because no method awaits, each check-then-write runs without
another handler interleaving. Run only one bot process per database.
"""

import logging
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any, Literal

from . import audit, leaderboard, tacotime
from .config import DAILY_TACOS, ROLLOVER_HOUR

log = logging.getLogger(__name__)
BUSY_TIMEOUT_MS = 5000


class RedemptionError(Exception):
    """A redemption was refused; the message is safe to show the user."""


class DuplicateRewardName(Exception):
    pass


def _name_key(name: str) -> str:
    """Names differing only in case or spacing count as the same."""
    return " ".join(name.split()).casefold()


@dataclass(frozen=True)
class Variant:
    id: int
    name: str
    cost: int


@dataclass(frozen=True)
class Reward:
    id: int
    name: str
    description: str
    is_hidden: bool
    variants: list[Variant] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    # A note shown beside a location tag, by location name. Not used for filtering.
    location_notes: dict[str, str] = field(default_factory=dict)
    # Free text shown when the reward has no location tags, e.g. "All Amigos sites".
    location_details: str = ""

    @property
    def location_labels(self) -> list[str]:
        """e.g. ["Dunedin (Main branch)", "Wanaka"]"""
        return [
            f"{n} ({self.location_notes[n]})" if self.location_notes.get(n) else n
            for n in self.locations
        ]


@dataclass(frozen=True)
class Redemption:
    id: int
    user_id: str
    reward_name: str
    variant_name: str
    cost: int
    note: str
    status: str
    completed_by: str | None
    completed_at: str | None
    refunded_by: str | None
    refunded_at: str | None
    refund_reason: str
    created_at: str
    user_active: bool


@dataclass(frozen=True)
class AuditEntry:
    actor_id: str
    action: str
    target_user_id: str | None
    details: str
    created_at: str


# Recreates what we can of the history from before the audit log existed.
_BACKFILL = (
    """INSERT INTO audit_log (actor_id, action, details, created_at)
       SELECT created_by, 'reward_created', name, created_at FROM rewards""",
    """INSERT INTO audit_log (actor_id, action, target_user_id, details, created_at)
       SELECT admin_id, 'bonus', recipient_id,
              quantity || ' 🌮' || CASE WHEN reason <> '' THEN char(10) || reason ELSE '' END,
              created_at
       FROM bonus_tacos""",
    """INSERT INTO audit_log (actor_id, action, target_user_id, details, created_at)
       SELECT h.changed_by,
              CASE
                  WHEN h.status = 'complete' THEN 'redemption_completed'
                  WHEN h.id = (SELECT MIN(id) FROM redemption_status_history
                               WHERE redemption_id = h.redemption_id)
                      THEN 'redemption_requested'
                  ELSE 'redemption_reopened'
              END,
              r.user_id,
              '#' || r.id || ' ' || r.reward_name || ' (' || r.variant_name || '), '
                  || r.cost || ' 🌮',
              h.changed_at
       FROM redemption_status_history h JOIN redemptions r ON r.id = h.redemption_id""",
)


@dataclass(frozen=True)
class GiveResult:
    status: str  # "ok" | "over_limit" | "duplicate"
    remaining: int
    first_timers: list[str] = field(default_factory=list)


_REDEMPTION_SELECT = """
    SELECT r.id, r.user_id, r.reward_name, r.variant_name, r.cost, r.note, r.status,
           r.completed_by, r.completed_at, r.refunded_by, r.refunded_at, r.refund_reason,
           r.created_at,
           u.is_active AS user_active
    FROM redemptions r JOIN users u ON u.slack_id = r.user_id
"""


class Database:
    def __init__(self, path: str) -> None:
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        # Wait (up to 5 s) for another connection's lock, e.g. a manual `sqlite3` backup running
        # beside the service, instead of failing straight away with "database is locked".
        self.conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        schema = files("hitaco").joinpath("schema.sql").read_text()
        self._add_refunds(schema)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(schema)
        self._migrate()
        log.info("Opened database %s", path)

    def _add_refunds(self, schema: str) -> None:
        """SQLite can't alter a CHECK constraint, so older redemption tables are rebuilt."""
        columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(redemptions)")]
        if not columns or "refund_reason" in columns:
            return
        log.info("Migrating: rebuilding redemption tables to add refunds")
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self._transaction() as conn:
            conn.execute("DROP VIEW IF EXISTS user_balances")  # recreated by the schema
            for table in ("redemptions", "redemption_status_history"):
                found = re.search(
                    rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", schema, re.DOTALL
                )
                if found is None:
                    raise RuntimeError(f"schema.sql has no definition of {table}")
                create = found.group()
                old = ", ".join(r["name"] for r in conn.execute(f"PRAGMA table_info({table})"))
                conn.execute(create.replace(f"EXISTS {table} (", f"EXISTS {table}_new (", 1))
                conn.execute(f"INSERT INTO {table}_new ({old}) SELECT {old} FROM {table}")
                conn.execute(f"DROP TABLE {table}")
                conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Database upgrade failed a foreign key check")

    def _migrate(self) -> None:
        columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(reward_locations)")]
        user_columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(users)")]
        if "daily_limit" not in user_columns:
            log.info("Migrating: adding users.daily_limit")
            self.conn.execute("ALTER TABLE users ADD COLUMN daily_limit INTEGER")
        reward_columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(rewards)")]
        if "location_details" not in reward_columns:
            log.info("Migrating: adding rewards.location_details")
            self.conn.execute(
                "ALTER TABLE rewards ADD COLUMN location_details TEXT NOT NULL DEFAULT ''"
            )
        redemption_columns = [
            r["name"] for r in self.conn.execute("PRAGMA table_info(redemptions)")
        ]
        if "reminded_at" not in redemption_columns:
            log.info("Migrating: adding redemptions.reminded_at")
            self.conn.execute("ALTER TABLE redemptions ADD COLUMN reminded_at TEXT")
        if "note" not in columns:
            self.conn.execute(
                "ALTER TABLE reward_locations ADD COLUMN note TEXT NOT NULL DEFAULT ''"
            )
        with self._transaction() as conn:
            if self._int("PRAGMA user_version") < 1:
                for statement in _BACKFILL:
                    conn.execute(statement)
                conn.execute("PRAGMA user_version = 1")
            if self._int("PRAGMA user_version") < 2:
                # Admins used to be the members of #hitaco-admin. Those recorded keep their
                # role and keep getting redemption messages; the old entries keep their meaning.
                conn.execute(
                    "INSERT OR IGNORE INTO handlers SELECT user_id FROM admins "
                    "WHERE removed_at IS NULL"
                )
                conn.execute(
                    "UPDATE audit_log SET action = 'admin_joined' WHERE action = 'admin_added'"
                )
                conn.execute(
                    "UPDATE audit_log SET action = 'admin_left' WHERE action = 'admin_removed'"
                )
                conn.execute("PRAGMA user_version = 2")
            # Each gift's taco day is stored; if the rollover hour changed, work them out again
            # from the message times so allowances and leaderboards use the new boundary.
            key = "rollover_hour"
            row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
            if row is None or row[0] != str(ROLLOVER_HOUR):
                gifts = conn.execute("SELECT id, message_ts FROM gifts").fetchall()
                conn.executemany(
                    "UPDATE gifts SET taco_day = ? WHERE id = ?",
                    [(tacotime.taco_day(float(g[1])).isoformat(), g[0]) for g in gifts],
                )
                conn.execute(
                    "INSERT OR REPLACE INTO sync_state (key, value) VALUES (?, ?)",
                    (key, str(ROLLOVER_HOUR)),
                )

    def integrity_problems(self) -> list[str]:
        """What SQLite's own `integrity_check` found wrong (empty if the file is healthy)."""
        rows = [str(r[0]) for r in self.conn.execute("PRAGMA integrity_check")]
        return [] if rows == ["ok"] else rows

    def foreign_key_problems(self) -> list[str]:
        """Rows that point at something that no longer exists, as "table row -> parent"."""
        return [
            f"{r['table']} row {r['rowid']} -> {r['parent']}"
            for r in self.conn.execute("PRAGMA foreign_key_check")
        ]

    def check_writable(self) -> None:
        """Take and release the write lock; raises sqlite3.Error if the database is read-only,
        full or locked by something else."""
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("ROLLBACK")

    def close(self) -> None:
        log.info("Closing database")
        self.conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def _scalar(self, sql: str, *args: object) -> Any:
        """The first column of the first row, or None if there are no rows."""
        row = self.conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def _int(self, sql: str, *args: object) -> int:
        """Like `_scalar` for a COUNT, SUM or PRAGMA, where no row or NULL means 0."""
        return int(self._scalar(sql, *args) or 0)

    def _redemption(self, redemption_id: int) -> Redemption:
        """Like `get_redemption` for a redemption that must exist."""
        redemption = self.get_redemption(redemption_id)
        if redemption is None:
            raise LookupError(f"redemption #{redemption_id} not found")
        return redemption

    # ---- audit log -----------------------------------------------------

    def _audit(
        self, actor_id: str, action: str, details: str, target_user_id: str | None = None
    ) -> None:
        """Call inside the same transaction as the change being recorded."""
        if action not in audit.ACTIONS:
            raise ValueError(f"unknown audit action: {action}")
        self.conn.execute(
            "INSERT INTO audit_log (actor_id, action, target_user_id, details) VALUES (?, ?, ?, ?)",
            (actor_id, action, target_user_id, details),
        )
        log.info("Audit: %s by %s on %s", action, actor_id, target_user_id or "-")

    @staticmethod
    def _audit_where(
        action: str | None, actor: str | None, exclude: tuple[str, ...]
    ) -> tuple[str, tuple]:
        clauses = ["(? IS NULL OR action = ?)", "(? IS NULL OR actor_id = ?)"]
        if exclude:
            clauses.append(f"action NOT IN ({', '.join('?' * len(exclude))})")
        return "WHERE " + " AND ".join(clauses), (action, action, actor, actor, *exclude)

    def count_audit(
        self, action: str | None = None, actor: str | None = None, exclude: tuple[str, ...] = ()
    ) -> int:
        where, args = self._audit_where(action, actor, exclude)
        return self._int(f"SELECT COUNT(*) FROM audit_log {where}", *args)

    def list_audit(
        self,
        action: str | None = None,
        limit: int = 20,
        offset: int = 0,
        actor: str | None = None,
        exclude: tuple[str, ...] = (),
    ) -> list[AuditEntry]:
        """Newest first."""
        where, args = self._audit_where(action, actor, exclude)
        rows = self.conn.execute(
            f"""SELECT actor_id, action, target_user_id, details, created_at FROM audit_log
                {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""",
            (*args, limit, offset),
        )
        return [AuditEntry(**dict(r)) for r in rows]

    def audit_people(self, exclude: tuple[str, ...] = ()) -> set[str]:
        """Everyone who has at least one entry the admin filter could find."""
        where, args = self._audit_where(None, None, exclude)
        return {r[0] for r in self.conn.execute(f"SELECT actor_id FROM audit_log {where}", args)}

    # ---- admins and handlers -------------------------------------------

    def admin_roster(self) -> dict[str, bool]:
        """{user_id: is currently an admin} for everyone added in the app, past and present."""
        rows = self.conn.execute("SELECT user_id, removed_at FROM admins")
        return {r["user_id"]: r["removed_at"] is None for r in rows}

    def add_admin(self, user_id: str, added_by: str) -> bool:
        """False if they already were one."""
        with self._transaction() as conn:
            if self.admin_roster().get(user_id):
                return False
            conn.execute(
                "INSERT OR REPLACE INTO admins (user_id, removed_at) VALUES (?, NULL)", (user_id,)
            )
            self._audit(added_by, "admin_added", "", user_id)
        return True

    def remove_admin(self, user_id: str, removed_by: str) -> bool:
        """False unless they were an admin added in the app."""
        with self._transaction() as conn:
            changed = conn.execute(
                """UPDATE admins SET removed_at = datetime('now')
                   WHERE user_id = ? AND removed_at IS NULL""",
                (user_id,),
            ).rowcount
            if changed:
                self._audit(removed_by, "admin_removed", "", user_id)
        return bool(changed)

    def handler_ids(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT user_id FROM handlers ORDER BY user_id")]

    def handlers(self) -> dict[str, list[str]]:
        """{user_id: location names}. An empty list is a global handler."""
        result: dict[str, list[str]] = {u: [] for u in self.handler_ids()}
        rows = self.conn.execute(
            """SELECT hl.user_id, l.name FROM handler_locations hl
               JOIN locations l ON l.id = hl.location_id ORDER BY l.name"""
        )
        for row in rows:
            result.setdefault(row[0], []).append(row[1])
        return result

    def set_handler(
        self, user_id: str, locations: list[str], added_by: str
    ) -> Literal["added", "updated"] | None:
        """Make someone a handler for these locations (none = global), or change theirs.
        None if nothing changed."""
        wanted = sorted({loc.strip() for loc in locations if loc.strip()}, key=str.casefold)
        with self._transaction() as conn:
            existing = self.handlers().get(user_id)
            if existing is not None and {x.casefold() for x in existing} == {
                x.casefold() for x in wanted
            }:
                return None
            conn.execute("INSERT OR IGNORE INTO handlers VALUES (?)", (user_id,))
            conn.execute("DELETE FROM handler_locations WHERE user_id = ?", (user_id,))
            for name in wanted:
                found = conn.execute(
                    "SELECT id FROM locations WHERE name = ? COLLATE NOCASE", (name,)
                ).fetchone()
                if found:
                    location_id = found[0]
                else:
                    location_id = conn.execute(
                        "INSERT INTO locations (name) VALUES (?)", (name,)
                    ).lastrowid
                conn.execute(
                    "INSERT OR IGNORE INTO handler_locations VALUES (?, ?)", (user_id, location_id)
                )
            action = "handler_added" if existing is None else "handler_updated"
            self._audit(added_by, action, "Locations: " + (", ".join(wanted) or "all"), user_id)
        return "added" if existing is None else "updated"

    def add_handler(self, user_id: str, added_by: str) -> bool:
        """Add a global handler."""
        return self.set_handler(user_id, [], added_by) == "added"

    def remove_handler(self, user_id: str, removed_by: str) -> bool:
        with self._transaction() as conn:
            conn.execute("DELETE FROM handler_locations WHERE user_id = ?", (user_id,))
            removed = conn.execute("DELETE FROM handlers WHERE user_id = ?", (user_id,)).rowcount
            if removed:
                self._audit(removed_by, "handler_removed", "", user_id)
        return bool(removed)

    def redemption_locations(self, redemption_id: int) -> list[str]:
        """Location tags of the reward that was redeemed (none = available everywhere)."""
        rows = self.conn.execute(
            """SELECT l.name FROM redemptions r
               JOIN reward_variants v ON v.id = r.variant_id
               JOIN reward_locations rl ON rl.reward_id = v.reward_id
               JOIN locations l ON l.id = rl.location_id
               WHERE r.id = ? ORDER BY l.name""",
            (redemption_id,),
        )
        return [r[0] for r in rows]

    def handlers_for(self, locations: list[str]) -> list[str]:
        """Global handlers, plus handlers dedicated to any of these locations."""
        tags = {loc.casefold() for loc in locations}
        return [
            user
            for user, mine in sorted(self.handlers().items())
            if not mine or tags & {loc.casefold() for loc in mine}
        ]

    def user_totals(self) -> dict[str, dict[str, int]]:
        """{user_id: balance, received, given} for everyone with any activity."""
        rows = self.conn.execute(
            """SELECT b.slack_id, b.balance,
                      (SELECT COALESCE(SUM(quantity), 0) FROM gifts
                       WHERE recipient_id = b.slack_id) AS received,
                      (SELECT COALESCE(SUM(quantity), 0) FROM gifts
                       WHERE giver_id = b.slack_id) AS given
               FROM user_balances b"""
        )
        return {r["slack_id"]: {k: r[k] for k in ("balance", "received", "given")} for r in rows}

    # ---- users ---------------------------------------------------------

    def _ensure_user(self, user_id: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO users (slack_id) VALUES (?)", (user_id,))

    def set_user_active(self, user_id: str, active: bool) -> None:
        """No-op for users we've never seen."""
        if self._scalar("SELECT 1 FROM users WHERE slack_id = ?", user_id) and (
            self.is_active(user_id) != active
        ):
            log.info("User %s %s", user_id, "reactivated" if active else "deactivated")
        self.conn.execute(
            """UPDATE users SET is_active = ?,
                   deactivated_at = CASE WHEN ? THEN NULL
                                         ELSE COALESCE(deactivated_at, datetime('now')) END
               WHERE slack_id = ?""",
            (active, active, user_id),
        )

    def is_active(self, user_id: str) -> bool:
        """Unknown users count as active."""
        return self._scalar("SELECT is_active FROM users WHERE slack_id = ?", user_id) != 0

    def balance(self, user_id: str) -> int:
        return self._scalar("SELECT balance FROM user_balances WHERE slack_id = ?", user_id) or 0

    def location_preference(self, user_id: str) -> str | None:
        return self._scalar("SELECT location FROM user_preferences WHERE user_id = ?", user_id)

    def set_location_preference(self, user_id: str, location: str | None) -> None:
        log.debug("Location preference for %s: %s", user_id, location or "all")
        if location is None:
            self.conn.execute("DELETE FROM user_preferences WHERE user_id = ?", (user_id,))
        else:
            self.conn.execute(
                "INSERT OR REPLACE INTO user_preferences (user_id, location) VALUES (?, ?)",
                (user_id, location),
            )

    def _claim_welcome(self, user_id: str) -> bool:
        """True exactly once per user: when their first-taco message is due."""
        claimed = self.conn.execute(
            """UPDATE users SET welcomed_at = datetime('now')
               WHERE slack_id = ? AND welcomed_at IS NULL""",
            (user_id,),
        )
        return bool(claimed.rowcount)

    def release_welcome(self, user_id: str) -> None:
        """The welcome DM failed; try again on their next taco."""
        self.conn.execute("UPDATE users SET welcomed_at = NULL WHERE slack_id = ?", (user_id,))

    # ---- giving --------------------------------------------------------

    def custom_limit(self, user_id: str) -> int | None:
        """The limit an admin set for this person, or None for the default."""
        return self._scalar("SELECT daily_limit FROM users WHERE slack_id = ?", user_id)

    def custom_limits(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT slack_id, daily_limit FROM users WHERE daily_limit IS NOT NULL"
        )
        return {r[0]: r[1] for r in rows}

    def update_user(
        self, admin_id: str, user_id: str, *, daily_limit: int | None, balance: int, reason: str
    ) -> dict[str, tuple]:
        """Set someone's custom daily limit (None = default) and tacos to spend.
        Returns {"limit": (old, new), "balance": (old, new)} for whatever changed."""
        note = f"\nReason: {reason}" if reason else ""
        changed: dict[str, tuple] = {}
        with self._transaction() as conn:
            self._ensure_user(user_id)
            old_limit = self.custom_limit(user_id)
            if old_limit != daily_limit:
                conn.execute(
                    "UPDATE users SET daily_limit = ? WHERE slack_id = ?", (daily_limit, user_id)
                )
                before = "default" if old_limit is None else old_limit
                after = "default" if daily_limit is None else daily_limit
                self._audit(
                    admin_id, "limit_changed", f"Daily limit: {before} → {after}{note}", user_id
                )
                changed["limit"] = (old_limit, daily_limit)
            current = self.balance(user_id)
            if current != balance:
                conn.execute(
                    """INSERT INTO balance_adjustments (admin_id, user_id, delta, reason)
                       VALUES (?, ?, ?, ?)""",
                    (admin_id, user_id, balance - current, reason),
                )
                details = f"Tacos to spend: {current} → {balance} 🌮{note}"
                self._audit(admin_id, "balance_set", details, user_id)
                changed["balance"] = (current, balance)
        log.info("User %s edited by %s: %s", user_id, admin_id, sorted(changed) or "no change")
        return changed

    def remaining_today(self, user_id: str, now: float, limit: int = DAILY_TACOS) -> int:
        given = self._int(
            "SELECT COALESCE(SUM(quantity), 0) FROM gifts WHERE giver_id = ? AND taco_day = ?",
            user_id,
            tacotime.taco_day(now).isoformat(),
        )
        return max(limit - given, 0)

    def give(
        self, giver_id: str, gifts: dict[str, int], message_ts: str, limit: int = DAILY_TACOS
    ) -> GiveResult:
        """All-or-nothing: if the total exceeds today's allowance, nothing is sent."""
        sent_at = float(message_ts)
        day = tacotime.taco_day(sent_at).isoformat()
        with self._transaction() as conn:
            remaining = self.remaining_today(giver_id, sent_at, limit)
            if self._scalar("SELECT 1 FROM gifts WHERE message_ts = ?", message_ts):
                log.debug("Gift message %s from %s already recorded", message_ts, giver_id)
                return GiveResult("duplicate", remaining)
            total = sum(gifts.values())
            if total > remaining:
                log.info(
                    "Gift from %s refused: needs %d, %d of %d left",
                    giver_id,
                    total,
                    remaining,
                    limit,
                )
                return GiveResult("over_limit", remaining)

            self._ensure_user(giver_id)
            first_timers = []
            for recipient, quantity in gifts.items():
                self._ensure_user(recipient)
                conn.execute(
                    """INSERT INTO gifts (giver_id, recipient_id, quantity, message_ts, taco_day)
                       VALUES (?, ?, ?, ?, ?)""",
                    (giver_id, recipient, quantity, message_ts, day),
                )
                if self._claim_welcome(recipient):
                    first_timers.append(recipient)
        log.info(
            "Gift from %s: %d taco(s) to %d people (%d left today)%s",
            giver_id,
            total,
            len(gifts),
            remaining - total,
            f", first tacos for {first_timers}" if first_timers else "",
        )
        return GiveResult("ok", remaining - total, first_timers)

    def give_bonus(
        self, admin_id: str, recipient_id: str, quantity: int, reason: str, key: str
    ) -> tuple[bool, bool]:
        """Return (created, is_first_taco). `key` makes double submissions harmless."""
        with self._transaction() as conn:
            if self._scalar("SELECT 1 FROM bonus_tacos WHERE idempotency_key = ?", key):
                log.debug("Bonus %s already recorded", key)
                return False, False
            self._ensure_user(recipient_id)
            conn.execute(
                """INSERT INTO bonus_tacos
                   (admin_id, recipient_id, quantity, reason, idempotency_key)
                   VALUES (?, ?, ?, ?, ?)""",
                (admin_id, recipient_id, quantity, reason, key),
            )
            details = f"{quantity} 🌮" + (f"\n{reason}" if reason else "")
            self._audit(admin_id, "bonus", details, recipient_id)
            first = self._claim_welcome(recipient_id)
            log.info("Bonus: %d taco(s) from %s to %s", quantity, admin_id, recipient_id)
        return True, first

    def last_seen_ts(self) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM sync_state WHERE key = 'last_taco_ts'"
        ).fetchone()
        return row[0] if row else None

    def mark_seen(self, ts: str) -> None:
        """Remember the newest #tacos message handled; never moves backwards."""
        with self._transaction() as conn:
            current = self.last_seen_ts()
            if current is None or float(ts) > float(current):
                conn.execute(
                    "INSERT OR REPLACE INTO sync_state (key, value) VALUES ('last_taco_ts', ?)",
                    (ts,),
                )

    def known_user_ids(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT slack_id FROM users")}

    # ---- stats and leaderboard -----------------------------------------

    def user_stats(self, user_id: str) -> dict[str, int]:
        total = "SELECT COALESCE(SUM(quantity), 0) FROM"
        return {
            "given": self._int(f"{total} gifts WHERE giver_id = ?", user_id),
            "received": self._int(f"{total} gifts WHERE recipient_id = ?", user_id),
        }

    def _totals(self, board: str, start: str, end: str) -> tuple[str, tuple]:
        """SQL (and its arguments) for every active user's total on a board.

        Peer gifts only; admin bonuses don't count.
        """
        columns = {
            "given": ["giver_id"],
            "received": ["recipient_id"],
            "combined": ["giver_id", "recipient_id"],
        }[board]
        union = " UNION ALL ".join(
            f"SELECT {c} AS user_id, quantity FROM gifts WHERE taco_day BETWEEN ? AND ?"
            for c in columns
        )
        sql = f"""SELECT t.user_id, SUM(t.quantity) AS total FROM ({union}) t
                  JOIN users u ON u.slack_id = t.user_id
                  WHERE u.is_active = 1 GROUP BY t.user_id"""
        return sql, (start, end) * len(columns)

    def _ranked(self, board: str, start: str, end: str, limit: int) -> list[tuple[str, int]]:
        sql, args = self._totals(board, start, end)
        rows = self.conn.execute(f"{sql} ORDER BY total DESC, t.user_id LIMIT ?", (*args, limit))
        return [(r["user_id"], r["total"]) for r in rows]

    def _range(self, period: str, now: float) -> tuple[str, str]:
        return (
            leaderboard.period_start(period, now).isoformat(),
            tacotime.taco_day(now).isoformat(),
        )

    def leaderboard(
        self, board: str, period: str, now: float, limit: int = leaderboard.SIZE
    ) -> list[tuple[str, int]]:
        """[(user_id, tacos)], best first. A limit of -1 returns everyone."""
        return self._ranked(board, *self._range(period, now), limit)

    def leaderboard_rank(
        self, board: str, period: str, now: float, user_id: str
    ) -> tuple[int, int] | None:
        """(rank, tacos), or None if they have none. Tied people share a rank."""
        sql, args = self._totals(board, *self._range(period, now))
        row = self.conn.execute(
            f"""WITH totals AS ({sql})
                SELECT 1 + (SELECT COUNT(*) FROM totals t WHERE t.total > me.total), me.total
                FROM totals me WHERE me.user_id = ?""",
            (*args, user_id),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def year_winners(self, year: int) -> dict[str, tuple[list[str], int]] | None:
        """{board: (everyone tied for first, total)}, or None if no tacos that year."""
        winners = {}
        for board in leaderboard.BOARDS:
            rows = self._ranked(board, f"{year}-01-01", f"{year}-12-31", -1)
            if not rows:
                return None
            best = rows[0][1]
            winners[board] = ([user for user, total in rows if total == best], best)
        return winners

    def is_announced(self, year: int) -> bool:
        return bool(self._scalar("SELECT 1 FROM yearly_announcements WHERE year = ?", year))

    def mark_announced(self, year: int) -> None:
        log.info("Year %d marked as announced", year)
        self.conn.execute("INSERT OR IGNORE INTO yearly_announcements (year) VALUES (?)", (year,))

    def leaderboard_period(self, user_id: str, board: str) -> str:
        saved = self._scalar(
            "SELECT period FROM leaderboard_preferences WHERE user_id = ? AND board = ?",
            user_id,
            board,
        )
        return saved if saved in leaderboard.HOME_PERIODS else leaderboard.DEFAULT_PERIOD

    def set_leaderboard_period(self, user_id: str, board: str, period: str) -> None:
        if board not in leaderboard.BOARDS or period not in leaderboard.HOME_PERIODS:
            return
        self.conn.execute(
            "INSERT OR REPLACE INTO leaderboard_preferences (user_id, board, period) "
            "VALUES (?, ?, ?)",
            (user_id, board, period),
        )

    # ---- rewards -------------------------------------------------------

    def _load_reward(self, row: sqlite3.Row) -> Reward:
        variants = self.conn.execute(
            """SELECT id, name, cost FROM reward_variants
               WHERE reward_id = ? AND deleted_at IS NULL ORDER BY position, id""",
            (row["id"],),
        )
        locations = self.conn.execute(
            """SELECT l.name, rl.note FROM reward_locations rl
               JOIN locations l ON l.id = rl.location_id
               WHERE rl.reward_id = ? ORDER BY l.name""",
            (row["id"],),
        ).fetchall()
        return Reward(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            is_hidden=bool(row["is_hidden"]),
            variants=[Variant(**dict(v)) for v in variants],
            locations=[r["name"] for r in locations],
            location_notes={r["name"]: r["note"] for r in locations if r["note"]},
            location_details=row["location_details"],
        )

    def get_reward(self, reward_id: int) -> Reward | None:
        row = self.conn.execute(
            "SELECT * FROM rewards WHERE id = ? AND deleted_at IS NULL", (reward_id,)
        ).fetchone()
        return self._load_reward(row) if row else None

    def list_rewards(
        self, include_hidden: bool = False, location: str | None = None
    ) -> list[Reward]:
        rows = self.conn.execute(
            """SELECT * FROM rewards WHERE deleted_at IS NULL AND (? OR is_hidden = 0)
               ORDER BY name COLLATE NOCASE, id""",
            (include_hidden,),
        ).fetchall()
        rewards = [self._load_reward(r) for r in rows]
        if location:
            wanted = location.casefold()
            # Rewards with no location tag are available everywhere.
            rewards = [
                r
                for r in rewards
                if not r.locations or wanted in (n.casefold() for n in r.locations)
            ]
        return rewards

    def list_locations(self, include_hidden: bool = False) -> list[str]:
        """Locations used by at least one reward."""
        rows = self.conn.execute(
            """SELECT DISTINCT l.name FROM locations l
               JOIN reward_locations rl ON rl.location_id = l.id
               JOIN rewards r ON r.id = rl.reward_id
               WHERE r.deleted_at IS NULL AND (? OR r.is_hidden = 0) ORDER BY l.name""",
            (include_hidden,),
        )
        return [r[0] for r in rows]

    def all_locations(self) -> list[str]:
        """The one shared set offered by the reward form and the handler form: locations
        still used by a reward (hidden ones too) or dedicated to a handler. A location nobody
        uses any more drops out."""
        rows = self.conn.execute(
            """SELECT l.name FROM locations l WHERE
                 EXISTS (SELECT 1 FROM handler_locations hl WHERE hl.location_id = l.id)
                 OR EXISTS (SELECT 1 FROM reward_locations rl
                            JOIN rewards r ON r.id = rl.reward_id
                            WHERE rl.location_id = l.id AND r.deleted_at IS NULL)
               ORDER BY l.name COLLATE NOCASE"""
        )
        return [r[0] for r in rows]

    def save_reward(
        self,
        *,
        reward_id: int | None,
        name: str,
        description: str,
        locations: Sequence[str | tuple[str, str]],
        variants: list[tuple],
        admin_id: str,
        location_details: str = "",
    ) -> int:
        """Create (reward_id=None) or update.

        Each variety is (name, cost) or (name, cost, variant_id). Without an ID it is
        matched by name, so that renaming by ID updates the same variety.
        """
        with self._transaction() as conn:
            before = None if reward_id is None else self.get_reward(reward_id)
            # Hidden rewards still hold their name; removed ones free it. An unchanged
            # name is always accepted, so any older duplicates can still be edited.
            if before is None or _name_key(before.name) != _name_key(name):
                others = conn.execute(
                    "SELECT name FROM rewards WHERE deleted_at IS NULL AND id IS NOT ?",
                    (reward_id,),
                )
                if any(_name_key(r["name"]) == _name_key(name) for r in others):
                    raise DuplicateRewardName(name)
            if reward_id is None:
                created_id = conn.execute(
                    "INSERT INTO rewards (name, description, location_details, created_by) "
                    "VALUES (?, ?, ?, ?)",
                    (name, description, location_details, admin_id),
                ).lastrowid
                if created_id is None:
                    raise RuntimeError("reward insert returned no id")
                reward_id = created_id
            else:
                updated = conn.execute(
                    """UPDATE rewards SET name = ?, description = ?, location_details = ?,
                       updated_at = datetime('now')
                       WHERE id = ? AND deleted_at IS NULL""",
                    (name, description, location_details, reward_id),
                )
                if not updated.rowcount:
                    raise LookupError("reward no longer exists")

            existing = {
                r["id"]: r["name"].casefold()
                for r in conn.execute(
                    "SELECT id, name FROM reward_variants "
                    "WHERE reward_id = ? AND deleted_at IS NULL",
                    (reward_id,),
                )
            }
            rows = [(v[0], v[1], v[2] if len(v) > 2 else None) for v in variants]
            claimed = {variant_id for _, _, variant_id in rows if variant_id in existing}
            unclaimed = {name: i for i, name in existing.items() if i not in claimed}
            rows = [
                (name, cost, i if i in existing else unclaimed.pop(name.casefold(), None))
                for name, cost, i in rows
            ]

            # Retire removed varieties, and park the rest under temporary names, so that
            # names can be reused or swapped without tripping the unique index.
            kept = {i for _, _, i in rows if i is not None}
            for variant_id in existing:
                if variant_id in kept:
                    conn.execute(
                        "UPDATE reward_variants SET name = ? WHERE id = ?",
                        (f"\x01{variant_id}", variant_id),
                    )
                else:
                    # Keep the retired variety's name for the record.
                    conn.execute(
                        "UPDATE reward_variants SET deleted_at = datetime('now') WHERE id = ?",
                        (variant_id,),
                    )
            for position, (variant_name, cost, variant_id) in enumerate(rows):
                if variant_id is None:
                    conn.execute(
                        "INSERT INTO reward_variants (reward_id, name, cost, position) "
                        "VALUES (?, ?, ?, ?)",
                        (reward_id, variant_name, cost, position),
                    )
                else:
                    conn.execute(
                        "UPDATE reward_variants SET name = ?, cost = ?, position = ? WHERE id = ?",
                        (variant_name, cost, position, variant_id),
                    )

            conn.execute("DELETE FROM reward_locations WHERE reward_id = ?", (reward_id,))
            for location in locations:
                location, note = (location, "") if isinstance(location, str) else location
                conn.execute("INSERT OR IGNORE INTO locations (name) VALUES (?)", (location,))
                conn.execute(
                    """INSERT OR IGNORE INTO reward_locations (reward_id, location_id, note)
                       SELECT ?, id, ? FROM locations WHERE name = ?""",
                    (reward_id, note, location),
                )

            after = self.get_reward(reward_id)
            if after is None:
                raise LookupError("reward vanished while being saved")
            if before is None:
                self._audit(admin_id, "reward_created", audit.describe_reward(after))
            elif changes := audit.describe_changes(before, after):
                self._audit(admin_id, "reward_edited", f"{after.name}\n{changes}")
        return reward_id

    def toggle_reward_hidden(self, reward_id: int, admin_id: str) -> None:
        with self._transaction() as conn:
            reward = self.get_reward(reward_id)
            if reward is None:
                return
            conn.execute(
                """UPDATE rewards SET is_hidden = ?, updated_at = datetime('now')
                   WHERE id = ?""",
                (not reward.is_hidden, reward_id),
            )
            action = "reward_unhidden" if reward.is_hidden else "reward_hidden"
            self._audit(admin_id, action, reward.name)

    def remove_reward(self, reward_id: int, admin_id: str) -> None:
        with self._transaction() as conn:
            reward = self.get_reward(reward_id)
            if reward is None:
                return
            conn.execute(
                "UPDATE rewards SET deleted_at = datetime('now') WHERE id = ?", (reward_id,)
            )
            self._audit(admin_id, "reward_removed", reward.name)

    # ---- redemptions ---------------------------------------------------

    def get_redeemable(self, variant_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT v.id, v.name AS variant_name, v.cost, r.name AS reward_name
               FROM reward_variants v JOIN rewards r ON r.id = v.reward_id
               WHERE v.id = ? AND v.deleted_at IS NULL
                 AND r.deleted_at IS NULL AND r.is_hidden = 0""",
            (variant_id,),
        ).fetchone()

    def redeem(
        self, user_id: str, variant_id: int, expected_cost: int, note: str, key: str
    ) -> tuple[Redemption, bool]:
        """Return (redemption, created). `key` makes double submissions harmless."""
        with self._transaction() as conn:
            if existing := self._scalar(
                "SELECT id FROM redemptions WHERE idempotency_key = ?", key
            ):
                log.debug("Redemption %s already recorded", key)
                return self._redemption(existing), False
            item = self.get_redeemable(variant_id)
            if item is None:
                log.info("Redemption by %s refused: variant %s unavailable", user_id, variant_id)
                raise RedemptionError("That reward is no longer available.")
            if item["cost"] != expected_cost:
                log.info("Redemption by %s refused: price changed", user_id)
                raise RedemptionError("The price just changed. Please close this and try again.")
            if not self.is_active(user_id):
                log.warning("Redemption by %s refused: deactivated", user_id)
                raise RedemptionError("Your account is deactivated.")
            balance = self.balance(user_id)
            if balance < item["cost"]:
                log.info("Redemption by %s refused: %d of %d tacos", user_id, balance, item["cost"])
                raise RedemptionError(f"You need {item['cost']} tacos but only have {balance}.")
            self._ensure_user(user_id)
            inserted = conn.execute(
                """INSERT INTO redemptions
                   (user_id, variant_id, reward_name, variant_name, cost, note, idempotency_key)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    user_id,
                    variant_id,
                    item["reward_name"],
                    item["variant_name"],
                    item["cost"],
                    note,
                    key,
                ),
            ).lastrowid
            if inserted is None:
                raise RuntimeError("redemption insert returned no id")
            redemption_id = inserted
            conn.execute(
                "INSERT INTO redemption_status_history (redemption_id, status, changed_by) "
                "VALUES (?, 'pending', ?)",
                (redemption_id, user_id),
            )
            self._audit_redemption(user_id, "redemption_requested", redemption_id)
            log.info("Redemption #%d by %s: %d taco(s)", redemption_id, user_id, item["cost"])
        return self._redemption(redemption_id), True

    def set_status(self, redemption_id: int, status: str, admin_id: str) -> bool:
        """Return False if unchanged (e.g. two admins clicked) or already refunded."""
        complete = status == "complete"
        with self._transaction() as conn:
            changed = conn.execute(
                """UPDATE redemptions SET status = ?,
                       completed_by = ?,
                       completed_at = CASE WHEN ? THEN datetime('now') END
                   WHERE id = ? AND status <> ? AND status <> 'refunded'""",
                (status, admin_id if complete else None, complete, redemption_id, status),
            ).rowcount
            if changed:
                conn.execute(
                    "INSERT INTO redemption_status_history (redemption_id, status, changed_by) "
                    "VALUES (?, ?, ?)",
                    (redemption_id, status, admin_id),
                )
                action = "redemption_completed" if complete else "redemption_reopened"
                self._audit_redemption(admin_id, action, redemption_id)
            else:
                log.debug("Redemption #%d already %s (or refunded)", redemption_id, status)
        return bool(changed)

    def refund(self, redemption_id: int, admin_id: str, reason: str, hide_reward: bool) -> bool:
        """Cancel and return the tacos. Final; False if already refunded or unknown."""
        if not reason.strip():
            raise ValueError("a refund needs a reason")
        with self._transaction() as conn:
            changed = conn.execute(
                """UPDATE redemptions SET status = 'refunded', refunded_by = ?,
                       refunded_at = datetime('now'), refund_reason = ?
                   WHERE id = ? AND status <> 'refunded'""",
                (admin_id, reason.strip(), redemption_id),
            ).rowcount
            if not changed:
                log.debug("Redemption #%d already refunded or unknown", redemption_id)
                return False
            conn.execute(
                "INSERT INTO redemption_status_history (redemption_id, status, changed_by) "
                "VALUES (?, 'refunded', ?)",
                (redemption_id, admin_id),
            )
            self._audit_redemption(admin_id, "redemption_refunded", redemption_id)
            if hide_reward:
                reward = conn.execute(
                    """SELECT r.id, r.name FROM redemptions d
                       JOIN reward_variants v ON v.id = d.variant_id
                       JOIN rewards r ON r.id = v.reward_id
                       WHERE d.id = ? AND r.is_hidden = 0 AND r.deleted_at IS NULL""",
                    (redemption_id,),
                ).fetchone()
                if reward:
                    conn.execute(
                        "UPDATE rewards SET is_hidden = 1, updated_at = datetime('now') "
                        "WHERE id = ?",
                        (reward["id"],),
                    )
                    self._audit(admin_id, "reward_hidden", reward["name"])
        return True

    def list_closed_redemptions(self, limit: int = 10) -> list[Redemption]:
        """Completed and refunded, most recently closed first."""
        rows = self.conn.execute(
            _REDEMPTION_SELECT
            + """ WHERE r.status <> 'pending'
                  ORDER BY COALESCE(r.refunded_at, r.completed_at) DESC, r.id DESC LIMIT ?""",
            (limit,),
        )
        return [Redemption(**dict(r)) for r in rows]

    @staticmethod
    def _redemption_match(query: str, user_ids: list[str]) -> tuple[str, list]:
        """WHERE clause for a search over reward, variety, request note and given people."""
        query = query.replace("\x00", "").strip()  # SQLite cuts a LIKE pattern at a NUL
        if not query:
            return "1", []
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses = [
            f"{column} LIKE ? ESCAPE '\\'"
            for column in ("r.reward_name", "r.variant_name", "r.note")
        ]
        params: list = [like] * len(clauses)
        if user_ids:
            clauses.append(f"r.user_id IN ({','.join('?' * len(user_ids))})")
            params += user_ids
        return "(" + " OR ".join(clauses) + ")", params

    def search_redemptions(
        self, query: str, user_ids: list[str], limit: int, offset: int
    ) -> list[Redemption]:
        """Pending ones first, oldest first; then completed and refunded, newest first."""
        where, params = self._redemption_match(query, user_ids)
        rows = self.conn.execute(
            _REDEMPTION_SELECT
            + f""" WHERE {where}
                  ORDER BY r.status <> 'pending',
                           CASE WHEN r.status = 'pending' THEN r.id END ASC,
                           COALESCE(r.refunded_at, r.completed_at) DESC, r.id DESC
                  LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        )
        return [Redemption(**dict(r)) for r in rows]

    def count_matching_redemptions(self, query: str, user_ids: list[str]) -> int:
        where, params = self._redemption_match(query, user_ids)
        return self._int("SELECT COUNT(*) FROM redemptions r WHERE " + where, *params)

    def stale_pending(self, created_before: str) -> list[Redemption]:
        """Pending redemptions made before this UTC timestamp ("YYYY-MM-DD HH:MM:SS") that
        nobody has been reminded about yet, oldest first."""
        rows = self.conn.execute(
            _REDEMPTION_SELECT
            + """ WHERE r.status = 'pending' AND r.reminded_at IS NULL AND r.created_at <= ?
                  ORDER BY r.id""",
            (created_before,),
        )
        return [Redemption(**dict(r)) for r in rows]

    def mark_reminded(self, redemption_ids: list[int]) -> None:
        log.info("Marked redemptions %s as reminded", redemption_ids)
        self.conn.executemany(
            "UPDATE redemptions SET reminded_at = datetime('now') WHERE id = ?",
            [(i,) for i in redemption_ids],
        )

    def _audit_redemption(self, actor_id: str, action: str, redemption_id: int) -> None:
        r = self._redemption(redemption_id)
        variety = f" ({r.variant_name})" if r.variant_name else ""
        details = f"#{r.id} {r.reward_name}{variety}, {r.cost} 🌮"
        if action == "redemption_requested" and r.note:
            details += f"\nNote: {r.note}"
        if action == "redemption_refunded":
            details += f"\nReason: {r.refund_reason}"
        self._audit(actor_id, action, details, r.user_id)

    def get_redemption(self, redemption_id: int) -> Redemption | None:
        row = self.conn.execute(_REDEMPTION_SELECT + " WHERE r.id = ?", (redemption_id,)).fetchone()
        return Redemption(**dict(row)) if row else None

    def list_redemptions(
        self, *, user_id: str | None = None, status: str | None = None, limit: int = 20
    ) -> list[Redemption]:
        # Pending queues are oldest-first; everything else is newest-first.
        order = "ASC" if status == "pending" else "DESC"
        rows = self.conn.execute(
            _REDEMPTION_SELECT
            + f""" WHERE (? IS NULL OR r.user_id = ?) AND (? IS NULL OR r.status = ?)
                  ORDER BY r.id {order} LIMIT ?""",
            (user_id, user_id, status, status, limit),
        )
        return [Redemption(**dict(r)) for r in rows]

    def count_redemptions(self, status: str) -> int:
        return self._int("SELECT COUNT(*) FROM redemptions WHERE status = ?", status)
