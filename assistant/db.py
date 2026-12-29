"""SQLite state. One file, stdlib only, no ORM. Add columns as needed (see
_ADDED_COLUMNS) — this is personal and small forever.

Several processes write it (the daemon, the timer jobs, the HTTP API), each
under its own `actor` name. Every change to an AUDITED table is recorded in
change_log by triggers, in the same transaction as the change itself.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    chat_id INTEGER,
    role    TEXT NOT NULL,                    -- 'user' | 'assistant'
    text    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY,
    created      TEXT NOT NULL DEFAULT (datetime('now')),
    title        TEXT NOT NULL,
    project      TEXT,
    due          TEXT,                          -- ISO 8601, nullable
    scheduled    TEXT,                          -- ISO 8601, nullable
    estimate_min INTEGER,
    status       TEXT NOT NULL DEFAULT 'open',  -- open | done | dropped
    scope        TEXT NOT NULL DEFAULT 'personal'  -- personal | work
);

-- The assistant's own planning layer: the time blocks it schedules, published
-- as an ICS feed Leo subscribes to. Separate from the (read-only) work
-- calendar, which stays the source of truth for existing commitments.
CREATE TABLE IF NOT EXISTS plan_events (
    id       INTEGER PRIMARY KEY,
    created  TEXT NOT NULL DEFAULT (datetime('now')),
    summary  TEXT NOT NULL,
    start_at TEXT NOT NULL,   -- ISO 8601 with offset
    end_at   TEXT NOT NULL,   -- ISO 8601 with offset
    notes    TEXT
);

-- Durable facts the assistant chooses to remember about Leo, independent of the
-- conversation session (which the Agent SDK compacts over time). Injected into
-- the system prompt every turn, so they survive compaction and restarts.
CREATE TABLE IF NOT EXISTS memories (
    id      INTEGER PRIMARY KEY,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    text    TEXT NOT NULL
);

-- Self-set triggers: the assistant schedules itself to message Leo later. The
-- daemon fires due ones through the brain. fire_at is UTC ISO 8601 so the due
-- check can't be fooled by a DST change.
CREATE TABLE IF NOT EXISTS reminders (
    id      INTEGER PRIMARY KEY,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    fire_at TEXT NOT NULL,                  -- UTC ISO 8601
    prompt  TEXT NOT NULL,                  -- instruction to future-self
    chat_id INTEGER NOT NULL,
    done    INTEGER NOT NULL DEFAULT 0
);

-- Work-calendar invites the assistant sent, so it can later UPDATE (same uid,
-- higher sequence) or CANCEL (METHOD:CANCEL) them. Without the stored uid an
-- invite can't be referenced again.
CREATE TABLE IF NOT EXISTS sent_invites (
    id       INTEGER PRIMARY KEY,
    created  TEXT NOT NULL DEFAULT (datetime('now')),
    uid      TEXT NOT NULL,
    summary  TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at   TEXT NOT NULL,
    show_as  TEXT NOT NULL DEFAULT 'busy',
    rrule    TEXT,                          -- RRULE string if recurring, else NULL
    sequence INTEGER NOT NULL DEFAULT 0,
    status   TEXT NOT NULL DEFAULT 'sent'   -- sent | cancelled
);

-- One occurrence of a recurring series changed on its own: moved/renamed, or
-- cancelled. `occurrence` is that occurrence's ORIGINAL start (ISO with offset),
-- which is what iCalendar's RECURRENCE-ID / EXDATE name it by. `kind` says which
-- series table event_id points into.
CREATE TABLE IF NOT EXISTS overrides (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,                -- plan | invite
    event_id   INTEGER NOT NULL,
    occurrence TEXT NOT NULL,
    start_at   TEXT,                         -- NULL when cancelled
    end_at     TEXT,
    summary    TEXT,                         -- NULL = keep the series' summary
    cancelled  INTEGER NOT NULL DEFAULT 0,
    UNIQUE (kind, event_id, occurrence)
);

-- Things to bring up when Leo next talks about a topic, not at a time. Pending
-- ones are listed in the system prompt; the agent clears one once acted on.
CREATE TABLE IF NOT EXISTS topic_triggers (
    id      INTEGER PRIMARY KEY,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    topic   TEXT NOT NULL,
    prompt  TEXT NOT NULL,
    done    INTEGER NOT NULL DEFAULT 0
);

-- Gym. The exercise list the assistant maintains. One row per movement: a
-- different angle, grip or piece of equipment is a different exercise, with its
-- own history and progression. The rep range is the coach's decision, so it
-- starts empty; once set, progression is double progression (work up to
-- rep_high on every set, then add increment_kg and start again at rep_low).
CREATE TABLE IF NOT EXISTS exercises (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    notes        TEXT,                   -- setup and cues only, never the variant
    increment_kg REAL,                   -- NULL until the coach sets it
    rep_low      INTEGER,
    rep_high     INTEGER,
    active       INTEGER NOT NULL DEFAULT 1
);

-- One row per set, logged from the gym page or by the assistant. client_id is
-- made by the writer so a set retried after lost signal is stored once.
CREATE TABLE IF NOT EXISTS workout_sets (
    id          INTEGER PRIMARY KEY,
    client_id   TEXT UNIQUE,
    created     TEXT NOT NULL DEFAULT (datetime('now')),
    date        TEXT NOT NULL,           -- local YYYY-MM-DD of the session
    exercise_id INTEGER NOT NULL REFERENCES exercises(id),
    weight_kg   REAL NOT NULL,           -- added weight; 0 = bodyweight only
    reps        INTEGER NOT NULL
);

-- The assistant's plan for one session, shown prefilled on the gym page.
CREATE TABLE IF NOT EXISTS workout_plan (
    id          INTEGER PRIMARY KEY,
    date        TEXT NOT NULL,           -- local YYYY-MM-DD
    sort        INTEGER NOT NULL,
    exercise_id INTEGER NOT NULL REFERENCES exercises(id),
    sets        INTEGER NOT NULL,
    reps        INTEGER NOT NULL,
    weight_kg   REAL NOT NULL,
    note        TEXT
);

-- What Leo actually did (sleep, study, gym, ...), for plan-vs-actual and stats.
CREATE TABLE IF NOT EXISTS activity_log (
    id       INTEGER PRIMARY KEY,
    created  TEXT NOT NULL DEFAULT (datetime('now')),
    kind     TEXT NOT NULL,          -- lower-case: sleep, study, work, gym, ...
    start_at TEXT NOT NULL,          -- ISO 8601 with offset
    end_at   TEXT NOT NULL,
    note     TEXT
);

-- Every change to an AUDITED table: the whole row before and after, as JSON.
-- Written by the triggers in _audit, never edited, dropped after a year.
-- change_id groups what one API request did; NULL for the assistant's own turns.
CREATE TABLE IF NOT EXISTS change_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL DEFAULT (datetime('now')),
    actor     TEXT NOT NULL,
    change_id TEXT,
    tbl       TEXT NOT NULL,
    row_id    INTEGER NOT NULL,
    action    TEXT NOT NULL,                -- insert | update | delete
    before    TEXT,
    after     TEXT
);
CREATE INDEX IF NOT EXISTS change_log_change ON change_log (change_id);
CREATE INDEX IF NOT EXISTS change_log_ts ON change_log (ts);
CREATE TRIGGER IF NOT EXISTS change_log_no_update BEFORE UPDATE ON change_log
BEGIN SELECT RAISE(ABORT, 'change_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS change_log_no_delete BEFORE DELETE ON change_log
WHEN OLD.ts > datetime('now', '-365 days')
BEGIN SELECT RAISE(ABORT, 'change_log is append-only'); END;

-- Invite mails to send, written in the same transaction as the sent_invites row
-- they are about, sent by mailer.py. message is JSON, see invites._queue.
CREATE TABLE IF NOT EXISTS outbox (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    created   TEXT NOT NULL DEFAULT (datetime('now')),
    invite_id INTEGER NOT NULL,
    message   TEXT NOT NULL,
    status    TEXT NOT NULL DEFAULT 'queued',  -- queued | sent | failed
    finished  TEXT
);

-- Answers already given to API writes, so a retry gets the same answer instead
-- of a second change. Kept for a week.
CREATE TABLE IF NOT EXISTS idempotency (
    client    TEXT NOT NULL,
    key       TEXT NOT NULL,
    ts        TEXT NOT NULL DEFAULT (datetime('now')),
    request   TEXT NOT NULL,                -- hash of method, path and body
    status    INTEGER NOT NULL,
    body      BLOB NOT NULL,
    change_id TEXT NOT NULL,
    PRIMARY KEY (client, key)
);
"""

AUDITED = (
    "tasks", "plan_events", "overrides", "memories", "reminders", "topic_triggers",
    "exercises", "workout_sets", "workout_plan", "activity_log", "sent_invites",
)


# Columns added to a table after its first release. `CREATE TABLE IF NOT EXISTS`
# leaves a pre-existing table untouched, so a database created by an older
# version is missing them — patch them in on connect. Idempotent: each is added
# only if absent, so fresh databases (which already have them) are unaffected.
# ADD COLUMN with NOT NULL needs a DEFAULT, which these have.
_ADDED_COLUMNS = [
    ("sent_invites", "show_as", "TEXT NOT NULL DEFAULT 'busy'"),
    ("sent_invites", "rrule", "TEXT"),
    ("plan_events", "rrule", "TEXT"),
    # Fire only if Leo hasn't written since the reminder was set (a nudge that
    # is moot once he's replied, e.g. a wake-up check).
    ("reminders", "only_if_silent", "INTEGER NOT NULL DEFAULT 0"),
    # Who gets `prompt` when it fires: 'agent' = the brain, as an instruction;
    # 'text' = Leo, word for word. The API only makes 'text' ones: an 'agent' one
    # would let any API client instruct the brain, which can do more than it may.
    ("reminders", "deliver", "TEXT NOT NULL DEFAULT 'agent'"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _ADDED_COLUMNS:
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    conn.commit()


class Connection(sqlite3.Connection):
    """The functions below each commit. Between begin() and finish() those
    commits do nothing, so several of them become one transaction."""

    _held = False

    def commit(self) -> None:
        if not self._held:
            super().commit()

    def begin(self, change_id: str | None) -> None:
        self.execute("BEGIN IMMEDIATE")
        self._held = True
        self.execute("UPDATE audit_ctx SET change_id = ?", (change_id,))

    def finish(self, ok: bool) -> None:
        self._held = False
        if ok:
            self.commit()
        else:
            self.rollback()


@contextlib.contextmanager
def atomic(conn: Connection) -> Iterator[None]:
    """Several of the functions below as one transaction. Inside an API request,
    which is one already, it changes nothing."""
    if conn._held:
        yield
        return
    conn.begin(None)
    ok = False
    try:
        yield
        ok = True
    finally:
        conn.finish(ok)


def row_json(conn: sqlite3.Connection, table: str, prefix: str = "") -> str:
    """The SQL expression for a whole row of `table` as JSON."""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    return "json_object(" + ", ".join(f"'{c}', {prefix}{c}" for c in cols) + ")"


def _audit(conn: sqlite3.Connection, actor: str) -> None:
    """Triggers that write change_log. TEMP, so they belong to this connection
    and can read its actor; and a rollback to older code finds nothing new."""
    conn.execute("CREATE TEMP TABLE audit_ctx (actor TEXT, change_id TEXT)")
    conn.execute("INSERT INTO audit_ctx VALUES (?, NULL)", (actor,))
    for t in AUDITED:
        old, new = row_json(conn, t, "OLD."), row_json(conn, t, "NEW.")
        for action, before, after, when in (
            ("insert", "NULL", new, ""),
            ("update", old, new, f"WHEN {old} IS NOT {new}"),
            ("delete", old, "NULL", ""),
        ):
            rid = "OLD.id" if action == "delete" else "NEW.id"
            conn.execute(
                f"CREATE TEMP TRIGGER audit_{t}_{action} AFTER {action} ON main.{t} {when} BEGIN "
                "INSERT INTO change_log (actor, change_id, tbl, row_id, action, before, after) "
                f"SELECT actor, change_id, '{t}', {rid}, '{action}', {before}, {after} "
                "FROM audit_ctx; END"
            )
    conn.commit()


def open_db(path: Path | str, actor: str) -> Connection:
    """A connection to a database that connect() has already prepared."""
    conn = sqlite3.connect(path, timeout=10, factory=Connection, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA temp_store=MEMORY")
    _audit(conn, actor)
    return conn


def connect(path: Path, actor: str = "assistant") -> Connection:
    """Create or migrate the database, then open it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.close()
    return open_db(path, actor)


def prune(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM change_log WHERE ts <= datetime('now', '-365 days')")
    conn.execute("DELETE FROM idempotency WHERE ts <= datetime('now', '-7 days')")
    conn.commit()


# --- meta (small key/value: e.g. the Claude session id to resume) -----------


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def log_message(conn: sqlite3.Connection, chat_id: int, role: str, text: str) -> None:
    conn.execute(
        "INSERT INTO messages (chat_id, role, text) VALUES (?, ?, ?)",
        (chat_id, role, text),
    )
    conn.commit()


def recent_messages(conn: sqlite3.Connection, limit: int = 12) -> list[sqlite3.Row]:
    """The last `limit` messages, oldest first — the agent's short-term memory."""
    rows = conn.execute(
        "SELECT role, text FROM messages ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return list(reversed(rows))


# --- tasks -------------------------------------------------------------------

_UPDATABLE = {"title", "due", "scheduled", "project", "estimate_min", "scope", "status"}


def add_task(
    conn: sqlite3.Connection,
    title: str,
    due: str | None = None,
    project: str | None = None,
    estimate_min: int | None = None,
    scope: str = "personal",
) -> int:
    cur = conn.execute(
        "INSERT INTO tasks (title, due, project, estimate_min, scope) VALUES (?, ?, ?, ?, ?)",
        (title, due, project, estimate_min, scope),
    )
    conn.commit()
    return cur.lastrowid


def list_tasks(conn: sqlite3.Connection, status: str = "open") -> list[sqlite3.Row]:
    order = "ORDER BY (due IS NULL), due, id"
    if status == "all":
        return conn.execute(f"SELECT * FROM tasks {order}").fetchall()
    return conn.execute(f"SELECT * FROM tasks WHERE status = ? {order}", (status,)).fetchall()


def set_status(conn: sqlite3.Connection, task_id: int, status: str) -> bool:
    cur = conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
    conn.commit()
    return cur.rowcount > 0


def update_task(conn: sqlite3.Connection, task_id: int, fields: dict) -> bool:
    fields = {k: v for k, v in fields.items() if k in _UPDATABLE}
    if not fields:
        return False
    assignments = ", ".join(f"{k} = ?" for k in fields)
    cur = conn.execute(
        f"UPDATE tasks SET {assignments} WHERE id = ?", (*fields.values(), task_id)
    )
    conn.commit()
    return cur.rowcount > 0


# --- plan events (the assistant's published calendar) ------------------------


def add_event(
    conn: sqlite3.Connection,
    summary: str,
    start_at: str,
    end_at: str,
    notes: str | None = None,
    rrule: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO plan_events (summary, start_at, end_at, notes, rrule) VALUES (?, ?, ?, ?, ?)",
        (summary, start_at, end_at, notes, rrule),
    )
    conn.commit()
    return cur.lastrowid


def get_event(conn: sqlite3.Connection, event_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM plan_events WHERE id = ?", (event_id,)).fetchone()


_EVENT_FIELDS = {"summary", "start_at", "end_at", "notes", "rrule"}


def update_event(conn: sqlite3.Connection, event_id: int, fields: dict) -> bool:
    """Edit a block (or a whole series) in place; the id stays the same."""
    fields = {k: v for k, v in fields.items() if k in _EVENT_FIELDS}
    if not fields:
        return False
    assignments = ", ".join(f"{k} = ?" for k in fields)
    cur = conn.execute(
        f"UPDATE plan_events SET {assignments} WHERE id = ?", (*fields.values(), event_id)
    )
    conn.commit()
    return cur.rowcount > 0


def list_events(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All planning blocks, earliest first — for the ICS feed and the plan view."""
    return conn.execute("SELECT * FROM plan_events ORDER BY start_at, id").fetchall()


def delete_event(conn: sqlite3.Connection, event_id: int) -> bool:
    cur = conn.execute("DELETE FROM plan_events WHERE id = ?", (event_id,))
    conn.execute("DELETE FROM overrides WHERE kind = 'plan' AND event_id = ?", (event_id,))
    conn.commit()
    return cur.rowcount > 0


# --- per-occurrence overrides of recurring series ----------------------------


def set_override(
    conn: sqlite3.Connection,
    kind: str,
    event_id: int,
    occurrence: str,
    start_at: str | None = None,
    end_at: str | None = None,
    summary: str | None = None,
    cancelled: bool = False,
) -> None:
    """Move/rename or cancel one occurrence. A later call for the same occurrence
    replaces the earlier one (move it twice and only the last move counts)."""
    conn.execute(
        "INSERT INTO overrides (kind, event_id, occurrence, start_at, end_at, summary, cancelled) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(kind, event_id, occurrence) DO UPDATE SET "
        "start_at = excluded.start_at, end_at = excluded.end_at, summary = excluded.summary, "
        "cancelled = excluded.cancelled",
        (kind, event_id, occurrence, start_at, end_at, summary, int(cancelled)),
    )
    conn.commit()


def list_overrides(conn: sqlite3.Connection, kind: str, event_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM overrides WHERE kind = ? AND event_id = ? ORDER BY occurrence",
        (kind, event_id),
    ).fetchall()


# --- memories (durable facts, injected into the system prompt) ---------------


def add_memory(conn: sqlite3.Connection, text: str) -> int:
    cur = conn.execute("INSERT INTO memories (text) VALUES (?)", (text,))
    conn.commit()
    return cur.lastrowid


def list_memories(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT id, text FROM memories ORDER BY id").fetchall()


def delete_memory(conn: sqlite3.Connection, mem_id: int) -> bool:
    cur = conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
    conn.commit()
    return cur.rowcount > 0


# --- reminders (self-set triggers) -------------------------------------------


def add_reminder(
    conn: sqlite3.Connection,
    fire_at: str,
    prompt: str,
    chat_id: int,
    only_if_silent: bool = False,
    deliver: str = "agent",
) -> int:
    cur = conn.execute(
        "INSERT INTO reminders (fire_at, prompt, chat_id, only_if_silent, deliver) "
        "VALUES (?, ?, ?, ?, ?)",
        (fire_at, prompt, chat_id, int(only_if_silent), deliver),
    )
    conn.commit()
    return cur.lastrowid


def pending_reminders(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Not-yet-fired reminders, earliest first. The caller compares fire_at to now."""
    return conn.execute(
        "SELECT * FROM reminders WHERE done = 0 ORDER BY fire_at, id"
    ).fetchall()


def mark_reminder_done(conn: sqlite3.Connection, rid: int) -> None:
    conn.execute("UPDATE reminders SET done = 1 WHERE id = ?", (rid,))
    conn.commit()


def cancel_reminder(conn: sqlite3.Connection, rid: int) -> bool:
    cur = conn.execute("DELETE FROM reminders WHERE id = ? AND done = 0", (rid,))
    conn.commit()
    return cur.rowcount > 0


# --- sent work-calendar invites (to allow update / cancel) -------------------


def add_sent_invite(
    conn: sqlite3.Connection,
    uid: str,
    summary: str,
    start_at: str,
    end_at: str,
    show_as: str,
    rrule: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO sent_invites (uid, summary, start_at, end_at, show_as, rrule) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (uid, summary, start_at, end_at, show_as, rrule),
    )
    conn.commit()
    return cur.lastrowid


def list_sent_invites(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sent_invites WHERE status = 'sent' ORDER BY start_at, id"
    ).fetchall()


def get_sent_invite(conn: sqlite3.Connection, invite_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sent_invites WHERE id = ?", (invite_id,)).fetchone()


def bump_sent_invite(
    conn: sqlite3.Connection,
    invite_id: int,
    summary: str,
    start_at: str,
    end_at: str,
    show_as: str,
    rrule: str | None = None,
) -> int:
    """Record an update: higher SEQUENCE + new fields. Returns the new sequence, or -1."""
    cur = conn.execute(
        "UPDATE sent_invites SET sequence = sequence + 1, summary = ?, start_at = ?, "
        "end_at = ?, show_as = ?, rrule = ? WHERE id = ? AND status = 'sent'",
        (summary, start_at, end_at, show_as, rrule, invite_id),
    )
    conn.commit()
    if cur.rowcount == 0:
        return -1
    row = get_sent_invite(conn, invite_id)
    return row["sequence"]


def cancel_sent_invite(conn: sqlite3.Connection, invite_id: int) -> bool:
    cur = conn.execute(
        "UPDATE sent_invites SET sequence = sequence + 1, status = 'cancelled' "
        "WHERE id = ? AND status = 'sent'",
        (invite_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def add_outbox(conn: sqlite3.Connection, invite_id: int, message: str) -> None:
    conn.execute("INSERT INTO outbox (invite_id, message) VALUES (?, ?)", (invite_id, message))
    conn.commit()


def queued_outbox(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM outbox WHERE status = 'queued' ORDER BY id").fetchall()


def finish_outbox(conn: sqlite3.Connection, oid: int, status: str) -> None:
    conn.execute(
        "UPDATE outbox SET status = ?, finished = datetime('now') WHERE id = ?", (status, oid)
    )
    conn.commit()


def invite_delivery(conn: sqlite3.Connection, invite_id: int) -> str:
    """How the newest mail about an invite is doing. Older ones left no trace."""
    row = conn.execute(
        "SELECT status FROM outbox WHERE invite_id = ? ORDER BY id DESC LIMIT 1", (invite_id,)
    ).fetchone()
    return row["status"] if row else "sent"


def leo_wrote_since(conn: sqlite3.Connection, since: str) -> bool:
    """Has Leo sent a message after `since` (a sqlite datetime('now') string)?"""
    row = conn.execute(
        "SELECT 1 FROM messages WHERE role = 'user' AND ts > ? LIMIT 1", (since,)
    ).fetchone()
    return row is not None


# --- topic triggers ----------------------------------------------------------


def add_topic_trigger(conn: sqlite3.Connection, topic: str, prompt: str) -> int:
    cur = conn.execute("INSERT INTO topic_triggers (topic, prompt) VALUES (?, ?)", (topic, prompt))
    conn.commit()
    return cur.lastrowid


def pending_topic_triggers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM topic_triggers WHERE done = 0 ORDER BY id").fetchall()


def clear_topic_trigger(conn: sqlite3.Connection, tid: int) -> bool:
    cur = conn.execute("UPDATE topic_triggers SET done = 1 WHERE id = ? AND done = 0", (tid,))
    conn.commit()
    return cur.rowcount > 0


# --- activity log ------------------------------------------------------------


def add_activity(
    conn: sqlite3.Connection, kind: str, start_at: str, end_at: str, note: str | None = None
) -> int:
    cur = conn.execute(
        "INSERT INTO activity_log (kind, start_at, end_at, note) VALUES (?, ?, ?, ?)",
        (kind.strip().lower(), start_at, end_at, note),
    )
    conn.commit()
    return cur.lastrowid


def list_activity(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All entries, earliest first; callers window them (ISO strings with mixed
    offsets don't compare correctly in SQL)."""
    return conn.execute("SELECT * FROM activity_log ORDER BY start_at, id").fetchall()


def delete_activity(conn: sqlite3.Connection, aid: int) -> bool:
    cur = conn.execute("DELETE FROM activity_log WHERE id = ?", (aid,))
    conn.commit()
    return cur.rowcount > 0


# --- gym ---------------------------------------------------------------------

_EXERCISE_FIELDS = {"name", "notes", "increment_kg", "rep_low", "rep_high", "active"}


def get_exercise(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM exercises WHERE name = ?", (name.strip(),)).fetchone()


def save_exercise(conn: sqlite3.Connection, name: str, fields: dict) -> int:
    """Add an exercise, or update the one with this name (case-insensitive)."""
    fields = {k: v for k, v in fields.items() if k in _EXERCISE_FIELDS and v is not None}
    row = get_exercise(conn, name)
    if row is None:
        fields.setdefault("name", name.strip())
        cur = conn.execute(
            f"INSERT INTO exercises ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
            tuple(fields.values()),
        )
        conn.commit()
        return cur.lastrowid
    if fields:
        assignments = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE exercises SET {assignments} WHERE id = ?", (*fields.values(), row["id"]))
        conn.commit()
    return row["id"]


def update_exercise(conn: sqlite3.Connection, ex_id: int, fields: dict) -> bool:
    """Change an exercise by id. Unlike save_exercise, None clears a field."""
    fields = {k: v for k, v in fields.items() if k in _EXERCISE_FIELDS}
    if not fields:
        return False
    assignments = ", ".join(f"{k} = ?" for k in fields)
    cur = conn.execute(f"UPDATE exercises SET {assignments} WHERE id = ?", (*fields.values(), ex_id))
    conn.commit()
    return cur.rowcount > 0


def list_exercises(conn: sqlite3.Connection, active_only: bool = False) -> list[sqlite3.Row]:
    where = "WHERE active = 1" if active_only else ""
    return conn.execute(f"SELECT * FROM exercises {where} ORDER BY name").fetchall()


def add_set(
    conn: sqlite3.Connection, client_id: str, date: str, exercise_id: int, weight_kg: float, reps: int
) -> sqlite3.Row:
    """Store a set once per client_id (a retry returns the stored row)."""
    conn.execute(
        "INSERT OR IGNORE INTO workout_sets (client_id, date, exercise_id, weight_kg, reps) "
        "VALUES (?, ?, ?, ?, ?)",
        (client_id, date, exercise_id, weight_kg, reps),
    )
    conn.commit()
    return conn.execute("SELECT * FROM workout_sets WHERE client_id = ?", (client_id,)).fetchone()


def delete_set(conn: sqlite3.Connection, set_id: int) -> bool:
    cur = conn.execute("DELETE FROM workout_sets WHERE id = ?", (set_id,))
    conn.commit()
    return cur.rowcount > 0


_SET_FIELDS = {"date", "exercise_id", "weight_kg", "reps"}


def update_set(conn: sqlite3.Connection, set_id: int, fields: dict) -> bool:
    """Change a logged set in place, so it keeps its place in the session order."""
    fields = {k: v for k, v in fields.items() if k in _SET_FIELDS and v is not None}
    if not fields:
        return conn.execute("SELECT 1 FROM workout_sets WHERE id = ?", (set_id,)).fetchone() is not None
    assignments = ", ".join(f"{k} = ?" for k in fields)
    cur = conn.execute(f"UPDATE workout_sets SET {assignments} WHERE id = ?", (*fields.values(), set_id))
    conn.commit()
    return cur.rowcount > 0


def sets_on(conn: sqlite3.Connection, date: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM workout_sets WHERE date = ? ORDER BY id", (date,)).fetchall()


def sessions(
    conn: sqlite3.Connection, exercise_id: int, before: str | None = None, limit: int = 5
) -> list[tuple[str, list[tuple[float, int]]]]:
    """The last `limit` session dates for an exercise (before `before`, if
    given), newest first, each with its sets in logged order."""
    q = "SELECT DISTINCT date FROM workout_sets WHERE exercise_id = ?"
    args: list = [exercise_id]
    if before:
        q += " AND date < ?"
        args.append(before)
    dates = [r[0] for r in conn.execute(q + " ORDER BY date DESC LIMIT ?", (*args, limit))]
    out = []
    for d in dates:
        rows = conn.execute(
            "SELECT weight_kg, reps FROM workout_sets WHERE exercise_id = ? AND date = ? ORDER BY id",
            (exercise_id, d),
        )
        out.append((d, [(r["weight_kg"], r["reps"]) for r in rows]))
    return out


def set_plan(conn: sqlite3.Connection, date: str, items: list[dict]) -> None:
    """Replace the plan for `date`. items: exercise_id, sets, reps, weight_kg, note."""
    conn.execute("DELETE FROM workout_plan WHERE date = ?", (date,))
    conn.executemany(
        "INSERT INTO workout_plan (date, sort, exercise_id, sets, reps, weight_kg, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (date, i, it["exercise_id"], it["sets"], it["reps"], it["weight_kg"], it.get("note"))
            for i, it in enumerate(items)
        ],
    )
    conn.commit()


def get_plan(conn: sqlite3.Connection, date: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT p.*, e.name FROM workout_plan p JOIN exercises e ON e.id = p.exercise_id "
        "WHERE p.date = ? ORDER BY p.sort",
        (date,),
    ).fetchall()
