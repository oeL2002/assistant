"""What every API request goes through, in this order: who is it (401), may it do
this (403), then its database connection. For a write that is one transaction
covering the retry check, the change, its audit rows and the stored answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from .. import db
from ..errors import DomainError

MAX_BODY = 64 * 1024
_KEY = re.compile(r"[\x21-\x7e]{8,128}")
_STATUS = {"invalid_request": 400, "not_found": 404, "conflict": 409}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        self.status, self.code, self.message, self.details = status, code, message, details


@dataclass(frozen=True)
class Client:
    name: str
    token_sha256: tuple[str, ...]  # two while a token is being replaced
    scopes: frozenset[str]


@dataclass(frozen=True)
class Settings:
    db_path: Path
    files_dir: Path
    work_ics: Path | None  # the work calendar, fetched by a separate job
    mail_dir: Path | None  # the newest mail, fetched by mailer.py
    clients: tuple[Client, ...]


def load_clients(path: Path) -> tuple[Client, ...]:
    """{"<name>": {"token_sha256": ["<hex>"], "scopes": ["tasks:read"]}}. Hashes
    only: a random 256-bit token can't be found from its hash."""
    out = []
    for name, c in json.loads(path.read_text()).items():
        if any(not re.fullmatch(r"[0-9a-f]{64}", h) for h in c["token_sha256"]):
            raise SystemExit(f"client {name}: token_sha256 must be hex SHA-256")
        unknown = set(c["scopes"]) - set(SCOPES)
        if unknown:
            raise SystemExit(f"client {name}: unknown scopes {sorted(unknown)}")
        out.append(Client(name, tuple(c["token_sha256"]), frozenset(c["scopes"])))
    return tuple(out)


SCOPES = {
    "calendar:read": "Read the plan calendar",
    "calendar:write": "Change the plan calendar",
    "work_calendar:read": "Read the work calendar and the invites sent to it",
    "invites:write": "Send, change and cancel invites to the work calendar: emails to Leo",
    "mail:read": "Read the assistant's own mailbox",
    "tasks:read": "Read tasks",
    "tasks:write": "Add and change tasks",
    "memories:read": "Read what is remembered about Leo",
    "memories:write": "Add and delete memories",
    "activity:read": "Read the activity log",
    "activity:write": "Add and delete activity entries",
    "reminders:read": "Read reminders and topic triggers",
    "reminders:write": "Set and cancel reminders and topic triggers",
    "gym:read": "Read exercises, workout plans and logged sets",
    "gym:write": "Change exercises, workout plans and logged sets",
    "files:read": "List and read files on the shared drive",
}


def _authenticate(request: Request) -> Client:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    digest = hashlib.sha256(token.strip().encode("utf-8", "surrogateescape")).hexdigest()
    if scheme.lower() == "bearer":
        for client in request.app.state.settings.clients:
            if any([hmac.compare_digest(digest, h) for h in client.token_sha256]):
                return client
    raise ApiError(401, "unauthorized", "Missing or wrong token.")


def needs(*scopes: str) -> Callable:
    """Marks an endpoint with the scopes a client must have, all of them."""
    assert set(scopes) <= set(SCOPES)

    def mark(fn: Callable) -> Callable:
        fn.scopes = scopes
        return fn

    return mark


def conn(request: Request) -> db.Connection:
    return request.state.conn


def _open(path: Path, actor: str, readonly: bool) -> db.Connection:
    c = db.open_db(path, actor)
    if readonly:
        c.execute("PRAGMA query_only=ON")
    return c


class Route(APIRoute):
    def get_route_handler(self) -> Callable:
        inner = super().get_route_handler()
        scopes = self.endpoint.scopes  # AttributeError at startup if one is unmarked
        write = self.methods != {"GET"}

        async def handle(request: Request) -> Response:
            client = request.state.client = _authenticate(request)
            missing = sorted(set(scopes) - client.scopes)
            if missing:
                raise ApiError(403, "forbidden", f"This token lacks: {', '.join(missing)}.")
            path = request.app.state.settings.db_path
            if write:
                return await _write(request, client, path, inner)
            c = request.state.conn = await run_in_threadpool(_open, path, client.name, True)
            try:
                return await inner(request)
            finally:
                c.close()

        return handle


async def _write(request: Request, client: Client, path: Path, inner: Callable) -> Response:
    key = request.headers.get("idempotency-key", "")
    if not _KEY.fullmatch(key):
        raise ApiError(
            400, "invalid_request",
            "Writes need an Idempotency-Key header: 8 to 128 printable characters, "
            "new for each change, the same when retrying it.",
        )
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        raise ApiError(413, "too_large", f"The body may have {MAX_BODY} bytes.")
    body = await request.body()
    what = "\n".join((request.method, request.url.path, request.url.query)).encode() + b"\n" + body
    digest = hashlib.sha256(what).hexdigest()

    # One write at a time in this process. Waiting here costs nothing; waiting for
    # SQLite's lock costs a thread, and the one holding it needs a thread too.
    async with request.app.state.write_lock:
        c = request.state.conn = await run_in_threadpool(_open, path, client.name, False)
        ok = False
        try:
            change_id = str(uuid.uuid4())
            await run_in_threadpool(c.begin, change_id)
            seen = c.execute(
                "SELECT * FROM idempotency WHERE client = ? AND key = ?", (client.name, key)
            ).fetchone()
            if seen:
                if seen["request"] != digest:
                    raise ApiError(
                        409, "idempotency_key_reused",
                        "This Idempotency-Key was used for a different request.",
                    )
                return Response(
                    seen["body"], seen["status"], media_type="application/json",
                    headers={"Change-Id": seen["change_id"], "Idempotent-Replay": "true"},
                )
            response = await inner(request)
            c.execute(
                "INSERT INTO idempotency (client, key, request, status, body, change_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (client.name, key, digest, response.status_code, response.body, change_id),
            )
            response.headers["Change-Id"] = change_id
            ok = True
            return response
        finally:
            await run_in_threadpool(c.finish, ok)
            await run_in_threadpool(db.prune, c)
            c.close()


def _error(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    error = {"code": code, "message": message}
    if details:
        error["details"] = details
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": error}, status, headers)


def install(app: FastAPI, settings: Settings) -> None:
    app.state.settings = settings
    app.state.write_lock = asyncio.Lock()

    @app.exception_handler(ApiError)
    async def _(_r: Request, e: ApiError) -> Response:
        return _error(e.status, e.code, e.message, e.details)

    @app.exception_handler(DomainError)
    async def _(_r: Request, e: DomainError) -> Response:
        return _error(_STATUS[e.code], e.code, str(e))

    @app.exception_handler(RequestValidationError)
    async def _(_r: Request, e: RequestValidationError) -> Response:
        # Where and why, not the value: it may be private and end up in a log.
        details = [
            {"field": ".".join(str(x) for x in err["loc"]), "problem": err["msg"]}
            for err in e.errors()
        ]
        return _error(400, "invalid_request", "The request doesn't match the schema.", details)

    @app.exception_handler(HTTPException)
    async def _(_r: Request, e: HTTPException) -> Response:
        code = {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "invalid_request")
        return _error(e.status_code, code, str(e.detail))

    @app.exception_handler(sqlite3.OperationalError)
    async def _(_r: Request, e: sqlite3.OperationalError) -> Response:
        print(f"database: {e}", flush=True)
        return _error(503, "unavailable", "The database is busy. Try again.")

    @app.exception_handler(Exception)
    async def _(_r: Request, e: Exception) -> Response:
        return _error(500, "internal", "Something went wrong.")

    @app.middleware("http")
    async def _(request: Request, call_next: Callable) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        client = getattr(request.state, "client", None)
        route = request.scope.get("route")
        # The route's pattern, never the real path or query: those can be private.
        print(
            f"{response.status_code} {request.method} {getattr(route, 'path', '-')} "
            f"{client.name if client else '-'}",
            flush=True,
        )
        return response
