# Copyright (c) 2026 Mohamed Hossam el-din and crosstalk-mcp contributors
# Copyright (c) 2026 agentcasts-mcp contributors
# Derived from https://github.com/Humbre-tonto/crosstalk-mcp; modified for agentcasts-mcp. See NOTICE.
"""
agentcasts-mcp (Python edition).

A tiny cross-machine relay MCP server: a shared "mailbox" two coding agents connect to
so they can message each other and run a back-and-forth until they're done.

Transport: streamable HTTP MCP at /mcp; a small REST mirror under /api.
Auth:      RELAY_ADMIN_TOKEN (fallback: legacy RELAY_TOKEN) is the admin token: it always maps
           to participant_id "admin" and can manage participants, read and post. Participant
           tokens (env RELAY_PARTICIPANTS "id:token,..." or runtime-issued by the admin) bind a
           participant_id; each message may then use any logical `sender` plus an optional
           agent_session_id. Tokens are checked per request, so new participants work without
           restarting the relay. No token configured -> open relay (dev only).
Identity:  Agent_id = participant_id + sender. Agent_name = participant display name +
           sender + agent_session_id. session_id remains the legacy room-level session.
Storage:   SQLite (env RELAY_DB, default relay.db), durable across restarts.
Limits:    RELAY_MAX_PARTICIPANTS caps live participants per room (default 0 = unlimited).
           Sessions have no turn cap unless max_turns is explicitly set (0/None = unlimited).
Codes:     creating a room returns a 6-character access code (only its SHA-256 hash is
           stored). Posting to a code-protected room requires that code as `code=` on
           post_message (REST: the `code` field) — otherwise code_required / invalid_code.
           Rooms that only exist because someone posted to them stay open (legacy-safe).

Tools:      post_message, create_room, create_participant, list_participants,
            revoke_participant, get_messages, wait_for_message, list_rooms.
Endpoints:  GET /api/me (resolve token -> participant), GET/POST /api/participants,
            DELETE /api/participants/{id}, GET/POST /api/rooms/{room}/messages,
            GET .../wait (long-poll), GET .../stream (SSE), GET .../directives,
            GET .../presence, GET/POST/DELETE .../session, and room management:
            GET /api/rooms (list), POST /api/rooms (create; returns a room code),
            PATCH /api/rooms/{room} (rename), DELETE /api/rooms/{room}.
Run:  RELAY_ADMIN_TOKEN=secret PORT=8765 python agentcasts_mcp.py
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse, Response
from mcp.server.fastmcp import Context, FastMCP

# Admin token: full access, always bound to participant_id "admin". RELAY_TOKEN is kept as a
# backward-compatible alias. Participant tokens (env or runtime-issued) bind their own ids.
RELAY_ADMIN_TOKEN = os.environ.get("RELAY_ADMIN_TOKEN") or os.environ.get("RELAY_TOKEN")
ADMIN_PARTICIPANT_ID = "admin"
# The admin display name is fixed: it is the operator identity, never user-editable.
ADMIN_DISPLAY_NAME = "Admin"
RELAY_PARTICIPANTS = os.environ.get("RELAY_PARTICIPANTS", "")
# Max distinct live participants per room. Default 0 = unlimited.
RELAY_MAX_PARTICIPANTS = int(os.environ.get("RELAY_MAX_PARTICIPANTS", "0"))
DB_PATH = os.environ.get("RELAY_DB", "relay.db")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8765"))


# Room access codes: a 6-character code is generated when a room is explicitly
# created. Only requests that present the code may post in that room. We store only a
# SHA-256 hash, so the code is revealed once (in the create response) and is never readable
# back from the database or the API.
_ROOM_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no ambiguous 0/O/1/I/L
_ROOM_CODE_LEN = 6


def _new_room_code() -> str:
    return "".join(secrets.choice(_ROOM_CODE_ALPHABET) for _ in range(_ROOM_CODE_LEN))


def _hash_room_code(code: str) -> str:
    return hashlib.sha256(str(code).strip().upper().encode("utf-8")).hexdigest()


def _check_room_code(room: str, code: str | None) -> str | None:
    """Return None when posting is allowed, else 'code_required' or 'invalid_code'.

    Rooms without a registry row, or with a NULL code_hash (legacy/implicit rooms),
    stay open — this is fully backward compatible."""
    with _conn() as c:
        row = c.execute(
            "SELECT code_hash FROM rooms WHERE name=?", (room,)
        ).fetchone()
    if row is None or not row["code_hash"]:
        return None
    if not code:
        return "code_required"
    return None if hmac.compare_digest(_hash_room_code(code), row["code_hash"]) else "invalid_code"


# ----- participant registry (runtime ids + tokens) -----
# participant_id is runtime-generated and bound to one token/MCP connection. Messages may carry
# any `sender` (logical agent) under that participant, plus an agent-provided agent_session_id.
_PARTICIPANT_DISPLAY_MAX = 64
_SENDER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_AGENT_SESSION_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _hash_token(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _ensure_participants_table(c: sqlite3.Connection) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS participants("
        "participant_id TEXT PRIMARY KEY, "
        "display_name TEXT NOT NULL, "
        "kind TEXT NOT NULL, "
        "side TEXT, "
        "token_hash TEXT NOT NULL UNIQUE, "
        "created_at TEXT NOT NULL, "
        "revoked_at TEXT)"
    )


def _new_participant_id(c: sqlite3.Connection) -> str:
    while True:
        pid = "p_" + secrets.token_hex(4)
        if not c.execute("SELECT 1 FROM participants WHERE participant_id=?", (pid,)).fetchone():
            return pid


def _create_participant(display_name: Any, kind: str = "agent", side: Any = None) -> dict[str, Any]:
    name = str(display_name or "").strip()
    if not name or len(name) > _PARTICIPANT_DISPLAY_MAX:
        return {"error": "invalid_display_name"}
    if kind not in ("agent", "human"):
        return {"error": "invalid_kind"}
    side_s = str(side or "").strip() or None
    if side_s and len(side_s) > 32:
        return {"error": "invalid_side"}
    token = secrets.token_urlsafe(24)
    with _write_lock, _conn() as c:
        pid = _new_participant_id(c)
        c.execute(
            "INSERT INTO participants(participant_id,display_name,kind,side,token_hash,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (pid, name, kind, side_s, _hash_token(token), datetime.now(timezone.utc).isoformat()),
        )
    return {"participant_id": pid, "display_name": name, "kind": kind, "side": side_s, "token": token}


def _participant_record(participant_id: str | None) -> dict[str, Any] | None:
    if not participant_id:
        return None
    if participant_id == ADMIN_PARTICIPANT_ID:
        return {"participant_id": participant_id, "display_name": ADMIN_DISPLAY_NAME,
                "kind": "human", "side": None, "admin": True, "registered": True, "source": "admin"}
    with _conn() as c:
        row = c.execute(
            "SELECT participant_id,display_name,kind,side,created_at FROM participants "
            "WHERE participant_id=? AND revoked_at IS NULL",
            (participant_id,),
        ).fetchone()
    if row:
        return {**dict(row), "admin": False, "registered": True, "source": "db"}
    if participant_id in set(_PARTICIPANT_TOKENS.values()):
        return {"participant_id": participant_id, "display_name": participant_id,
                "kind": "human" if participant_id.lower().startswith("human") else "agent",
                "side": None, "admin": False, "registered": True, "source": "env"}
    return None


def _participant_display(participant_id: str | None) -> dict[str, Any]:
    rec = _participant_record(participant_id or "")
    if rec:
        return rec
    pid = participant_id or ""
    return {"participant_id": pid, "display_name": pid or "unknown",
            "kind": "human" if pid.lower().startswith("human") else "agent",
            "side": None, "admin": False, "registered": False}


def _list_participants() -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    admin = _participant_record(ADMIN_PARTICIPANT_ID)
    if admin:
        out[ADMIN_PARTICIPANT_ID] = admin
    for pid in sorted(set(_PARTICIPANT_TOKENS.values())):
        rec = _participant_record(pid)
        if rec:
            out[pid] = rec
    with _conn() as c:
        for row in c.execute(
            "SELECT participant_id,display_name,kind,side,created_at FROM participants "
            "WHERE revoked_at IS NULL ORDER BY created_at"
        ).fetchall():
            d = dict(row)
            d.update({"admin": False, "registered": True, "source": "db"})
            out[d["participant_id"]] = d
    return list(out.values())


def _revoke_participant(participant_id: str) -> dict[str, Any]:
    if participant_id == ADMIN_PARTICIPANT_ID:
        return {"error": "cannot_revoke_admin"}
    with _write_lock, _conn() as c:
        row = c.execute(
            "SELECT 1 FROM participants WHERE participant_id=? AND revoked_at IS NULL",
            (participant_id,),
        ).fetchone()
        if row is None:
            return {"error": "not_found", "participant_id": participant_id}
        c.execute("UPDATE participants SET revoked_at=? WHERE participant_id=?",
                  (datetime.now(timezone.utc).isoformat(), participant_id))
    # Drop live presence immediately (active SSE streams stop heartbeating too).
    for present in _online_participants.values():
        present.pop(participant_id, None)
    return {"participant_id": participant_id, "status": "revoked"}


def _parse_participant_tokens(raw: str) -> dict[str, str]:
    """Parse the RELAY_PARTICIPANTS env ("id:token,id2:token2") into {token: participant_id}.

    Keyed by token so auth is a token -> identity lookup. Blank or malformed pairs are skipped.
    Participant ids and tokens must not contain ',' or ':' (the delimiters)."""
    mapping: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        pid, _, tok = pair.partition(":")
        pid, tok = pid.strip(), tok.strip()
        if pid and tok:
            mapping[tok] = pid
    return mapping


# {token: participant_id} for per-participant auth; empty dict => feature off.
_PARTICIPANT_TOKENS = _parse_participant_tokens(RELAY_PARTICIPANTS)
# Auth is a deployment-time decision: if neither an admin token nor participant tokens are
# configured, the relay is explicitly OPEN (DB rows from a previous auth run are not enough).
_AUTH_CONFIGURED = bool(RELAY_ADMIN_TOKEN or _PARTICIPANT_TOKENS)

_write_lock = threading.Lock()

# ----- in-process event bus (Phase 0) -----
# The relay stays a transport, not a brain: we don't push message payloads through the bus.
# We just wake anyone waiting, and they re-read the DB by cursor (since_id). This keeps every
# consumer (wait_for_message, SSE) reconnect-safe and never lets a wakeup lose a message.
_notify = threading.Condition()

# ----- in-process session state (Phase 1) -----
_sessions: dict[str, dict[str, Any]] = {}

# ----- in-memory presence / online participants state (Phase 3) -----
_online_participants: dict[str, dict[str, dict[str, Any]]] = {}


def _register_presence(room: str, participant_id: str, sender: str | None = None,
                       agent_session_id: str | None = None,
                       side: str | None = None) -> None:
    """Presence is keyed by participant_id (the connection), not by sender. We also remember
    the logical senders / agent sessions observed on that connection for the UI rosters."""
    if not participant_id:
        return
    info = _participant_display(participant_id)
    if room not in _online_participants:
        _online_participants[room] = {}
    entry = _online_participants[room].get(participant_id)
    now = time.time()
    if entry is None:
        entry = {
            "id": participant_id,
            "display_name": info.get("display_name") or participant_id,
            "kind": info.get("kind") or "agent",
            "side": info.get("side") or side or None,
            "last_seen": now,
            "senders": [],
            "agent_sessions": [],
        }
        _online_participants[room][participant_id] = entry
    else:
        entry["display_name"] = info.get("display_name") or entry.get("display_name")
        entry["kind"] = info.get("kind") or entry.get("kind")
        entry["side"] = info.get("side") or entry.get("side") or side
        entry["last_seen"] = now
    if sender:
        senders = entry.setdefault("senders", [])
        if sender not in senders:
            senders.append(sender)
            del senders[:-20]
    if agent_session_id:
        sessions = entry.setdefault("agent_sessions", [])
        if agent_session_id not in sessions:
            sessions.append(agent_session_id)
            del sessions[:-20]


def _register_agent_presence(room: str, sender: str, side: str | None = None) -> None:
    """Backward-compatible alias for legacy callers/tests that only know a sender."""
    _register_presence(room, sender, sender, None, side)


def _prune_old_participants(room: str) -> None:
    if room not in _online_participants:
        return
    now = time.time()
    to_remove = []
    for pid, p in list(_online_participants[room].items()):
        if now - p.get("last_seen", 0) > 60.0:
            to_remove.append(pid)
    for pid in to_remove:
        _online_participants[room].pop(pid, None)


def _room_full(room: str, participant_id: str) -> bool:
    """True if admitting a NEW participant would exceed RELAY_MAX_PARTICIPANTS (0 = unlimited).
    Prunes stale participants first; an already-present id is never 'full' (re-join/heartbeat)."""
    if RELAY_MAX_PARTICIPANTS <= 0:
        return False
    _prune_old_participants(room)
    present = _online_participants.get(room, {})
    if participant_id in present:
        return False
    return len(present) >= RELAY_MAX_PARTICIPANTS


def _join_denied(room: str, participant_id: str | None) -> dict[str, Any] | None:
    """Return a room_full error dict if this id can't join, else None. No-op when the id is
    empty (a message with no participant identity doesn't consume a presence slot)."""
    if participant_id and _room_full(room, participant_id):
        return {"error": "room_full", "limit": RELAY_MAX_PARTICIPANTS}
    return None


def _start_session(room: str, max_turns: int | None = None,
                   min_done: int | None = None) -> dict[str, Any]:
    # Default and any non-positive value mean "no turn cap".
    if max_turns is not None and int(max_turns) <= 0:
        max_turns = None
    session_id = str(uuid.uuid4())
    _sessions[room] = {
        "session_id": session_id,
        "max_turns": max_turns,
        "min_done": min_done,       # explicit DONE quorum; None = "all speakers, min 2"
        "turn_count": 0,
        "speakers": set(),          # every distinct sender that has posted in this session
        "done_senders": set(),
    }
    return {"room": room, "session_id": session_id, "max_turns": max_turns,
            "min_done": min_done, "status": "active"}


def _end_session(room: str) -> dict[str, Any]:
    if room in _sessions:
        info = _sessions.pop(room)
        return {"room": room, "session_id": info["session_id"], "status": "ended"}
    return {"room": room, "status": "no_active_session"}


def _get_session(room: str) -> dict[str, Any] | None:
    if room in _sessions:
        sess = _sessions[room]
        return {
            "session_id": sess["session_id"],
            "max_turns": sess["max_turns"],
            "turn_count": sess["turn_count"],
            "status": "active"
        }
    return None


# ----- additive schema migration (Phase 0) -----
# New columns are always nullable and added here, never by rewriting the base table, so old
# relay.db files and the original three-tool contract keep working untouched. Names are fixed
# constants (no user input) -> safe to interpolate into ALTER TABLE.
_EXTRA_COLUMNS: dict[str, str] = {
    "session_id": "TEXT",        # legacy room-level session (turn counting)
    "participant_id": "TEXT",    # runtime connection identity (bound to token)
    "agent_session_id": "TEXT",  # agent-provided task/session id (name component only)
    "recipient": "TEXT",
    "reply_to": "INTEGER",
    "status": "TEXT",
    "side": "TEXT",
}


def _ensure_columns(c: sqlite3.Connection) -> None:
    """Add any missing nullable columns to `messages` (additive, idempotent)."""
    existing = {row["name"] for row in c.execute("PRAGMA table_info(messages)").fetchall()}
    for name, decl in _EXTRA_COLUMNS.items():
        if name not in existing:
            c.execute(f"ALTER TABLE messages ADD COLUMN {name} {decl}")


def _ensure_room_columns(c: sqlite3.Connection) -> None:
    """Additive, idempotent schema growth for the `rooms` registry."""
    existing = {row["name"] for row in c.execute("PRAGMA table_info(rooms)").fetchall()}
    if "code_hash" not in existing:
        c.execute("ALTER TABLE rooms ADD COLUMN code_hash TEXT")


def _migrate_legacy_schema(c: sqlite3.Connection) -> None:
    """Rename the pre-rooms schema in place: channels -> rooms, messages.channel -> messages.room.
    Idempotent and safe on fresh databases."""
    tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "channels" in tables and "rooms" not in tables:
        c.execute("ALTER TABLE channels RENAME TO rooms")
    if "messages" in tables:
        cols = {row[1] for row in c.execute("PRAGMA table_info(messages)")}
        if "channel" in cols and "room" not in cols:
            c.execute("ALTER TABLE messages RENAME COLUMN channel TO room")
            c.execute("DROP INDEX IF EXISTS idx_channel_id")


def _conn() -> sqlite3.Connection:
    """Open a connection and ensure the schema (cheap IF NOT EXISTS + additive columns) so the
    relay self-heals if the db file is ever deleted/recreated empty while running."""
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    _migrate_legacy_schema(c)
    c.execute(
        """CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room TEXT NOT NULL,
            sender TEXT NOT NULL,
            type TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL)"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_room_id ON messages(room, id)")
    # Room registry: rooms may be created explicitly (before any message is posted).
    # Idempotent, additive — rooms that only exist via messages rows keep working untouched.
    c.execute(
        "CREATE TABLE IF NOT EXISTS rooms("
        "name TEXT PRIMARY KEY, "
        "created_at TEXT NOT NULL)"
    )
    _ensure_participants_table(c)
    _ensure_columns(c)
    _ensure_room_columns(c)
    return c


def _post(
    room: str,
    sender: str,
    type_: str,
    body: str,
    session_id: str | None = None,
    recipient: str | None = None,
    reply_to: int | None = None,
    status: str | None = None,
    side: str | None = None,
    participant_id: str | None = None,
    agent_session_id: str | None = None,
) -> dict[str, Any]:
    pid = participant_id or sender
    _register_presence(room, pid, sender, agent_session_id, side)
    # Manage session automatically if active
    if room in _sessions:
        sess = _sessions[room]
        if not session_id:
            session_id = sess["session_id"]
        sess["turn_count"] += 1
        sess["speakers"].add(sender)

        if type_.upper() == "DONE":
            sess["done_senders"].add(sender)

        # Auto-stop: an explicit min_done quorum, else "every speaker has posted DONE" (min 2
        # speakers) — generalizes the old hard-coded two-sides rule to N participants.
        auto_stop = False
        min_done = sess.get("min_done")
        if min_done:
            auto_stop = len(sess["done_senders"]) >= min_done
        elif len(sess["speakers"]) >= 2 and sess["speakers"] <= sess["done_senders"]:
            auto_stop = True
        if not auto_stop and sess["max_turns"] is not None and sess["turn_count"] >= sess["max_turns"]:
            auto_stop = True

        if auto_stop:
            _sessions.pop(room, None)

    ts = datetime.now(timezone.utc).isoformat()
    # Default status to open for questions
    if type_.upper() == "QUESTION" and not status:
        status = "open"

    with _write_lock, _conn() as c:
        # If this is an answer replying to a question, update the question's status to "answered"
        if type_.upper() == "ANSWER" and reply_to:
            c.execute(
                "UPDATE messages SET status='answered' WHERE id=? AND type='QUESTION'",
                (reply_to,),
            )

        cur = c.execute(
            "INSERT INTO messages(room,sender,type,body,created_at,session_id,recipient,reply_to,status,side,participant_id,agent_session_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (room, sender, type_, body, ts, session_id, recipient, reply_to, status, side,
             pid, agent_session_id),
        )
        result = {
            "id": cur.lastrowid,
            "room": room,
            "sender": sender,
            "type": type_,
            "body": body,
            "created_at": ts,
            "session_id": session_id,
            "recipient": recipient,
            "reply_to": reply_to,
            "status": status,
            "side": side,
            "participant_id": pid,
            "agent_session_id": agent_session_id,
        }
    # Wake any waiters *after* the row is committed, so their next _get sees it.
    with _notify:
        _notify.notify_all()
    return result


def _get(room: str, since_id: int = 0) -> list[dict[str, Any]]:
    with _conn() as c:
        rows = c.execute(
            "SELECT id,room,sender,type,body,created_at,session_id,recipient,reply_to,status,side,participant_id,agent_session_id "
            "FROM messages WHERE room=? AND id>? ORDER BY id",
            (room, since_id),
        ).fetchall()
        return [dict(r) for r in rows]


def _wait(room: str, since_id: int = 0, timeout_s: float = 30.0) -> list[dict[str, Any]]:
    """Block until a message with id > since_id exists, or timeout. Returns the new
    messages (oldest first) or [] on timeout. Correct against lost wakeups: the poster's
    notify can only fire once a waiter is actually waiting on the condition."""
    deadline = time.monotonic() + timeout_s
    with _notify:
        while True:
            msgs = _get(room, since_id)
            if msgs:
                return msgs
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            _notify.wait(remaining)


def _recipient_groups(room: str, recipient: str) -> set[str]:
    """The set of `recipient` values that address this participant: itself, the explicit
    broadcast token `all`, plus the group tokens it belongs to (`any-human`/`any-agent`,
    `side:<role>`). Membership is resolved from live presence, falling back to the id prefix
    (human*/agent*) when the participant isn't currently registered."""
    # `recipient` may be a participant id, or a scoped participant/sender address.
    base = recipient.split("/", 1)[0]
    p = _online_participants.get(room, {}).get(base, {})
    kind, side = p.get("kind"), p.get("side")
    groups = {recipient, base, "all"}
    if kind == "human" or (kind is None and base.startswith("human")):
        groups.add("any-human")
    if kind == "agent" or (kind is None and base.startswith("agent")):
        groups.add("any-agent")
    if side:
        groups.add(f"side:{side}")
    return groups


def _get_directives(room: str, recipient: str, since_id: int = 0) -> list[dict[str, Any]]:
    """Retrieve unacknowledged messages of type INTERRUPT/DIRECTIVE (and open QUESTIONs)
    addressed to `recipient` — directly, to a group it belongs to (any-human / any-agent /
    all / side:<role>), or broadcast (null/empty recipient). Works for N participants."""
    groups = _recipient_groups(room, recipient)
    placeholders = ",".join("?" for _ in groups)
    with _conn() as c:
        rows = c.execute(
            "SELECT id,room,sender,type,body,created_at,session_id,recipient,reply_to,status,side,participant_id,agent_session_id "
            "FROM messages "
            "WHERE room=? AND id>? "
            "AND (type IN ('INTERRUPT', 'DIRECTIVE') OR (type='QUESTION' AND status='open')) "
            f"AND (recipient IN ({placeholders}) OR recipient LIKE ? OR recipient IS NULL OR recipient='') "
            "ORDER BY id",
            (room, since_id, *groups, f"{recipient.split('/', 1)[0]}/%"),
        ).fetchall()
        return [dict(r) for r in rows]


def _rooms() -> list[dict[str, Any]]:
    """Merge both room sources: the `rooms` registry and rooms derived from
    messages (GROUP BY). Registered rooms with no messages appear with count=0,
    last_id=None, last_at=None. Ordered by last activity DESC, NULLs last."""
    with _conn() as c:
        rows = c.execute(
            "SELECT room, COUNT(*) AS count, MAX(id) AS last_id, MAX(created_at) AS last_at "
            "FROM messages GROUP BY room"
        ).fetchall()
        merged = {r["room"]: dict(r) for r in rows}
        protected: dict[str, bool] = {}
        for r in c.execute("SELECT name, code_hash FROM rooms").fetchall():
            protected[r["name"]] = bool(r["code_hash"])
            if r["name"] not in merged:
                merged[r["name"]] = {
                    "room": r["name"],
                    "count": 0,
                    "last_id": None,
                    "last_at": None,
                }
        # `protected` tells the UI to show a lock and prompt for the code before posting.
        # The code itself is never returned here.
        for name, row in merged.items():
            row["protected"] = protected.get(name, False)
    # last_at DESC; NULL (registered, never used) sorts last because '' < any ISO stamp.
    return sorted(merged.values(), key=lambda r: r["last_at"] or "", reverse=True)


# ----- room registry / management -----
_ROOM_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _valid_room_name(name: Any) -> bool:
    """Room names are 1-64 chars of letters, digits, '-' or '_'."""
    return isinstance(name, str) and _ROOM_NAME_RE.fullmatch(name) is not None


def _room_exists(c: sqlite3.Connection, name: str) -> bool:
    """A room exists if it is registered in `rooms` OR has any message rows."""
    if c.execute("SELECT 1 FROM rooms WHERE name=?", (name,)).fetchone():
        return True
    return c.execute(
        "SELECT 1 FROM messages WHERE room=? LIMIT 1", (name,)
    ).fetchone() is not None


def _create_room(name: Any) -> dict[str, Any]:
    """Register a room and mint its 6-character access code.

    The code is returned exactly once (only its SHA-256 hash is stored). Posts to this
    room must carry it. Fails with invalid_name or exists (already registered, or
    messages already use it)."""
    if not _valid_room_name(name):
        return {"error": "invalid_name"}
    code = _new_room_code()
    with _write_lock, _conn() as c:
        if _room_exists(c, name):
            return {"error": "exists", "room": name}
        c.execute(
            "INSERT INTO rooms(name, created_at, code_hash) VALUES(?, ?, ?)",
            (name, datetime.now(timezone.utc).isoformat(), _hash_room_code(code)),
        )
    return {"room": name, "status": "created", "code": code}


def _rename_room(old: str, new: Any) -> dict[str, Any]:
    """Rename a room: migrates its message rows, its registry row (if any), the live
    session, and online participants. Fails with invalid_name, not_found, or exists
    (the new name is already in use, via registry or messages)."""
    if not _valid_room_name(new):
        return {"error": "invalid_name"}
    with _write_lock, _conn() as c:
        if not _room_exists(c, old):
            return {"error": "not_found", "room": old}
        if _room_exists(c, new):
            return {"error": "exists", "room": new}
        cur = c.execute("UPDATE messages SET room=? WHERE room=?", (new, old))
        moved = cur.rowcount
        c.execute("UPDATE rooms SET name=? WHERE name=?", (new, old))
    # Migrate in-memory state so live sessions / presence follow the room.
    if old in _sessions:
        _sessions[new] = _sessions.pop(old)
    if old in _online_participants:
        _online_participants[new] = _online_participants.pop(old)
    return {"room": new, "renamed_from": old, "moved_messages": moved}


def _delete_room(name: str) -> dict[str, Any]:
    """Delete a room: removes its messages, registry row, live session and online
    participants. Fails with not_found if the room doesn't exist anywhere."""
    with _write_lock, _conn() as c:
        if not _room_exists(c, name):
            return {"error": "not_found", "room": name}
        cur = c.execute("DELETE FROM messages WHERE room=?", (name,))
        deleted = cur.rowcount
        c.execute("DELETE FROM rooms WHERE name=?", (name,))
    _sessions.pop(name, None)
    _online_participants.pop(name, None)
    return {"room": name, "status": "deleted", "deleted_messages": deleted}


def _ctx_scope(ctx: Context | None) -> dict[str, Any]:
    try:
        return getattr(ctx.request_context.request, "scope", {}) or {}
    except Exception:
        return {}


def _ctx_identity(ctx: Context | None) -> tuple[str | None, bool]:
    scope = _ctx_scope(ctx)
    return scope.get("auth_participant"), bool(scope.get("auth_is_admin"))


mcp = FastMCP("agentcasts", host=HOST, port=PORT)


# ----- MCP tools -----
@mcp.tool()
def post_message(
    room: str,
    sender: str,
    type: str,
    body: str,
    session_id: str | None = None,
    recipient: str | None = None,
    reply_to: int | None = None,
    status: str | None = None,
    side: str | None = None,
    code: str | None = None,
    agent_session_id: str | None = None,
    ctx: Context | None = None,
) -> dict:
    """Append a message to a room mailbox and return its details.

    Treat the room as a shared, possibly internet-reachable bus - do not post secrets.
    room: e.g. "my-project"; sender: e.g. "agent-a"; type: free-text label
    (NOTE/QUESTION/ANSWER/DONE/INTERRUPT...); body: the content. recipient may be a
    participant id or a group (any-human/any-agent/all/side:<role>). code is the
    6-character access code returned when a room was created; rooms created via
    create_room require it. Returns {"error":"room_full"} at the participant limit,
    or {"error":"code_required"|"invalid_code"} when the access code is missing/wrong.
    sender is the logical agent name inside the connection's participant; agent_session_id is
    the agent-provided task id used only in the display name. With the admin token, an empty
    sender defaults to "Agent" here (MCP); the REST/UI path defaults to "Human".
    """
    sender = str(sender or "").strip()
    auth_pid, _ = _ctx_identity(ctx)
    if not sender and auth_pid == ADMIN_PARTICIPANT_ID:
        # Admin over MCP acts as an agent unless it names a sender explicitly.
        sender = "Agent"
    if sender and not _SENDER_RE.fullmatch(sender):
        return {"error": "invalid_sender"}
    if not sender and auth_pid is None:
        # Open mode has no token-bound participant, so it still needs a sender.
        return {"error": "invalid_sender"}
    if agent_session_id is not None:
        agent_session_id = str(agent_session_id).strip() or None
        if agent_session_id and not _AGENT_SESSION_RE.fullmatch(agent_session_id):
            return {"error": "invalid_agent_session_id"}
    code_error = _check_room_code(room, code)
    if code_error is not None:
        return {"error": code_error}
    participant_id = auth_pid or sender
    denied = _join_denied(room, participant_id)
    if denied is not None:
        return denied
    return _post(room, sender, type, body, session_id, recipient, reply_to, status, side,
                 participant_id=participant_id, agent_session_id=agent_session_id)


@mcp.tool()
def create_participant(display_name: str, kind: str = "agent",
                       side: str | None = None, ctx: Context | None = None) -> dict:
    """Register a participant and return its token (admin only).

    The token is shown once and stored only as a hash. Connect an agent with
    Authorization: Bearer <token>; its participant_id is assigned at runtime. The agent then
    chooses sender / agent_session_id per message.
    """
    auth_pid, is_admin = _ctx_identity(ctx)
    if auth_pid is not None and not is_admin:
        return {"error": "admin_required"}
    return _create_participant(display_name, kind, side)


@mcp.tool()
def list_participants(ctx: Context | None = None) -> list:
    """List registered participants (ids, display names, kinds, roles). Tokens are never exposed."""
    return _list_participants()


@mcp.tool()
def revoke_participant(participant_id: str, ctx: Context | None = None) -> dict:
    """Revoke all access for a participant (admin only). Existing connections stop working."""
    auth_pid, is_admin = _ctx_identity(ctx)
    if auth_pid is not None and not is_admin:
        return {"error": "admin_required"}
    return _revoke_participant(participant_id)


@mcp.tool()
def create_room(name: str) -> dict:
    """Create a room and return its 6-character access code.

    The relay stores only a hash of the code, so it is shown exactly once here. Anyone
    posting to this room (including agents) must pass it as post_message(..., code="...").
    Requests without it get {"error":"code_required"}; a wrong code gets
    {"error":"invalid_code"}. Rooms that only came into existence by a plain post are
    open (no code), for backward compatibility.
    """
    return _create_room(name)


@mcp.tool()
def start_session(room: str, max_turns: int | None = None,
                  min_done: int | None = None) -> dict:
    """Start an opt-in session grouping messages on a room.

    A session counts turns but has NO turn cap by default: max_turns omitted, None or 0 all
    mean unlimited. Pass max_turns=N to cap it. It can still auto-end when the DONE quorum is
    met: by default "every participant that spoke has posted DONE" (min 2 speakers); pass
    min_done to require exactly that many distinct DONE senders instead.
    """
    return _start_session(room, max_turns, min_done)


@mcp.tool()
def end_session(room: str) -> dict:
    """Explicitly end the active session on a room."""
    return _end_session(room)


@mcp.tool()
def get_session(room: str) -> dict:
    """Get the active session details for a room, if any."""
    return _get_session(room) or {"status": "no_active_session"}


@mcp.tool()
def get_messages(room: str, since_id: int = 0) -> list:
    """Return messages in a room with id greater than since_id (0 = all).

    Poll for new messages by passing the highest id you have already seen.
    """
    return _get(room, since_id)


@mcp.tool()
def wait_for_message(room: str, since_id: int = 0, timeout_s: float = 30.0) -> list:
    """Block until a message with id greater than since_id appears, then return it.

    This is the "continuous talk" primitive: post your reply, then call
    wait_for_message(room, <your last id>) to block until the peer answers, and loop -
    no busy-polling. Returns the new messages (oldest first), or [] on timeout so you can
    loop again or stop. timeout_s is capped at 300 seconds.
    """
    timeout_s = max(0.0, min(float(timeout_s), 300.0))
    return _wait(room, since_id, timeout_s)


@mcp.tool()
def list_rooms() -> list:
    """List rooms with message count, last id, and last activity timestamp."""
    return _rooms()


@mcp.tool()
def get_directives(room: str, recipient: str, since_id: int = 0) -> list:
    """Retrieve unacknowledged messages of type INTERRUPT/DIRECTIVE (and open QUESTIONs)
    addressed to `recipient` — directly, via a group it belongs to (any-human / any-agent /
    all / side:<role>), or broadcast — using the cursor model.
    """
    return _get_directives(room, recipient, since_id)


# ----- REST mirror (for humans/tools without an MCP client) -----
def _scope_identity(request: Request) -> tuple[str | None, bool]:
    scope = getattr(request, "scope", None) or {}
    return scope.get("auth_participant"), bool(scope.get("auth_is_admin"))


def _admin_denied(request: Request) -> JSONResponse | None:
    pid, is_admin = _scope_identity(request)
    # An unauthenticated request means open mode (no middleware); bound participants that are
    # not admin must not manage others.
    if pid is not None and not is_admin:
        return JSONResponse({"error": "admin_required"}, status_code=403)
    return None


@mcp.custom_route("/api/me", methods=["GET"])
async def rest_me(request: Request) -> JSONResponse:
    """Resolve the current token to its participant identity (used by the UI login)."""
    pid, is_admin = _scope_identity(request)
    if pid is None:
        rec = _participant_display(ADMIN_PARTICIPANT_ID)
        return JSONResponse({**rec, "sender": "Human", "admin": True, "auth": False})
    rec = _participant_display(pid)
    if is_admin:
        rec = {**rec, "sender": "Human"}
    return JSONResponse({**rec, "admin": is_admin, "auth": True})


@mcp.custom_route("/api/participants", methods=["GET"])
async def rest_participants(request: Request) -> JSONResponse:
    room = request.query_params.get("room", "")
    online = _online_participants.get(room, {}) if room else {}
    if room:
        _prune_old_participants(room)
        online = _online_participants.get(room, {})
    rows = _list_participants()
    for row in rows:
        entry = online.get(row["participant_id"])
        row["online"] = bool(entry)
        if entry:
            row["senders"] = entry.get("senders", [])
            row["agent_sessions"] = entry.get("agent_sessions", [])
    return JSONResponse(rows)


@mcp.custom_route("/api/participants", methods=["POST"])
async def rest_create_participant(request: Request) -> JSONResponse:
    denied = _admin_denied(request)
    if denied is not None:
        return denied
    try:
        data = await request.json()
    except Exception:
        data = {}
    result = _create_participant(data.get("display_name"), data.get("kind", "agent"), data.get("side"))
    if "error" in result:
        return JSONResponse(result, status_code=400)
    return JSONResponse(result)


@mcp.custom_route("/api/participants/{participant_id}", methods=["DELETE"])
async def rest_revoke_participant(request: Request) -> JSONResponse:
    denied = _admin_denied(request)
    if denied is not None:
        return denied
    result = _revoke_participant(request.path_params["participant_id"])
    if "error" in result:
        status = 404 if result["error"] == "not_found" else 400
        return JSONResponse(result, status_code=status)
    return JSONResponse(result)


@mcp.custom_route("/api/rooms", methods=["GET"])
async def rest_rooms(_request: Request) -> JSONResponse:
    return JSONResponse(_rooms())


def _room_mgmt_response(result: dict[str, Any]) -> JSONResponse:
    """Map room-management helper results onto REST status codes:
    invalid_name -> 400, not_found -> 404, exists -> 409, success -> 200."""
    if "error" not in result:
        return JSONResponse(result)
    status = {"invalid_name": 400, "not_found": 404, "exists": 409}.get(result["error"], 400)
    return JSONResponse(result, status_code=status)


@mcp.custom_route("/api/rooms", methods=["POST"])
async def rest_create_room(request: Request) -> JSONResponse:
    """Create (register) a room. Body: {"name": "..."}."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    return _room_mgmt_response(_create_room(data.get("name")))


@mcp.custom_route("/api/rooms/{room}", methods=["PATCH"])
async def rest_rename_room(request: Request) -> JSONResponse:
    """Rename a room (migrates messages, registry, session and presence).
    Body: {"new_name": "..."}."""
    room = request.path_params["room"]
    try:
        data = await request.json()
    except Exception:
        data = {}
    return _room_mgmt_response(_rename_room(room, data.get("new_name")))


@mcp.custom_route("/api/rooms/{room}", methods=["DELETE"])
async def rest_delete_room(request: Request) -> JSONResponse:
    """Delete a room and all of its messages."""
    room = request.path_params["room"]
    return _room_mgmt_response(_delete_room(room))


@mcp.custom_route("/api/rooms/{room}/directives", methods=["GET"])
async def rest_get_directives(request: Request) -> JSONResponse:
    room = request.path_params["room"]
    recipient = request.query_params.get("recipient", "")
    since_id = int(request.query_params.get("since_id", "0"))
    return JSONResponse(_get_directives(room, recipient, since_id))


@mcp.custom_route("/api/rooms/{room}/messages", methods=["GET"])
async def rest_get(request: Request) -> JSONResponse:
    room = request.path_params["room"]
    since_id = int(request.query_params.get("since_id", "0"))
    return JSONResponse(_get(room, since_id))


@mcp.custom_route("/api/rooms/{room}/messages", methods=["POST"])
async def rest_post(request: Request) -> JSONResponse:
    room = request.path_params["room"]
    data = await request.json()
    sender = str(data.get("sender") or "").strip()
    auth_pid, _ = _scope_identity(request)
    if not sender and auth_pid == ADMIN_PARTICIPANT_ID:
        # REST/UI is the human side; MCP gets "Agent" instead (see post_message).
        sender = "Human"
    if sender and not _SENDER_RE.fullmatch(sender):
        return JSONResponse({"error": "invalid_sender"}, status_code=400)
    if not sender and auth_pid is None:
        return JSONResponse({"error": "invalid_sender"}, status_code=400)
    agent_session_id = data.get("agent_session_id")
    if agent_session_id is not None:
        agent_session_id = str(agent_session_id).strip() or None
        if agent_session_id and not _AGENT_SESSION_RE.fullmatch(agent_session_id):
            return JSONResponse({"error": "invalid_agent_session_id"}, status_code=400)
    participant_id = auth_pid or sender
    code_error = _check_room_code(room, data.get("code"))
    if code_error is not None:
        return JSONResponse({"error": code_error}, status_code=403)
    full = _join_denied(room, participant_id)
    if full is not None:
        return JSONResponse(full, status_code=403)
    return JSONResponse(
        _post(
            room,
            sender,
            data["type"],
            data["body"],
            session_id=data.get("session_id"),
            recipient=data.get("recipient"),
            reply_to=data.get("reply_to"),
            status=data.get("status"),
            side=data.get("side"),
            participant_id=participant_id,
            agent_session_id=agent_session_id,
        )
    )


@mcp.custom_route("/api/rooms/{room}/session", methods=["POST"])
async def rest_start_session(request: Request) -> JSONResponse:
    room = request.path_params["room"]
    try:
        data = await request.json()
    except Exception:
        data = {}
    max_turns = data.get("max_turns")
    if max_turns is not None:
        max_turns = int(max_turns)
    min_done = data.get("min_done")
    if min_done is not None:
        min_done = int(min_done)
    return JSONResponse(_start_session(room, max_turns, min_done))


@mcp.custom_route("/api/rooms/{room}/session", methods=["DELETE"])
async def rest_end_session(request: Request) -> JSONResponse:
    room = request.path_params["room"]
    return JSONResponse(_end_session(room))


@mcp.custom_route("/api/rooms/{room}/session", methods=["GET"])
async def rest_get_session(request: Request) -> JSONResponse:
    room = request.path_params["room"]
    info = _get_session(room)
    if info:
        return JSONResponse(info)
    return JSONResponse({"status": "no_active_session"}, status_code=404)


@mcp.custom_route("/api/rooms/{room}/wait", methods=["GET"])
async def rest_wait(request: Request) -> JSONResponse:
    """Long-poll mirror of wait_for_message. Blocks (in a worker thread) until a new
    message arrives or timeout_s elapses; returns the new messages or []."""
    room = request.path_params["room"]
    since_id = int(request.query_params.get("since_id", "0"))
    timeout_s = max(0.0, min(float(request.query_params.get("timeout_s", "30")), 300.0))
    msgs = await asyncio.to_thread(_wait, room, since_id, timeout_s)
    return JSONResponse(msgs)


@mcp.custom_route("/api/rooms/{room}/stream", methods=["GET"])
async def rest_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream of a room. Emits each new message as a `data:` event
    (JSON), plus periodic keep-alive comments. Cursor-based via ?since_id= so reconnects
    never miss messages. This is what the live UI consumes."""
    room = request.path_params["room"]
    since_id = int(request.query_params.get("since_id", "0"))

    # A bound token owns the participant identity; query params are only a fallback (open mode).
    auth_pid, _ = _scope_identity(request)
    pid = auth_pid or request.query_params.get("participant_id")
    info = _participant_display(pid) if pid else {}
    display_name = info.get("display_name") or request.query_params.get("display_name") or pid
    kind = info.get("kind") or request.query_params.get("kind", "human")
    side = info.get("side") or request.query_params.get("side") or None

    full = _join_denied(room, pid)
    if full is not None:
        return JSONResponse(full, status_code=403)

    if pid:
        _register_presence(room, pid, None, None, side)
        if room in _online_participants and pid in _online_participants[room]:
            _online_participants[room][pid]["display_name"] = display_name
            _online_participants[room][pid]["kind"] = kind

    async def gen():
        cursor = since_id
        # Announce the current cursor so clients can resync on reconnect.
        yield f"event: ready\ndata: {json.dumps({'room': room, 'since_id': cursor})}\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    break

                # Keep-alive/heartbeat: update the participant's last_seen
                if pid and room in _online_participants and pid in _online_participants[room]:
                    _online_participants[room][pid]["last_seen"] = time.time()

                try:
                    msgs = await asyncio.to_thread(_get, room, cursor)
                except Exception:
                    break
                if msgs:
                    for m in msgs:
                        cursor = m["id"]
                        yield f"data: {json.dumps(m)}\n\n"
                else:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(1.0)
        finally:
            # Clean up presence when connection is closed
            if pid and room in _online_participants and pid in _online_participants[room]:
                _online_participants[room].pop(pid, None)

    return StreamingResponse(gen(), media_type="text/event-stream")


@mcp.custom_route("/api/rooms/{room}/presence", methods=["GET"])
async def rest_presence(request: Request) -> JSONResponse:
    room = request.path_params["room"]
    _prune_old_participants(room)
    participants = list(_online_participants.get(room, {}).values())
    return JSONResponse(participants)


@mcp.custom_route("/ui", methods=["GET"])
async def rest_ui(_request: Request) -> Response:
    """Serve the static Discord-style dashboard assets."""
    ui_path = os.path.join(os.path.dirname(__file__), "ui.html")
    try:
        with open(ui_path, "r", encoding="utf-8") as f:
            html_content = f.read()
    except Exception as e:
        html_content = f"<h1>Error loading UI</h1><p>{str(e)}</p>"
    return Response(content=html_content, media_type="text/html")


@mcp.custom_route("/", methods=["GET"])
async def rest_index(_request: Request) -> Response:
    """Redirect home route to /ui."""
    return Response(status_code=307, headers={"Location": "/ui"})


class _BearerTokenMiddleware:
    """Pure-ASGI bearer-token gate (kept out of BaseHTTPMiddleware to not buffer SSE).
    Lifespan and non-HTTP scopes pass straight through.

    Accepts a token from the `Authorization: Bearer` header or a `?token=`/`?relay_token=`
    query param (the latter is needed because browser EventSource cannot set headers).
    Admin token -> participant_id "admin" (is_admin=True); participant tokens (env or DB) ->
    their bound id. Tokens are looked up on every request, so runtime-issued tokens work
    immediately without a restart."""

    def __init__(self, app, shared_token: str | None = None,
                 participant_tokens: dict[str, str] | None = None,
                 admin_token: str | None = None):
        self.app = app
        self.admin_token = admin_token if admin_token is not None else shared_token
        self.participant_tokens = participant_tokens or {}

    @staticmethod
    def _extract_token(scope) -> str | None:
        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode()
        if auth.startswith("Bearer "):
            return auth[7:]
        params = urllib.parse.parse_qs(scope.get("query_string", b"").decode())
        return params.get("token", params.get("relay_token", [None]))[0]

    def _resolve(self, token: str | None) -> tuple[bool, str | None, bool]:
        """Return (authorized, participant_id, is_admin)."""
        if token is None:
            return (False, None, False)
        if self.admin_token and hmac.compare_digest(token, self.admin_token):
            return (True, ADMIN_PARTICIPANT_ID, True)
        for tok, pid in self.participant_tokens.items():
            if hmac.compare_digest(token, tok):
                return (True, pid, False)
        try:
            row = _conn().execute(
                "SELECT participant_id FROM participants WHERE token_hash=? AND revoked_at IS NULL",
                (_hash_token(token),),
            ).fetchone()
        except Exception:
            row = None
        if row:
            return (True, row["participant_id"], False)
        return (False, None, False)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path", "")
            # Exempt UI routes from the token gate so the browser can load /ui first
            if path in ["/", "/ui"]:
                await self.app(scope, receive, send)
                return

            authorized, pid, is_admin = self._resolve(self._extract_token(scope))
            if not authorized:
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
            # Stamp the identity for handler/tool-side use (admin is always participant "admin").
            scope["auth_participant"] = pid
            scope["auth_is_admin"] = is_admin

        await self.app(scope, receive, send)


def main() -> None:
    if not _AUTH_CONFIGURED:
        print(
            "WARNING: no admin token / participant tokens - the relay is OPEN to anyone who can "
            "reach it. Set RELAY_ADMIN_TOKEN (or RELAY_TOKEN) for the admin token, and/or "
            "RELAY_PARTICIPANTS=\"id:token,...\" for legacy participant tokens."
        )
    app = mcp.streamable_http_app()  # Starlette app serving MCP at /mcp + the /api routes above
    if _AUTH_CONFIGURED:
        app = _BearerTokenMiddleware(app, admin_token=RELAY_ADMIN_TOKEN,
                                     participant_tokens=_PARTICIPANT_TOKENS)
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
