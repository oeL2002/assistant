"""Work invites from the API and the Claude tools to the mail that goes out, and
the mailbox copy the API reads."""

import asyncio
import json
import sqlite3
from email.message import EmailMessage
from pathlib import Path

import icalendar
import pytest
from test_api import READER, Api

from assistant import changes, db, invites, mail, mailer, tools
from assistant.config import Config
from assistant.errors import Conflict

CFG = Config("", None, Path(), Path(), None, "smtp", 465, "imap", "bot@example.com", "leo@work.example", "pw")
WEEKLY = {"summary": "Office", "start": "2026-11-23T08:00", "end": "2026-11-23T17:00",
          "show_as": "busy", "recurrence": "FREQ=WEEKLY;BYDAY=MO,WE"}


@pytest.fixture
def api(tmp_path):
    a = Api(tmp_path)
    with a.http:
        yield a


def _queued(conn):
    return [json.loads(r["message"]) for r in db.queued_outbox(conn)]


def _send_all(conn, monkeypatch):
    """Run the real mailer down to the SMTP call; returns (recipient, event) pairs."""
    out = []

    def smtp(_cfg, msg):
        part = next(p for p in msg.walk() if p.get_content_type() == "text/calendar")
        cal = icalendar.Calendar.from_ical(part.get_content())
        out.append((msg["To"], str(cal["method"]), cal.walk("VEVENT")[0]))

    monkeypatch.setattr(mail, "_send_sync", smtp)
    assert mailer.send_queued(conn, lambda m: mailer.deliver(CFG, m))
    return out


def test_life_of_an_invite(api, monkeypatch):
    r = api("POST", "/work-calendar/invites", WEEKLY, status=201).json()
    assert (r["id"], r["delivery"], r["recurrence"]) == (1, "queued", "FREQ=WEEKLY;BYDAY=MO,WE")
    api("PATCH", "/work-calendar/invites/1", {"show_as": "outofoffice", "start": "2026-11-23T09:00"}, status=200)
    occ = api("PATCH", "/work-calendar/invites/1/occurrences/2026-11-25", {"start": "2026-11-26T09:00"}, status=200).json()
    assert (occ["start"], occ["end"]) == ("2026-11-26T09:00:00+01:00", "2026-11-26T18:00:00+01:00")
    api("DELETE", "/work-calendar/invites/1/occurrences/2026-11-30", status=200)
    api("DELETE", "/work-calendar/invites/1", status=200)
    assert api("GET", "/work-calendar/invites").json()["total"] == 0

    sent = _send_all(api.conn, monkeypatch)
    assert {to for to, _, _ in sent} == {"leo@work.example"}
    assert [m for _, m, _ in sent] == ["REQUEST", "REQUEST", "REQUEST", "CANCEL", "CANCEL"]
    evs = [e for _, _, e in sent]
    assert len({str(e["uid"]) for e in evs}) == 1  # what makes Outlook change the same meeting
    assert [int(e["sequence"]) for e in evs] == [0, 1, 2, 3, 4]
    assert "rrule" in evs[1] and str(evs[1]["x-microsoft-cdo-intendedstatus"]) == "OOF"
    assert evs[2]["recurrence-id"].dt.isoformat() == "2026-11-25T09:00:00+01:00" and "rrule" not in evs[2]
    assert db.queued_outbox(api.conn) == [] and db.invite_delivery(api.conn, 1) == "sent"


def test_moving_an_occurrence_again_keeps_its_name(api):
    api("POST", "/work-calendar/invites", WEEKLY, status=201)
    path = "/work-calendar/invites/1/occurrences/2026-11-25"
    api("PATCH", path, {"summary": "Workshop"}, status=200)
    r = api("PATCH", path, {"start": "2026-11-26T09:00"}, status=200).json()
    assert (r["summary"], r["occurrence"]) == ("Workshop", "2026-11-25")
    assert _queued(api.conn)[-1]["summary"] == "Workshop"


@pytest.mark.parametrize("change", [
    {"to": "someone@else.example"}, {"attendee": "x"}, {"show_as": "secret"}, {"show_as": None},
    {"end": "2026-11-23T07:00"}, {"recurrence": "FREQ=SECONDLY"}, {"summary": ""},
])
def test_bad_invites_send_nothing(api, change):
    api("POST", "/work-calendar/invites", {**WEEKLY, **change}, status=400)
    assert _queued(api.conn) == [] and db.list_sent_invites(api.conn) == []


def test_text_cannot_add_mail_headers_or_recipients(api, monkeypatch):
    evil = "x\r\nBcc: evil@example.com\r\nATTENDEE:mailto:evil@example.com"
    api("POST", "/work-calendar/invites", {**WEEKLY, "summary": evil, "notes": evil}, status=201)
    seen = []
    monkeypatch.setattr(mail, "_send_sync", lambda _c, m: seen.append(m))
    ok = mailer.send_queued(api.conn, lambda m: mailer.deliver(CFG, m))
    if ok:  # sent: then to Leo alone, the text harmlessly folded in
        (m,) = seen
        assert m["Bcc"] is None and m["To"] == "leo@work.example"
        cal = icalendar.Calendar.from_ical(next(p for p in m.walk() if p.get_content_type() == "text/calendar").get_content())
        assert str(cal.walk("VEVENT")[0]["attendee"]) == "mailto:leo@work.example"
    else:  # or refused by the mail library
        assert seen == []


def test_unknown_and_cancelled_invites(api):
    api("PATCH", "/work-calendar/invites/9", {"summary": "x"}, status=404)
    api("POST", "/work-calendar/invites", {**WEEKLY, "recurrence": None}, status=201)
    api("DELETE", "/work-calendar/invites/1/occurrences/2026-11-23", status=400)  # not a series
    api("DELETE", "/work-calendar/invites/1", status=200)
    api("DELETE", "/work-calendar/invites/1", status=404)
    assert len(_queued(api.conn)) == 2


def test_retry_queues_one_mail(api):
    for _ in range(3):
        api("POST", "/work-calendar/invites", WEEKLY, key="invite-key-1", status=201)
    assert len(_queued(api.conn)) == 1


def test_undo_is_refused_and_changes_nothing(api):
    cid = api("POST", "/work-calendar/invites", WEEKLY, status=201).headers["Change-Id"]
    r = api("POST", f"/changes/{cid}/undo", status=409)
    assert "can't be undone" in r.json()["error"]["message"]
    assert len(db.list_sent_invites(api.conn)) == 1
    with pytest.raises(Conflict):
        changes.undo(api.conn, "full", cid)


def test_daily_limit_holds_for_everyone_and_leaves_no_half_invite(api):
    start, end = invites.parse_local("2026-11-23T08:00"), invites.parse_local("2026-11-23T09:00")
    for _ in range(invites.MAX_PER_DAY):
        invites.send(api.conn, "x", start, end)  # the Claude side
    api("POST", "/work-calendar/invites", WEEKLY, status=409)
    with pytest.raises(Conflict):
        invites.update(api.conn, 1, summary="y")
    assert len(db.list_sent_invites(api.conn)) == invites.MAX_PER_DAY
    assert db.get_sent_invite(api.conn, 1)["sequence"] == 0
    api.conn.execute("UPDATE outbox SET created = datetime('now', '-2 days')")
    api.conn.commit()
    api("POST", "/work-calendar/invites", WEEKLY, status=201)


def test_reader_may_not_send(api):
    api("POST", "/work-calendar/invites", WEEKLY, token=READER, status=403)


def test_claude_tools_use_the_same_queue(tmp_path):
    conn = db.connect(tmp_path / "t.db")

    class Cfg:
        mail_ready = True
        files_dir = Path("/nonexistent")

    tools.init(conn, calendar=None, cfg=Cfg())

    def run(name, **a):
        return asyncio.run(getattr(tools, name).handler(a))["content"][0]["text"]

    assert "Sending work invite #1 (free)" in run(
        "send_work_invite", summary="Lunch", start="2026-11-23T12:00", end="2026-11-23T13:00", show_as="free")
    assert "Updated invite #1 (free): Lunch Mon 23 Nov 14:00–15:00" in run(
        "update_work_invite", id=1, start="2026-11-23T14:00")
    assert "Cancelled invite #1: Lunch" in run("cancel_work_invite", id=1)
    assert "No active invite #1" in run("cancel_work_invite", id=1)
    assert [m["method"] for m in _queued(conn)] == ["REQUEST", "REQUEST", "CANCEL"]


# --- the mailer --------------------------------------------------------------


def test_mailer_keeps_order_retries_and_finally_tells_leo(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    start, end = invites.parse_local("2026-11-23T08:00"), invites.parse_local("2026-11-23T09:00")
    invites.send(conn, "first", start, end)
    invites.send(conn, "second", start, end)
    tried = []

    def down(m):
        tried.append(m["summary"])
        raise OSError

    assert not mailer.send_queued(conn, down)
    assert tried == ["first"]  # the second must wait its turn
    conn.execute("UPDATE outbox SET created = datetime('now', '-25 hours') WHERE id = 1")
    conn.commit()
    assert not mailer.send_queued(conn, down)
    assert db.invite_delivery(conn, 1) == "failed" and db.invite_delivery(conn, 2) == "queued"
    (r,) = db.pending_reminders(conn)
    assert r["deliver"] == "text" and '"first" could not be sent' in r["prompt"]
    got = []
    assert mailer.send_queued(conn, lambda m: got.append(m["summary"]))
    assert got == ["second"]


class FakeImap:
    def __init__(self, box):
        self.box = box

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        pass

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u in sorted(self.box))]
        return "OK", [(b"", self.box[int(args[0])])]


def _message(text="hello", **headers):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "A Stranger <s@example.com>", "bot@example.com", "Hi"
    for k, v in headers.items():
        del m[k]
        m[k] = v
    m.set_content(text)
    return m


def test_mailbox_copy_follows_the_mailbox(tmp_path, monkeypatch):
    box = {i: _message(f"m{i}").as_bytes() for i in range(1, 61)}
    monkeypatch.setattr(mail, "open_inbox", lambda _c: FakeImap(box))
    mailer.fetch(CFG, tmp_path)
    assert {p.stem for p in tmp_path.glob("*.eml")} == {str(i) for i in range(11, 61)}
    box[61] = _message("new").as_bytes()
    del box[60]
    mailer.fetch(CFG, tmp_path)
    have = {p.stem for p in tmp_path.glob("*.eml")}
    assert "61" in have and "60" not in have and len(have) == 50


def test_reading_mail(api):
    assert api("GET", "/mail", status=503).json()["error"]["code"] == "unavailable"
    inner = _message("see attached", Subject="Original")
    inner.add_attachment(b"%PDF-inner", maintype="application", subtype="pdf", filename="../../etc/plan.pdf")
    outer = _message("fwd", Subject="Fwd: Original", From="Leo <leo@example.com>")
    outer.add_attachment(inner)
    outer.add_attachment(b"<script>alert(1)</script>", maintype="text", subtype="html", filename="x.html")
    (api.mail / "9.eml").write_bytes(_message().as_bytes())
    (api.mail / "10.eml").write_bytes(outer.as_bytes())
    (api.mail / "11.eml").write_bytes(b"\xff\x00 not a mail at all")
    (api.mail / "fetched").touch()

    page = api("GET", "/mail", status=200).json()
    assert [m["id"] for m in page["items"]] == ["11", "10", "9"]  # by number, newest first
    m = api("GET", "/mail/10", status=200).json()
    assert m["sender"] == "Leo <leo@example.com>" and "see attached" in m["text"]
    assert [(a["index"], a["name"]) for a in m["attachments"]] == [(0, "plan.pdf"), (1, "x.html")]
    r = api("GET", "/mail/10/attachments/0", status=200)
    assert r.content == b"%PDF-inner"
    r = api("GET", "/mail/10/attachments/1", status=200)  # never served as a page
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == "attachment"
    api("GET", "/mail/10/attachments/2", status=404)
    api("GET", "/mail/11", status=200)
    api("GET", "/mail/12", status=404)
    for bad in ("..%2Fa", "x", "1.eml", "-1"):
        assert api("GET", f"/mail/{bad}").status_code in (400, 404)
    assert list(api.files.iterdir()) == []  # nothing is saved to the drive


def test_mail_from_nobody_does_not_break_the_list(api):
    evil = [
        b"", b"\n\n", b"Subject: =?utf-8?b?////?=\n\nx", b"Content-Type: multipart/mixed\n\nno boundary",
        b"Content-Type: text/plain; charset=nonsense\n\nx", b"From: \xff\xfe\nDate: never\n\nx",
        b"Content-Type: message/rfc822\n\n", b"Content-Type: text/plain\nContent-Transfer-Encoding: base64\n\n!!!",
        b"Content-Type: multipart/mixed; boundary=a\n\n--a\nContent-Type: message/rfc822\n\n--a--",
    ]
    for i, raw in enumerate(evil, 1):
        (api.mail / f"{i}.eml").write_bytes(raw)
    (api.mail / "fetched").touch()
    api("GET", "/mail?limit=50", status=200)
    for i in range(1, len(evil) + 1):
        api("GET", f"/mail/{i}", status=200)


def test_mailer_config_needs_mail_settings_but_no_bot(monkeypatch):
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_FILE", "SMTP_FROM", "INVITE_TO", "SMTP_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SystemExit):
        Config.for_mail()
    for k in ("SMTP_FROM", "INVITE_TO", "SMTP_PASSWORD"):
        monkeypatch.setenv(k, "x")
    assert Config.for_mail().invite_to == "x"


def test_atomic_rolls_back_as_a_whole(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    with pytest.raises(sqlite3.IntegrityError), db.atomic(conn):
        db.add_task(conn, "a")
        db.add_task(conn, None)
    assert db.list_tasks(conn) == []
    db.add_task(conn, "b")  # and the connection commits again afterwards
    assert len(db.list_tasks(db.open_db(tmp_path / "t.db", "x"))) == 1
