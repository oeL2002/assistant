"""The plan calendar: blocks, recurring series, and changes to one occurrence.
Domain logic only; the Claude tools and the HTTP API both call it."""

from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import icalendar

from . import db
from .calendar import TZ, Event, expand, parse_local
from .errors import Invalid, NotFound
from .publish import plan_ics, plan_id, render_plan_ics

_BAD_TIME = "Couldn't read those times — use ISO like 2026-11-03T09:00 and a valid tz."
_BAD_RRULE = "Couldn't read that recurrence — use an RRULE like FREQ=WEEKLY;BYDAY=TU."


def parse_time(s: str, tz: str | None = None) -> dt.datetime:
    """parse_local, but a naive time can be read in another zone (travel)."""
    try:
        zone = ZoneInfo(tz) if tz else TZ
        parsed = dt.datetime.fromisoformat(s.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        parsed = parsed.astimezone(TZ)
    except (ValueError, KeyError, OSError, OverflowError) as exc:
        raise Invalid(_BAD_TIME) from exc
    if not 1970 <= parsed.year <= 2200:
        raise Invalid(_BAD_TIME)
    return parsed


def span(start: str, end: str, tz: str | None = None) -> tuple[dt.datetime, dt.datetime]:
    s, e = parse_time(start, tz), parse_time(end, tz)
    if e <= s:
        raise Invalid("End must be after start.")
    return s, e


def check_rrule(rrule: str, start: dt.datetime, end: dt.datetime) -> None:
    """Refuse a rule that can't be expanded: one bad row would break the whole
    feed. Nothing finer than daily: FREQ=SECONDLY would expand to millions."""
    try:
        rule = icalendar.vRecur.from_ical(rrule)
        freq = str(rule["FREQ"][0]).upper()
        if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
            raise ValueError(freq)
        if {str(k).upper() for k in rule} & {"BYHOUR", "BYMINUTE", "BYSECOND"}:
            raise ValueError("finer than daily")
        if any(int(i) < 1 for i in rule.get("INTERVAL", [1])):
            raise ValueError("interval")
        row = {
            "id": 0, "summary": "", "notes": None, "rrule": rrule,
            "start_at": start.isoformat(), "end_at": end.isoformat(),
        }
        expand(render_plan_ics([row]), start, start + dt.timedelta(days=1))
    except Exception as exc:  # the two calendar libraries raise many kinds
        raise Invalid(_BAD_RRULE) from exc


def between(conn: sqlite3.Connection, start: dt.datetime, end: dt.datetime) -> list[Event]:
    """Blocks in a window, with series expanded and single changes applied."""
    return expand(plan_ics(conn), start, end)


def find_occurrence(conn: sqlite3.Connection, event_id: int, day: str) -> Event | None:
    """The occurrence of series `event_id` on `day` (YYYY-MM-DD), matched by its
    original date first and its current date second."""
    try:
        d = dt.date.fromisoformat(day.strip()[:10])
        lo = dt.datetime(d.year, d.month, d.day, tzinfo=TZ) - dt.timedelta(days=7)
    except (ValueError, OverflowError) as exc:
        raise Invalid("The occurrence must be a date, YYYY-MM-DD.") from exc
    own = [e for e in between(conn, lo, lo + dt.timedelta(days=15)) if plan_id(e.uid) == event_id]
    for e in own:
        if e.occurrence is not None and e.occurrence.date() == d:
            return e
    for e in own:
        if e.start.date() == d:
            return e
    return None


def get(conn: sqlite3.Connection, event_id: int) -> sqlite3.Row:
    row = db.get_event(conn, event_id)
    if row is None:
        raise NotFound(f"No block #{event_id}.")
    return row


def schedule(
    conn: sqlite3.Connection,
    summary: str,
    start: dt.datetime,
    end: dt.datetime,
    notes: str | None = None,
    rrule: str | None = None,
) -> int:
    if rrule:
        check_rrule(rrule, start, end)
    return db.add_event(conn, summary, start.isoformat(), end.isoformat(), notes, rrule or None)


def _moved(
    old: tuple[dt.datetime, dt.datetime], start: dt.datetime | None, end: dt.datetime | None
) -> tuple[dt.datetime, dt.datetime]:
    """New start and end. Only a new start: the block keeps its length."""
    s = start or old[0]
    e = end or (s + (old[1] - old[0]))
    if e <= s:
        raise Invalid("End must be after start.")
    return s, e


def update(
    conn: sqlite3.Connection,
    event_id: int,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    **changes: Any,  # summary, notes, rrule (None or '' = a one-off)
) -> tuple[dt.datetime, dt.datetime]:
    """Change a block, or a whole series. Returns its new start and end."""
    row = get(conn, event_id)
    s, e = _moved((parse_local(row["start_at"]), parse_local(row["end_at"])), start, end)
    rrule = changes.get("rrule", row["rrule"]) or None
    if rrule and ("rrule" in changes or start or end):
        check_rrule(rrule, s, e)
    if "rrule" in changes:
        changes["rrule"] = rrule
    db.update_event(conn, event_id, {**changes, "start_at": s.isoformat(), "end_at": e.isoformat()})
    return s, e


def _occurrence(conn: sqlite3.Connection, event_id: int, day: str) -> Event:
    if not get(conn, event_id)["rrule"]:
        raise Invalid(f"#{event_id} isn't recurring; drop `occurrence` to change it.")
    occ = find_occurrence(conn, event_id, day)
    if occ is None or occ.occurrence is None:
        raise NotFound(f"#{event_id} has no occurrence on {day}.")
    return occ


def update_occurrence(
    conn: sqlite3.Connection,
    event_id: int,
    day: str,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    summary: str | None = None,
) -> Event:
    """Move or rename one occurrence. Returns it as it is now."""
    occ = _occurrence(conn, event_id, day)
    s, e = _moved((occ.start, occ.end), start, end)
    key = occ.occurrence.isoformat()
    if summary is None:  # moving it again must not undo an earlier rename
        same = [o for o in db.list_overrides(conn, "plan", event_id) if o["occurrence"] == key]
        summary = same[0]["summary"] if same else None
    db.set_override(conn, "plan", event_id, key, s.isoformat(), e.isoformat(), summary)
    return Event(s, e, summary or occ.summary, "", occ.uid, occ.occurrence)


def cancel_occurrence(conn: sqlite3.Connection, event_id: int, day: str) -> Event:
    occ = _occurrence(conn, event_id, day)
    db.set_override(conn, "plan", event_id, occ.occurrence.isoformat(), cancelled=True)
    return occ
