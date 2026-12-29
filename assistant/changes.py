"""Undo, from change_log: put every row one change touched back as it was."""

from __future__ import annotations

import json
import sqlite3

from . import db
from .errors import Conflict, NotFound


def undo(conn: sqlite3.Connection, actor: str, change_id: str) -> int:
    """Undo one of `actor`'s own changes; returns the number of rows restored.
    Refuses if a row has changed since, rather than overwrite the newer state.
    Call inside a transaction: it may stop halfway."""
    rows = conn.execute(
        "SELECT * FROM change_log WHERE change_id = ? AND actor = ? ORDER BY id DESC",
        (change_id, actor),
    ).fetchall()
    if not rows:
        raise NotFound("No such change.")
    if any(r["tbl"] == "sent_invites" for r in rows):
        raise Conflict("That sent an email, which can't be undone. Change or cancel the invite.")
    for r in rows:
        table = r["tbl"]
        assert table in db.AUDITED
        now = conn.execute(
            f"SELECT {db.row_json(conn, table)} FROM {table} WHERE id = ?", (r["row_id"],)
        ).fetchone()
        if (now[0] if now else None) != r["after"]:
            raise Conflict("Something has changed since, so this can't be undone.")
        try:
            if r["before"] is None:
                conn.execute(f"DELETE FROM {table} WHERE id = ?", (r["row_id"],))
            else:
                old = json.loads(r["before"])
                if r["after"] is None:
                    conn.execute(
                        f"INSERT INTO {table} ({', '.join(old)}) VALUES ({', '.join('?' * len(old))})",
                        tuple(old.values()),
                    )
                else:
                    conn.execute(
                        f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in old)} WHERE id = ?",
                        (*old.values(), r["row_id"]),
                    )
        except sqlite3.IntegrityError as exc:
            raise Conflict("Something has changed since, so this can't be undone.") from exc
    return len(rows)
