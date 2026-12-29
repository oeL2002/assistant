"""Invites to Leo's work calendar. They are emails, so a change here is a row in
sent_invites plus a message in the outbox, in one transaction; mailer.py sends
what is queued. The recipient is the mailer's configuration, never an argument.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import uuid
from typing import Any

from . import db
from .calendar import TZ, Event, expand, parse_local
from .errors import Conflict, Invalid, NotFound
from .mail import build_invite
from .plan import check_rrule

SHOW_AS = ("busy", "free", "tentative", "outofoffice")
MAX_PER_DAY = 50  # a confused agent must not flood the mailbox


def _queue(
    conn: sqlite3.Connection,
    invite_id: int,
    summary: str,
    start: dt.datetime,
    end: dt.datetime,
    notes: str | None = None,
    method: str = "REQUEST",
    show_as: str | None = None,
    occurrence: dt.datetime | None = None,
) -> None:
    """Queue the mail for an invite as it now stands in sent_invites."""
    today = conn.execute(
        "SELECT count(*) FROM outbox WHERE created > datetime('now', '-1 day')"
    ).fetchone()[0]
    if today >= MAX_PER_DAY:
        raise Conflict(f"{MAX_PER_DAY} invite mails in 24 hours is the limit. Try again later.")
    row = db.get_sent_invite(conn, invite_id)
    message = {
        "uid": row["uid"], "sequence": row["sequence"], "method": method, "summary": summary,
        "start": start.isoformat(), "end": end.isoformat(), "notes": notes,
        "show_as": show_as or row["show_as"], "rrule": None if occurrence else row["rrule"],
        "recurrence_id": occurrence.isoformat() if occurrence else None,
    }
    db.add_outbox(conn, invite_id, json.dumps(message))


def get(conn: sqlite3.Connection, invite_id: int) -> sqlite3.Row:
    """An invite that is still active."""
    row = db.get_sent_invite(conn, invite_id)
    if row is None or row["status"] != "sent":
        raise NotFound(f"No active invite #{invite_id}.")
    return row


def _check(start: dt.datetime, end: dt.datetime, rrule: str | None, show_as: str) -> None:
    if end <= start:
        raise Invalid("End must be after start.")
    if show_as not in SHOW_AS:
        raise Invalid(f"show_as must be one of {', '.join(SHOW_AS)}.")
    if rrule:
        check_rrule(rrule, start, end)


def send(
    conn: sqlite3.Connection,
    summary: str,
    start: dt.datetime,
    end: dt.datetime,
    notes: str | None = None,
    show_as: str = "busy",
    rrule: str | None = None,
) -> int:
    _check(start, end, rrule, show_as)
    with db.atomic(conn):
        iid = db.add_sent_invite(
            conn, f"{uuid.uuid4()}@assistant.invalid", summary, start.isoformat(), end.isoformat(),
            show_as, rrule or None,
        )
        _queue(conn, iid, summary, start, end, notes)
    return iid


def update(
    conn: sqlite3.Connection,
    invite_id: int,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    **changes: Any,  # summary, show_as, rrule (None or '' = a one-off), notes
) -> sqlite3.Row:
    """Change an invite, or a whole series. A new start alone keeps the length."""
    row = get(conn, invite_id)
    old_start, old_end = parse_local(row["start_at"]), parse_local(row["end_at"])
    s = start or old_start
    e = end or s + (old_end - old_start)
    summary, show_as = changes.get("summary", row["summary"]), changes.get("show_as", row["show_as"])
    rrule = changes.get("rrule", row["rrule"]) or None
    _check(s, e, rrule, show_as)
    with db.atomic(conn):
        db.bump_sent_invite(conn, invite_id, summary, s.isoformat(), e.isoformat(), show_as, rrule)
        _queue(conn, invite_id, summary, s, e, changes.get("notes"))
    return get(conn, invite_id)


def cancel(conn: sqlite3.Connection, invite_id: int) -> sqlite3.Row:
    row = get(conn, invite_id)
    with db.atomic(conn):
        db.cancel_sent_invite(conn, invite_id)
        _queue(conn, invite_id, row["summary"], parse_local(row["start_at"]),
               parse_local(row["end_at"]), method="CANCEL")
    return row


def _occurrence(row: sqlite3.Row, day: str) -> Event:
    """The occurrence on `day` by the series' own rule: mail names it by its
    original date, wherever it was moved since."""
    if not row["rrule"]:
        raise Invalid(f"Invite #{row['id']} isn't recurring; drop `occurrence`.")
    try:
        d = dt.date.fromisoformat(day.strip()[:10])
    except ValueError as exc:
        raise Invalid("The occurrence must be a date, YYYY-MM-DD.") from exc
    series = build_invite(
        row["summary"], parse_local(row["start_at"]), parse_local(row["end_at"]),
        "a@invalid", "b@invalid", row["uid"], rrule=row["rrule"],
    )
    lo = dt.datetime(d.year, d.month, d.day, tzinfo=TZ)
    for e in expand(series, lo, lo + dt.timedelta(days=1)):
        if e.start.date() == d:
            return e
    raise NotFound(f"Invite #{row['id']} has no occurrence on {d}.")


def _bump(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    db.bump_sent_invite(conn, row["id"], *(row[k] for k in ("summary", "start_at", "end_at", "show_as", "rrule")))


def _override(conn: sqlite3.Connection, invite_id: int, key: str) -> sqlite3.Row | None:
    return next((o for o in db.list_overrides(conn, "invite", invite_id) if o["occurrence"] == key), None)


def update_occurrence(
    conn: sqlite3.Connection,
    invite_id: int,
    day: str,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    summary: str | None = None,
    show_as: str | None = None,
    notes: str | None = None,
) -> Event:
    row = get(conn, invite_id)
    occ = _occurrence(row, day)
    key = occ.start.isoformat()
    was = _override(conn, invite_id, key)
    moved = was is not None and not was["cancelled"]
    now = (parse_local(was["start_at"]), parse_local(was["end_at"])) if moved else (occ.start, occ.end)
    s = start or now[0]
    e = end or s + (now[1] - now[0])
    summary = summary or (was["summary"] if moved else None) or row["summary"]
    _check(s, e, None, show_as or row["show_as"])
    with db.atomic(conn):
        _bump(conn, row)
        db.set_override(conn, "invite", invite_id, key, s.isoformat(), e.isoformat(), summary)
        _queue(conn, invite_id, summary, s, e, notes, show_as=show_as, occurrence=occ.start)
    return Event(s, e, summary, "", row["uid"], occ.start)


def cancel_occurrence(conn: sqlite3.Connection, invite_id: int, day: str) -> Event:
    row = get(conn, invite_id)
    occ = _occurrence(row, day)
    with db.atomic(conn):
        _bump(conn, row)
        db.set_override(conn, "invite", invite_id, occ.start.isoformat(), cancelled=True)
        _queue(conn, invite_id, row["summary"], occ.start, occ.end, method="CANCEL", occurrence=occ.start)
    return Event(occ.start, occ.end, row["summary"], "", row["uid"], occ.start)
