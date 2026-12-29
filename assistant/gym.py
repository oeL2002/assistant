"""Gym: what the page shows and what the assistant reasons over.

Progression is double progression, per exercise: keep the weight until every
set of a session reaches rep_high, then add increment_kg and drop back to
rep_low. `next_step` applies that rule to the last session so the agent's
suggestion starts from a fact, not a guess.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import uuid
from typing import Any

from . import db
from .errors import Conflict, Invalid, NotFound

# A plan block counts as a gym session if its summary says so.
_GYM = re.compile(r"\b(gym|workout|training)\b", re.IGNORECASE)


def is_gym(summary: str) -> bool:
    return bool(_GYM.search(summary))


def parse_day(s: str) -> str:
    try:
        return dt.date.fromisoformat(s).isoformat()
    except ValueError as exc:
        raise Invalid("Date must be YYYY-MM-DD.") from exc


def _check_set(weight: float | None, reps: int | None, label: str = "") -> None:
    """Same bounds the gym page enforces (publish._add_set)."""
    if (weight is not None and not -500 <= weight <= 1000) or (
        reps is not None and not 1 <= reps <= 1000
    ):
        raise Invalid(f"Out of range: {label}weight -500 to 1000 kg, reps 1 to 1000.")


def _check_range(low: int | None, high: int | None) -> None:
    if low is not None and high is not None and low > high:
        raise Invalid("rep_low must not be above rep_high.")


def _with_ids(conn: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """items with exercise_id added from their `exercise` name; all or nothing."""
    found = [(it, db.get_exercise(conn, it["exercise"])) for it in items]
    unknown = [it["exercise"] for it, ex in found if ex is None]
    if unknown:
        raise Invalid(f"Unknown exercises: {', '.join(unknown)}. Add them first. Nothing saved.")
    return [{**it, "exercise_id": ex["id"]} for it, ex in found]


def save_exercise(conn: sqlite3.Connection, name: str, fields: dict[str, Any]) -> int:
    """Add an exercise or change the one with this name; None leaves a field alone."""
    row = db.get_exercise(conn, name)
    given = {k: v for k, v in fields.items() if v is not None}
    now = {**(dict(row) if row else {}), **given}
    _check_range(now.get("rep_low"), now.get("rep_high"))
    try:
        return db.save_exercise(conn, name, fields)
    except sqlite3.IntegrityError as exc:
        raise Conflict(f"There is already an exercise called {fields.get('name')}.") from exc


def update_exercise(conn: sqlite3.Connection, ex_id: int, fields: dict[str, Any]) -> None:
    """Change an exercise by id; None clears a field."""
    row = conn.execute("SELECT * FROM exercises WHERE id = ?", (ex_id,)).fetchone()
    if row is None:
        raise NotFound(f"No exercise #{ex_id}.")
    now = {**dict(row), **fields}
    _check_range(now["rep_low"], now["rep_high"])
    try:
        db.update_exercise(conn, ex_id, fields)
    except sqlite3.IntegrityError as exc:
        raise Conflict(f"There is already an exercise called {fields.get('name')}.") from exc


def plan_workout(conn: sqlite3.Connection, date: str, items: list[dict]) -> None:
    """Replace the plan for a day. items: exercise, sets, reps, weight_kg, note."""
    db.set_plan(conn, parse_day(date), _with_ids(conn, items))


def sets_on(conn: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT s.id, s.date, s.exercise_id, s.weight_kg, s.reps, e.name FROM workout_sets s "
        "JOIN exercises e ON e.id = s.exercise_id WHERE s.date = ? ORDER BY s.id",
        (day,),
    ).fetchall()


def log_sets(conn: sqlite3.Connection, date: str, sets: list[dict], source: str) -> list[int]:
    """Store sets in the order done, all or none. sets: exercise, weight_kg, reps."""
    day = parse_day(date)
    rows = _with_ids(conn, sets)
    for s in rows:
        _check_set(float(s["weight_kg"]), int(s["reps"]), f"{s['exercise']}: ")
    return [
        db.add_set(
            conn, f"{source}-{uuid.uuid4()}", day, s["exercise_id"], float(s["weight_kg"]), int(s["reps"])
        )["id"]
        for s in rows
    ]


def update_set(conn: sqlite3.Connection, set_id: int, args: dict[str, Any]) -> str:
    """Correct one set (weight_kg, reps, exercise, date); returns its day."""
    fields: dict[str, Any] = {}
    if args.get("weight_kg") is not None:
        fields["weight_kg"] = float(args["weight_kg"])
    if args.get("reps") is not None:
        fields["reps"] = int(args["reps"])
    _check_set(fields.get("weight_kg"), fields.get("reps"))
    if args.get("exercise"):
        ex = db.get_exercise(conn, args["exercise"])
        if ex is None:
            raise Invalid(f"Unknown exercise: {args['exercise']}. Nothing changed.")
        fields["exercise_id"] = ex["id"]
    if args.get("date"):
        fields["date"] = parse_day(args["date"])
    if not db.update_set(conn, set_id, fields):
        raise NotFound(f"No set #{set_id}.")
    return conn.execute("SELECT date FROM workout_sets WHERE id = ?", (set_id,)).fetchone()["date"]


def _fmt(w: float) -> str:
    return f"{w:g}"


def _range(ex: sqlite3.Row) -> str:
    if ex["rep_low"] is None or ex["rep_high"] is None:
        return "no rep range set"
    step = f", +{_fmt(ex['increment_kg'])} kg" if ex["increment_kg"] else ", no weight step set"
    return f"{ex['rep_low']}–{ex['rep_high']} reps{step}"


def next_step(ex: sqlite3.Row, last: list[tuple[float, int]]) -> str:
    """The double-progression suggestion from the last session's sets, or what
    the coach must decide first."""
    if ex["rep_low"] is None or ex["rep_high"] is None or not ex["increment_kg"]:
        return "set a rep range and weight step first (save_exercise)"
    if not last:
        return f"no history: pick a weight for {ex['rep_low']}–{ex['rep_high']} reps"
    top = max(w for w, _ in last)
    at_top = [r for w, r in last if w == top]
    if all(r >= ex["rep_high"] for r in at_top):
        return (
            f"all sets reached {ex['rep_high']}: go to {_fmt(top + ex['increment_kg'])} kg "
            f"for {ex['rep_low']} reps"
        )
    return f"stay at {_fmt(top)} kg and add reps (aim {min(at_top) + 1}+ on the weakest set)"


def history_text(conn: sqlite3.Connection, names: list[str] | None = None, limit: int = 4) -> str:
    rows = [db.get_exercise(conn, n) for n in names] if names else db.list_exercises(conn, True)
    unknown = [n for n, r in zip(names or [], rows, strict=False) if r is None]
    out = []
    for ex in (r for r in rows if r is not None):
        sess = db.sessions(conn, ex["id"], limit=limit)
        head = f"{ex['name']} ({_range(ex)})"
        if ex["notes"]:
            head += f" — {ex['notes']}"
        lines = [head]
        for d, sets in sess:
            day = dt.date.fromisoformat(d)
            lines.append(f"  {day:%a %d %b}: " + ", ".join(f"{_fmt(w)}×{r}" for w, r in sets))
        lines.append("  → " + next_step(ex, sess[0][1] if sess else []))
        out.append("\n".join(lines))
    if unknown:
        out.append("Unknown exercises: " + ", ".join(unknown))
    return "\n\n".join(out) if out else "No exercises yet."


def state(conn: sqlite3.Connection, date: str) -> dict:
    """Everything the gym page needs for one day, as plain JSON."""
    exercises = db.list_exercises(conn)
    return {
        "date": date,
        "exercises": [
            {
                "id": e["id"],
                "name": e["name"],
                "active": bool(e["active"]),
                "rep_low": e["rep_low"],
                "rep_high": e["rep_high"],
                "notes": e["notes"],
            }
            for e in exercises
        ],
        "plan": [
            {
                "exercise_id": p["exercise_id"],
                "sets": p["sets"],
                "reps": p["reps"],
                "weight_kg": p["weight_kg"],
                "note": p["note"],
            }
            for p in db.get_plan(conn, date)
        ],
        "sets": [
            {
                "id": s["id"],
                "client_id": s["client_id"],
                "exercise_id": s["exercise_id"],
                "weight_kg": s["weight_kg"],
                "reps": s["reps"],
            }
            for s in db.sets_on(conn, date)
        ],
        "last": {
            str(e["id"]): {"date": sess[0][0], "sets": sess[0][1]}
            for e in exercises
            if (sess := db.sessions(conn, e["id"], before=date, limit=1))
        },
    }

