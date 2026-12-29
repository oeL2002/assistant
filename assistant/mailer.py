"""personal-mail: the one process that holds the mail password. It sends the
invites queued in the outbox and keeps a copy of the newest mail in a directory,
where the API reads it. Nobody can ask it for anything else.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import imaplib
import json
import os
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from . import db, mail
from .config import Config

KEEP = 50  # messages in the copy
_SEND_EVERY = 5
_FETCH_EVERY = 60
_GIVE_UP = dt.timedelta(hours=24)


def deliver(cfg: Config, m: dict) -> None:
    def when(key: str) -> dt.datetime | None:
        return dt.datetime.fromisoformat(m[key]).astimezone(mail.TZ) if m[key] else None

    asyncio.run(mail.send_invite(
        cfg, m["summary"], when("start"), when("end"), m["notes"], m["show_as"], uid=m["uid"],
        sequence=m["sequence"], method=m["method"], rrule=m["rrule"], recurrence_id=when("recurrence_id"),
    ))


def send_queued(conn: sqlite3.Connection, send: Callable[[dict], None]) -> bool:
    """Send what is queued, oldest first; False if the mail server is failing.
    Stops at the first failure: an update must not overtake the invite it changes.
    A crash after sending sends again, which Outlook ignores (same UID and SEQUENCE).
    """
    for r in db.queued_outbox(conn):
        message = json.loads(r["message"])
        try:
            send(message)
        except Exception as exc:  # also a message that can't be built: it must not block the rest forever
            age = dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(r["created"]).replace(tzinfo=dt.UTC)
            print(f"invite mail {r['id']}: {type(exc).__name__}", flush=True)
            if age < _GIVE_UP:
                return False
            db.finish_outbox(conn, r["id"], "failed")
            what = "cancellation of the work invite" if message["method"] == "CANCEL" else "work invite"
            db.add_reminder(
                conn, dt.datetime.now(dt.UTC).isoformat(),
                f"The {what} \"{message['summary']}\" could not be sent for a day. I gave up on it.",
                0, deliver="text",
            )
            continue
        db.finish_outbox(conn, r["id"], "sent")
        print(f"invite mail {r['id']}: sent", flush=True)
    return True


def fetch(cfg: Config, into: Path) -> None:
    """Make `into` hold the newest KEEP messages, one <uid>.eml each."""
    have = {p.stem for p in into.glob("*.eml")}
    with mail.open_inbox(cfg) as m:
        _, data = m.uid("SEARCH", None, "ALL")
        want = [u.decode() for u in data[0].split()[-KEEP:]]
        for uid in want:
            if uid in have:
                continue
            _, got = m.uid("FETCH", uid, "(BODY.PEEK[])")
            if got and isinstance(got[0], tuple):
                new = into / "new"
                new.write_bytes(got[0][1])
                new.rename(into / f"{uid}.eml")
    for uid in have - set(want):
        (into / f"{uid}.eml").unlink()
    (into / "fetched").touch()


def main() -> None:
    cfg = Config.for_mail()
    into = Path(os.environ["PERSONAL_MAIL_DIR"])
    conn = db.connect(cfg.db_path, "personal-mail")
    pause, next_send, next_fetch = _SEND_EVERY, 0.0, 0.0
    while True:
        now = time.monotonic()
        if now >= next_send:
            pause = _SEND_EVERY if send_queued(conn, lambda m: deliver(cfg, m)) else min(pause * 2, 900)
            next_send = now + pause
        if now >= next_fetch:
            try:
                fetch(cfg, into)
            except (OSError, imaplib.IMAP4.error) as exc:  # the API says how old the copy is
                print(f"fetching mail: {type(exc).__name__}", flush=True)
            next_fetch = now + _FETCH_EVERY
        time.sleep(1)
