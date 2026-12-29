"""The HTTP API end to end: real app, real database file, fake clients."""

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from assistant import db
from assistant.api.app import _AREA, create_app, router
from assistant.api.core import SCOPES, Client, Settings, load_clients

TZ = ZoneInfo("Europe/Zurich")
FULL, READER, NOBODY = "full-" + "x" * 32, "read-" + "x" * 32, "none-" + "x" * 32
SPEC = Path(__file__).parent.parent / "docs" / "openapi.json"


def _sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


class Api:
    def __init__(self, tmp_path):
        self.db_path = tmp_path / "a.db"
        self.files = tmp_path / "drive"
        self.files.mkdir()
        self.ics = tmp_path / "work.ics"
        self.mail = tmp_path / "mail"
        self.mail.mkdir()
        self.conn = db.connect(self.db_path)  # the daemon's connection, open all along
        reads = frozenset(s for s in SCOPES if s.endswith(":read"))
        self.http = TestClient(
            create_app(Settings(self.db_path, self.files, self.ics, self.mail, (
                Client("full", (_sha("older"), _sha(FULL)), frozenset(SCOPES)),
                Client("reader", (_sha(READER),), reads),
                Client("nobody", (_sha(NOBODY),), frozenset()),
            ))),
            raise_server_exceptions=False,
        )

    def __call__(self, method, path, body=None, token=FULL, key=None, status=None, **headers):
        h = {"Authorization": f"Bearer {token}"} if token else {}
        if method != "GET":
            h["Idempotency-Key"] = key or str(uuid.uuid4())
        r = self.http.request(method, "/v1" + path, json=body, headers={**h, **headers})
        if status is not None:
            assert r.status_code == status, r.text
        return r


@pytest.fixture
def api(tmp_path):
    a = Api(tmp_path)
    with a.http:  # one event loop for all requests, as in the real server
        yield a


# --- who may do what ---------------------------------------------------------

ROUTES = [(m, r.path, r.endpoint.scopes) for r in router.routes for m in r.methods]


def _concrete(path):
    path = path.removeprefix("/v1").replace("{date}", "2026-11-24").replace("{change_id}", "x")
    return re.sub(r"\{(id|index)\}", "1", path)


@pytest.mark.parametrize("method,path,scopes", ROUTES)
def test_every_route_checks_token_then_scope(api, method, path, scopes):
    path = _concrete(path)
    for token in (None, "wrong", FULL + "x", _sha(FULL)):  # the stored hash is no token
        r = api(method, path, token=token, status=401)
        assert r.json()["error"]["code"] == "unauthorized"
        assert r.headers["WWW-Authenticate"] == "Bearer" and r.headers["Cache-Control"] == "no-store"
    if scopes:
        assert api(method, path, token=NOBODY, status=403).json()["error"]["code"] == "forbidden"
    if method != "GET" and scopes:
        api(method, path, token=READER, status=403)


def test_scopes_follow_the_method():
    for method, path, scopes in ROUTES:
        assert all(s.endswith(":read" if method == "GET" else ":write") for s in scopes), path


def test_unmarked_routes_are_the_known_harmless_ones():
    assert {p for _, p, s in ROUTES if not s} == {
        "/v1/me", "/v1/openapi.json", "/v1/changes", "/v1/changes/{change_id}/undo",
    }


def test_both_tokens_work_during_a_rotation(api):
    assert api("GET", "/me", token="older").json()["client"] == "full"


def test_client_file(tmp_path):
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"a": {"token_sha256": [_sha("t")], "scopes": ["tasks:read"]}}))
    assert load_clients(f)[0].scopes == {"tasks:read"}
    for bad in ({"token_sha256": ["plaintext"], "scopes": []},
                {"token_sha256": [_sha("t")], "scopes": ["everything"]}):
        f.write_text(json.dumps({"a": bad}))
        with pytest.raises(SystemExit):
            load_clients(f)


# --- retries -----------------------------------------------------------------


def test_retry_returns_the_first_answer_and_changes_nothing(api):
    first = api("POST", "/tasks", {"title": "a"}, key="same-key-1", status=201)
    again = api("POST", "/tasks", {"title": "a"}, key="same-key-1", status=201)
    assert again.content == first.content and again.headers["Idempotent-Replay"] == "true"
    assert again.headers["Change-Id"] == first.headers["Change-Id"]
    assert api("GET", "/tasks").json()["total"] == 1
    r = api("POST", "/tasks", {"title": "b"}, key="same-key-1", status=409)
    assert r.json()["error"]["code"] == "idempotency_key_reused"


def test_failed_write_leaves_nothing_and_may_be_retried(api):
    body = {"date": "2026-11-24", "sets": [{"exercise": "Dips", "weight_kg": 0, "reps": 5}]}
    api("POST", "/gym/sets", body, key="same-key-2", status=400)
    api("POST", "/gym/exercises", {"name": "Dips"}, status=201)
    api("POST", "/gym/sets", body, key="same-key-2", status=201)


def test_key_is_required(api):
    for key in ("short", "with space in it", "x" * 129):
        api("POST", "/tasks", {"title": "a"}, key=key, status=400)
    h = {"Authorization": f"Bearer {FULL}"}
    assert api.http.post("/v1/tasks", json={"title": "a"}, headers=h).status_code == 400
    assert db.list_tasks(api.conn) == []


def test_parallel_writes_with_one_key_store_one(api):
    got = []
    ts = [
        threading.Thread(target=lambda: got.append(api("POST", "/tasks", {"title": "a"}, key="race-key-1")))
        for _ in range(12)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert {r.status_code for r in got} == {201} and len({r.content for r in got}) == 1
    assert len(db.list_tasks(api.conn)) == 1


# --- the audit log and undo --------------------------------------------------


def _tables(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id")] for t in db.AUDITED}


def _seed(api):
    api("POST", "/calendar/events", {"summary": "gym", "start": "2026-11-24T18:00",
        "end": "2026-11-24T19:00", "recurrence": "FREQ=WEEKLY;BYDAY=TU"}, status=201)
    api("PATCH", "/calendar/events/1/occurrences/2026-12-01", {"start": "2026-12-02T07:00"}, status=200)
    api("POST", "/tasks", {"title": "t", "due": "2026-12-01"}, status=201)
    api("POST", "/memories", {"text": "likes tea"}, status=201)
    api("POST", "/activity", {"kind": "Sleep", "start": "2026-11-23T23:00", "end": "2026-11-24T07:00"}, status=201)
    api("POST", "/reminders", {"at": "2199-01-01T09:00", "text": "hello"}, status=201)
    api("POST", "/topic-triggers", {"topic": "exams", "text": "dates"}, status=201)
    api("POST", "/gym/exercises", {"name": "Dips", "rep_low": 5, "rep_high": 8, "increment_kg": 2.5}, status=201)
    api("POST", "/gym/sets", {"date": "2026-11-24", "sets": [{"exercise": "dips", "weight_kg": 2.5, "reps": 5}]}, status=201)
    api("PUT", "/gym/plans/2026-11-24", {"items": [{"exercise": "Dips", "sets": 3, "reps": 5, "weight_kg": 0}]}, status=200)


WRITES = [
    ("POST", "/calendar/events", {"summary": "x", "start": "2026-11-24T18:00", "end": "2026-11-24T19:00"}),
    ("PATCH", "/calendar/events/1", {"summary": "y", "notes": "n", "recurrence": None}),
    ("DELETE", "/calendar/events/1", None),  # takes its override along
    ("PATCH", "/calendar/events/1/occurrences/2026-12-01", {"summary": "legs"}),
    ("DELETE", "/calendar/events/1/occurrences/2026-12-08", None),
    ("POST", "/tasks", {"title": "x"}),
    ("PATCH", "/tasks/1", {"status": "done", "due": None}),
    ("POST", "/memories", {"text": "x"}),
    ("DELETE", "/memories/1", None),
    ("POST", "/activity", {"kind": "x", "start": "2026-11-24T18:00", "end": "2026-11-24T19:00"}),
    ("DELETE", "/activity/1", None),
    ("POST", "/reminders", {"at": "2199-01-01T10:00", "text": "x"}),
    ("DELETE", "/reminders/1", None),
    ("POST", "/topic-triggers", {"topic": "x", "text": "x"}),
    ("DELETE", "/topic-triggers/1", None),
    ("POST", "/gym/exercises", {"name": "Squat"}),
    ("PATCH", "/gym/exercises/1", {"notes": "slow", "increment_kg": None}),
    ("PUT", "/gym/plans/2026-11-24", {"items": []}),
    ("POST", "/gym/sets", {"date": "2026-11-24", "sets": [{"exercise": "Dips", "weight_kg": 0, "reps": 1}] * 2}),
    ("PATCH", "/gym/sets/1", {"reps": 6}),
    ("DELETE", "/gym/sets/1", None),
]


def test_undo_list_covers_every_write_route():
    done = {(m, re.sub(r"/\d+(?=/|$)", "/{id}", re.sub(r"2026-\d\d-\d\d", "{date}", p))) for m, p, _ in WRITES}
    want = {(m, p.removeprefix("/v1")) for m, p, _ in ROUTES
            if m != "GET" and "undo" not in p and "invites" not in p}  # emails: see test_invites.py
    assert done == want


@pytest.mark.parametrize("method,path,body", WRITES)
def test_every_write_is_logged_and_can_be_undone_and_redone(api, method, path, body):
    _seed(api)
    before = _tables(api.conn)
    r = api(method, path, body)
    assert r.status_code < 300, r.text
    after = _tables(api.conn)
    assert after != before
    cid = r.headers["Change-Id"]
    (change,) = [c for c in api("GET", "/changes").json()["items"] if c["change_id"] == cid]
    assert change["rows"]
    undo = api("POST", f"/changes/{cid}/undo", status=200)
    assert _tables(api.conn) == before
    api("POST", f"/changes/{undo.headers['Change-Id']}/undo", status=200)  # undo the undo
    assert _tables(api.conn) == after


def test_undo_refuses_to_overwrite_newer_state(api):
    _seed(api)
    cid = api("PATCH", "/tasks/1", {"title": "second"}).headers["Change-Id"]
    db.update_task(api.conn, 1, {"title": "third"})  # the old assistant, meanwhile
    r = api("POST", f"/changes/{cid}/undo", status=409)
    assert r.json()["error"]["code"] == "conflict"
    assert api("GET", "/tasks/1").json()["title"] == "third"


def test_a_client_sees_and_undoes_only_its_own_changes(api):
    cid = api("POST", "/tasks", {"title": "mine"}).headers["Change-Id"]
    assert api("GET", "/changes", token=READER).json()["total"] == 0
    api("POST", f"/changes/{cid}/undo", token=READER, status=404)


def test_undo_needs_the_scope_the_change_needed(api):
    cid = api("POST", "/tasks", {"title": "mine"}).headers["Change-Id"]
    s = api.http.app.state.settings
    api.http.app.state.settings = Settings(
        s.db_path, s.files_dir, s.work_ics, s.mail_dir, (Client("full", (_sha(FULL),), frozenset(["memories:read"])),))
    api("POST", f"/changes/{cid}/undo", status=403)
    assert api("GET", "/changes").json()["items"][0]["rows"] == []


def test_the_old_assistant_and_gym_page_are_logged_too(api):
    db.add_task(api.conn, "from the assistant")
    page = db.open_db(api.db_path, "gym-page")
    db.save_exercise(page, "Rows", {})
    got = [tuple(r) for r in api.conn.execute("SELECT actor, tbl, action, change_id FROM change_log")]
    assert got == [("assistant", "tasks", "insert", None), ("gym-page", "exercises", "insert", None)]


def test_change_log_is_append_only(api):
    db.add_task(api.conn, "x")
    for sql in ("UPDATE change_log SET actor = 'me'", "DELETE FROM change_log"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            api.conn.execute(sql)
        api.conn.rollback()
    api.conn.execute("INSERT INTO change_log (ts, actor, tbl, row_id, action) "
                     "VALUES ('2020-01-01 00:00:00', 'a', 'tasks', 9, 'insert')")
    db.prune(api.conn)
    assert api.conn.execute("SELECT count(*) FROM change_log").fetchone()[0] == 1


def test_every_audited_table_the_api_writes_has_an_area():
    assert set(_AREA) == set(db.AUDITED)


# --- calendar ----------------------------------------------------------------


def test_series_with_one_moved_and_one_cancelled(api):
    _seed(api)
    api("DELETE", "/calendar/events/1/occurrences/2026-12-08", status=200)
    # Moving it again keeps the rename; found by its new date as well.
    api("PATCH", "/calendar/events/1/occurrences/2026-12-01", {"summary": "legs"}, status=200)
    r = api("PATCH", "/calendar/events/1/occurrences/2026-12-02", {"start": "2026-12-03T07:00"}, status=200)
    assert (r.json()["summary"], r.json()["occurrence"]) == ("legs", "2026-12-01")
    got = api("GET", "/calendar/occurrences?start=2026-11-23&days=22", status=200).json()
    assert [(o["start"], o["summary"], o["occurrence"]) for o in got["items"]] == [
        ("2026-11-24T18:00:00+01:00", "gym", "2026-11-24"),
        ("2026-12-03T07:00:00+01:00", "legs", "2026-12-01"),
    ]


def test_wall_clock_stays_across_dst_and_tz_is_honoured(api):
    api("POST", "/calendar/events", {"summary": "club", "start": "2026-10-22T18:00",
        "end": "2026-10-22T19:00", "recurrence": "FREQ=WEEKLY"}, status=201)
    got = api("GET", "/calendar/occurrences?start=2026-10-20&days=12").json()["items"]
    assert [o["start"] for o in got] == ["2026-10-22T18:00:00+02:00", "2026-10-29T18:00:00+01:00"]
    r = api("POST", "/calendar/events", {"summary": "talk", "start": "2026-05-21T10:00",
            "end": "2026-05-21T11:00", "tz": "America/Toronto"}, status=201)
    assert r.json()["start"] == "2026-05-21T16:00:00+02:00"
    got = api("GET", "/calendar/occurrences?start=2026-05-21&days=1&tz=America/Toronto").json()["items"]
    assert got[0]["start"] == "2026-05-21T10:00:00-04:00"


@pytest.mark.parametrize("rrule", [
    "FREQ=SECONDLY", "FREQ=HOURLY", "nonsense", "FREQ=DAILY;BYSECOND=1,2,3", "FREQ=DAILY;INTERVAL=0",
    "INTERVAL=2", "FREQ=WEEKLY;UNTIL=garbage",
])
def test_bad_rules_are_refused_and_the_feed_survives(api, rrule):
    body = {"summary": "x", "start": "2026-11-24T18:00", "end": "2026-11-24T19:00"}
    api("POST", "/calendar/events", {**body, "recurrence": rrule}, status=400)
    api("POST", "/calendar/events", body, status=201)
    api("PATCH", "/calendar/events/1", {"recurrence": rrule}, status=400)
    assert api("GET", "/calendar/occurrences?start=2026-11-24", status=200).json()["total"] == 1


@pytest.mark.parametrize("change", [
    {"end": "2026-11-24T17:00"}, {"start": "tomorrow"}, {"tz": "Mars/Base"}, {"tz": "../../etc/passwd"},
    {"start": "0001-01-01T00:00"}, {"start": "9999-12-31T23:59"}, {"summary": "  "}, {"summary": None},
    {"summary": "x" * 301}, {"extra": 1},
])
def test_bad_events_are_refused(api, change):
    good = {"summary": "x", "start": "2026-11-24T18:00", "end": "2026-11-24T19:00"}
    r = api("POST", "/calendar/events", {**good, **change}, status=400)
    assert r.json()["error"]["code"] == "invalid_request"


def test_ics_feed_shows_api_changes(api):
    from assistant.publish import plan_ics
    _seed(api)
    ics = plan_ics(api.conn)
    assert b"SUMMARY:gym" in ics and b"RECURRENCE-ID" in ics


def test_work_calendar(api):
    r = api("GET", "/work-calendar/occurrences", status=503)
    assert r.json()["error"]["code"] == "unavailable"
    api.ics.write_bytes(
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:w1\r\nSUMMARY:Standup\r\n"
        b"LOCATION:Room 1\r\nDTSTART:20261123T080000Z\r\nDTEND:20261123T083000Z\r\n"
        b"RRULE:FREQ=DAILY;COUNT=3\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    got = api("GET", "/work-calendar/occurrences?start=2026-11-23", status=200).json()
    assert got["total"] == 3 and not got["stale"]
    assert (got["items"][0]["start"], got["items"][0]["location"]) == ("2026-11-23T09:00:00+01:00", "Room 1")
    os.utime(api.ics, (0, 0))
    assert api("GET", "/work-calendar/occurrences").json()["stale"]


# --- the rest ----------------------------------------------------------------


def test_tasks_page_and_patch(api):
    for i in range(5):
        api("POST", "/tasks", {"title": f"t{i}", "project": "p"}, status=201)
    page = api("GET", "/tasks?limit=2").json()
    assert (len(page["items"]), page["total"], page["next_offset"]) == (2, 5, 2)
    assert api("GET", "/tasks?limit=2&offset=4").json()["next_offset"] is None
    r = api("PATCH", "/tasks/1", {"project": None, "status": "done"}, status=200).json()
    assert (r["project"], r["status"], r["title"]) == (None, "done", "t0")
    assert api("GET", "/tasks").json()["total"] == 4
    api("PATCH", "/tasks/1", {"title": None}, status=400)
    api("PATCH", "/tasks/99", {"title": "x"}, status=404)
    api("GET", "/tasks?limit=201", status=400)
    api("GET", "/tasks/x", status=400)


def test_reminders_are_never_instructions_to_the_brain(api):
    r = api("POST", "/reminders", {"at": "2199-01-01T09:00", "text": "hi"}, status=201).json()
    assert r["kind"] == "text"
    assert api.conn.execute("SELECT deliver FROM reminders").fetchone()[0] == "text"
    api("POST", "/reminders", {"at": "2020-01-01T09:00", "text": "hi"}, status=400)
    api("POST", "/reminders", {"at": "2199-01-01T09:00", "text": "hi", "kind": "agent"}, status=400)


def test_gym(api):
    _seed(api)
    api("POST", "/gym/exercises", {"name": "DIPS"}, status=409)
    api("PATCH", "/gym/exercises/1", {"rep_low": 9}, status=400)  # above the stored rep_high
    h = api("GET", "/gym/exercises/1/history", status=200).json()
    assert h["sessions"] == [{"date": "2026-11-24", "sets": [{"weight_kg": 2.5, "reps": 5}]}]
    assert "stay at 2.5 kg" in h["next_step"]
    r = api("PUT", "/gym/plans/2026-11-25", {"items": [{"exercise": "Curl", "sets": 1, "reps": 1, "weight_kg": 1}]})
    assert r.status_code == 400 and "Curl" in r.json()["error"]["message"]
    api("GET", "/gym/sets?date=2026-13-40", status=400)
    assert api("GET", "/gym/plans/2026-11-24").json()["items"][0]["exercise"] == "Dips"


def test_files_stay_inside_the_drive(api, tmp_path):
    (tmp_path / "secret.txt").write_text("secret")
    (api.files / "mail").mkdir()
    (api.files / "mail" / "a b.pdf").write_bytes(b"%PDF")
    (api.files / ".stfolder").mkdir()
    (api.files / ".stfolder" / "x").write_text("x")
    (api.files / "out.txt").symlink_to(tmp_path / "secret.txt")
    (api.files / "outdir").symlink_to(tmp_path)
    assert [f["path"] for f in api("GET", "/files").json()["items"]] == ["mail/a b.pdf"]
    r = api("GET", "/files/content?path=mail/a%20b.pdf", status=200)
    assert r.content == b"%PDF" and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("attachment")
    for bad in ("../secret.txt", "out.txt", "outdir/secret.txt", str(tmp_path / "secret.txt"), "mail",
                ".stfolder/x", "", "%00", "a" * 400, "../drive/../secret.txt"):
        r = api("GET", f"/files/content?path={bad}", status=404)
        assert b"secret" not in r.content
    with open(api.files / "big", "wb") as f:
        f.truncate(20 * 1024 * 1024 + 1)
    api("GET", "/files/content?path=big", status=413)


def test_errors_have_one_shape_and_leak_nothing(api, capfd):
    r = api("POST", "/tasks", {"title": "x", "due": "private-value"}, status=400)
    assert r.json()["error"]["details"] == [
        {"field": "body.due", "problem": r.json()["error"]["details"][0]["problem"]}]
    assert "private-value" not in r.text
    assert api("GET", "/nope", status=404).json()["error"]["code"] == "not_found"
    assert api("PUT", "/tasks", {}, status=405).json()["error"]["code"] == "method_not_allowed"
    api("POST", "/tasks", {"title": "x" * 70000}, status=413)
    api("GET", "/files/content?path=private-name", status=404)
    out, err = capfd.readouterr()
    assert "404 GET /v1/files/content full" in out
    assert "private" not in out + err and FULL not in out + err


def test_locked_database_answers_503(api, monkeypatch):
    def locked(*_a):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(db.Connection, "begin", locked)
    assert api("POST", "/tasks", {"title": "x"}, status=503).json()["error"]["code"] == "unavailable"


def test_reads_cannot_write(api, monkeypatch):
    monkeypatch.setattr(db, "list_tasks", lambda c, _s: db.add_task(c, "sneaky"))
    api("GET", "/tasks", status=503)
    monkeypatch.undo()
    assert db.list_tasks(api.conn) == []


# --- the contract ------------------------------------------------------------


def test_published_description_is_current(api):
    """Compared by content that matters to a client, not byte for byte: a new
    FastAPI may word the rest differently."""
    def gist(d):
        ops = {
            (p, m): (o["operationId"], o["x-required-scopes"], {x["name"] for x in o.get("parameters", [])})
            for p, ms in d["paths"].items() for m, o in ms.items()
        }
        fields = {n: (set(s.get("properties", {})), set(s.get("required", [])))
                  for n, s in d["components"]["schemas"].items()}
        return ops, fields
    live = api("GET", "/openapi.json", token=NOBODY, status=200).json()
    assert gist(live) == gist(json.loads(SPEC.read_text())), "run: personal-api openapi > docs/openapi.json"


def test_api_needs_no_ai_provider():
    code = (
        "import sys, assistant.api.__main__\n"
        "bad = [m for m in sys.modules if m.split('.')[0] in ('claude_agent_sdk', 'anthropic', 'openai')"
        " or m in ('assistant.brain', 'assistant.tools', 'assistant.telegram', 'assistant.mailer')]\n"
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_old_database_is_migrated_and_old_rows_kept(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE reminders (id INTEGER PRIMARY KEY, created TEXT NOT NULL DEFAULT (datetime('now')),"
        " fire_at TEXT NOT NULL, prompt TEXT NOT NULL, chat_id INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO reminders (fire_at, prompt, chat_id) VALUES ('2999-01-01T00:00:00+00:00', 'p', 1);")
    old.close()
    (r,) = db.pending_reminders(db.connect(path))
    assert (r["prompt"], r["deliver"]) == ("p", "agent")


def test_now_is_local(api):
    now = dt.datetime.fromisoformat(api("GET", "/me").json()["now"])
    assert now.utcoffset() == dt.datetime.now(TZ).utcoffset()
