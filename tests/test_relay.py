# Copyright (c) 2026 Mohamed Hossam el-din and crosstalk-mcp contributors
# Copyright (c) 2026 agentcasts-mcp contributors
# Derived from https://github.com/Humbre-tonto/crosstalk-mcp; modified for agentcasts-mcp. See NOTICE.
import asyncio
import json
import re
import sqlite3
import threading
import time

import pytest
from starlette.testclient import TestClient

import agentcasts_mcp


@pytest.fixture
def db_isolation(tmp_path, monkeypatch):
    """Isolate DB per test by patching DB_PATH to a unique file."""
    db_path = str(tmp_path / "relay.db")
    monkeypatch.setattr(agentcasts_mcp, "DB_PATH", db_path)
    return db_path


def test_migration(db_isolation):
    """messages table contains session_id column."""
    c = agentcasts_mcp._conn()
    info = c.execute("PRAGMA table_info(messages)").fetchall()
    column_names = [row["name"] for row in info]
    assert "session_id" in column_names
    c.close()


def test_post_then_get(db_isolation):
    """Post message, get it back with correct body and incrementing ids."""
    result1 = agentcasts_mcp._post("test_ch", "alice", "NOTE", "hello")
    assert "id" in result1
    assert result1["room"] == "test_ch"

    msgs = agentcasts_mcp._get("test_ch")
    assert len(msgs) == 1
    assert msgs[0]["body"] == "hello"
    assert msgs[0]["sender"] == "alice"
    assert msgs[0]["id"] == result1["id"]

    result2 = agentcasts_mcp._post("test_ch", "bob", "REPLY", "world")
    assert result2["id"] > result1["id"]

    msgs = agentcasts_mcp._get("test_ch")
    assert len(msgs) == 2
    assert msgs[0]["id"] < msgs[1]["id"]


def test_get_since_id(db_isolation):
    """Get with since_id only returns id > since_id."""
    r1 = agentcasts_mcp._post("ch1", "a", "T", "msg1")
    r2 = agentcasts_mcp._post("ch1", "b", "T", "msg2")
    r3 = agentcasts_mcp._post("ch1", "c", "T", "msg3")

    msgs = agentcasts_mcp._get("ch1", since_id=r1["id"])
    assert len(msgs) == 2
    assert msgs[0]["id"] == r2["id"]
    assert msgs[1]["id"] == r3["id"]

    msgs = agentcasts_mcp._get("ch1", since_id=r2["id"])
    assert len(msgs) == 1
    assert msgs[0]["id"] == r3["id"]


def test_wait_wakes_on_post(db_isolation):
    """_wait wakes when another thread posts, returns message in <1s."""
    start = time.time()

    def post_after_delay():
        time.sleep(0.2)
        agentcasts_mcp._post("ch2", "sender", "TYPE", "delayed_msg")

    thread = threading.Thread(target=post_after_delay)
    thread.start()

    msgs = agentcasts_mcp._wait("ch2", since_id=0, timeout_s=10.0)
    elapsed = time.time() - start

    thread.join()

    assert len(msgs) == 1
    assert msgs[0]["body"] == "delayed_msg"
    assert elapsed < 1.0


def test_wait_timeout(db_isolation):
    """_wait returns [] after roughly timeout_s when nothing arrives."""
    timeout = 0.5
    start = time.time()
    msgs = agentcasts_mcp._wait("ch3", since_id=0, timeout_s=timeout)
    elapsed = time.time() - start

    assert msgs == []
    assert 0.4 < elapsed < 1.0


def test_rooms(db_isolation):
    """_rooms() returns counts and last_id per room."""
    agentcasts_mcp._post("ch_a", "x", "T", "msg1")
    agentcasts_mcp._post("ch_a", "y", "T", "msg2")
    agentcasts_mcp._post("ch_b", "z", "T", "msg3")

    rooms = agentcasts_mcp._rooms()
    assert len(rooms) == 2

    ch_a = next(c for c in rooms if c["room"] == "ch_a")
    ch_b = next(c for c in rooms if c["room"] == "ch_b")

    assert ch_a["count"] == 2
    assert ch_a["last_id"] == 2
    assert ch_b["count"] == 1
    assert ch_b["last_id"] == 3


def test_rest_endpoints(db_isolation):
    """REST: POST returns 200 + id; GET returns it; wait returns [] on timeout."""
    app = agentcasts_mcp.mcp.streamable_http_app()

    with TestClient(app) as client:
        resp = client.post("/api/rooms/rest_ch/messages", json={
            "sender": "alice",
            "type": "MSG",
            "body": "test"
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "id" in data

        resp = client.get("/api/rooms/rest_ch/messages")
        assert resp.status_code == 200
        msgs = resp.json()
        assert len(msgs) == 1
        assert msgs[0]["body"] == "test"

        resp = client.get("/api/rooms/rest_ch/wait?since_id=999&timeout_s=0.1")
        assert resp.status_code == 200
        msgs = resp.json()
        assert msgs == []


def test_sse_stream(db_isolation):
    """SSE: first chunk 'event: ready'; after post, data chunk contains body."""

    async def _test():
        class FakeRequest:
            def __init__(self, room, since_id):
                self.path_params = {"room": room}
                self.query_params = {"since_id": str(since_id)}

            async def is_disconnected(self):
                return False

        request = FakeRequest("sse_ch", 0)
        response = await agentcasts_mcp.rest_stream(request)

        first_chunk = await asyncio.wait_for(
            response.body_iterator.__anext__(), timeout=3
        )
        assert "event: ready" in first_chunk
        assert "sse_ch" in first_chunk

        agentcasts_mcp._post("sse_ch", "bob", "UPDATE", "hello_sse")

        found = False
        for _ in range(20):
            try:
                chunk = await asyncio.wait_for(
                    response.body_iterator.__anext__(), timeout=2
                )
                if "hello_sse" in chunk:
                    found = True
                    break
            except asyncio.TimeoutError:
                break

        assert found, "Message body not found in SSE stream"

    asyncio.run(_test())


def test_session_turn_counting_and_limits(db_isolation):
    """Test start_session, turn counting, max_turns limit and end_session."""
    # Initially no session
    assert agentcasts_mcp._get_session("test_sess_ch") is None

    # Start session with max_turns = 2
    sess_info = agentcasts_mcp._start_session("test_sess_ch", max_turns=2)
    assert sess_info["status"] == "active"
    assert sess_info["max_turns"] == 2

    active = agentcasts_mcp._get_session("test_sess_ch")
    assert active is not None
    assert active["turn_count"] == 0

    # Post message 1 -> turn count = 1
    agentcasts_mcp._post("test_sess_ch", "agent-a", "NOTE", "msg1")
    active = agentcasts_mcp._get_session("test_sess_ch")
    assert active is not None
    assert active["turn_count"] == 1

    # Post message 2 -> turn count = 2 -> auto-stop triggers since max_turns = 2
    agentcasts_mcp._post("test_sess_ch", "agent-b", "NOTE", "msg2")
    assert agentcasts_mcp._get_session("test_sess_ch") is None


def test_session_done_auto_stop(db_isolation):
    """Test session auto-stops when both sides post 'DONE'."""
    agentcasts_mcp._start_session("done_ch")

    # Post DONE from side 1
    agentcasts_mcp._post("done_ch", "agent-a", "DONE", "finished")
    assert agentcasts_mcp._get_session("done_ch") is not None

    # Post DONE from side 2 -> auto-stop triggers because 2 distinct senders posted DONE
    agentcasts_mcp._post("done_ch", "agent-b", "DONE", "finished")
    assert agentcasts_mcp._get_session("done_ch") is None


def test_directed_qa_status_updates(db_isolation):
    """Test directed questions start with status='open' and change to 'answered' when replied with ANSWER."""
    # Post a QUESTION -> should default status to 'open'
    q = agentcasts_mcp._post("qa_ch", "agent-a", "QUESTION", "What is 1+1?", recipient="humanX")
    assert q["status"] == "open"
    qid = q["id"]

    # Retrieve and verify from db
    msgs = agentcasts_mcp._get("qa_ch")
    assert msgs[0]["status"] == "open"
    assert msgs[0]["recipient"] == "humanX"

    # Post an ANSWER replying to the question ID
    ans = agentcasts_mcp._post("qa_ch", "humanX", "ANSWER", "It is 2", reply_to=qid)
    assert ans["reply_to"] == qid

    # Retrieve original question and verify status is now 'answered'
    msgs = agentcasts_mcp._get("qa_ch")
    question_msg = next(m for m in msgs if m["id"] == qid)
    assert question_msg["status"] == "answered"


def test_presence_sse_registration_and_pruning(db_isolation):
    """Test registering presence via SSE parameters and pruning inactive agents."""
    # Initially presence is empty
    participants = list(agentcasts_mcp._online_participants.get("pres_ch", {}).values())
    assert len(participants) == 0

    # Simulate agent polling/posting to register presence
    agentcasts_mcp._register_agent_presence("pres_ch", "agent-x")
    participants = list(agentcasts_mcp._online_participants.get("pres_ch", {}).values())
    assert len(participants) == 1
    assert participants[0]["id"] == "agent-x"
    assert participants[0]["kind"] == "agent"

    # Fast forward time to test agent pruning (agent is inactive after 60s)
    agentcasts_mcp._online_participants["pres_ch"]["agent-x"]["last_seen"] = time.time() - 70.0
    agentcasts_mcp._prune_old_participants("pres_ch")
    participants = list(agentcasts_mcp._online_participants.get("pres_ch", {}).values())
    assert len(participants) == 0


def test_side_is_optional_not_guessed(db_isolation):
    """With no explicit side, presence side is None (no more X/Y name-guessing)."""
    agentcasts_mcp._online_participants["opt_ch"] = {}
    for name in ["agentY", "agent-b", "claude", "gpt-worker"]:
        agentcasts_mcp._register_agent_presence("opt_ch", name)
        assert agentcasts_mcp._online_participants["opt_ch"][name]["side"] is None


def test_side_explicit_free_form(db_isolation):
    """An explicit side/role is stored verbatim (any string), via post or direct registration."""
    agentcasts_mcp._online_participants["role_ch"] = {}
    agentcasts_mcp._post("role_ch", "agent-a", "NOTE", "hello", side="backend")
    assert agentcasts_mcp._online_participants["role_ch"]["agent-a"]["side"] == "backend"
    agentcasts_mcp._register_agent_presence("role_ch", "claude", side="Y")
    assert agentcasts_mcp._online_participants["role_ch"]["claude"]["side"] == "Y"


def test_get_directives_filtering(db_isolation):
    """Test get_directives filters only INTERRUPT, DIRECTIVE, and open QUESTIONs, and honors recipient/broadcasts."""
    ch = "directives_ch"
    # 1. Open QUESTION addressed to humanX
    agentcasts_mcp._post(ch, "agent-a", "QUESTION", "Q1?", recipient="humanX")
    # 2. Answered QUESTION addressed to humanX
    q2 = agentcasts_mcp._post(ch, "agent-a", "QUESTION", "Q2?", recipient="humanX")
    agentcasts_mcp._post(ch, "humanX", "ANSWER", "A2", reply_to=q2["id"])
    # 3. INTERRUPT addressed to humanX
    agentcasts_mcp._post(ch, "agent-a", "INTERRUPT", "Stop!", recipient="humanX")
    # 4. DIRECTIVE with no recipient (broadcast)
    agentcasts_mcp._post(ch, "agent-a", "DIRECTIVE", "Broadcast action")
    # 5. NOTE message (should be ignored)
    agentcasts_mcp._post(ch, "agent-a", "NOTE", "regular note", recipient="humanX")
    # 6. QUESTION addressed to humanY (should be ignored when queried for humanX)
    agentcasts_mcp._post(ch, "agent-a", "QUESTION", "Q3?", recipient="humanY")

    # Retrieve directives for humanX
    directives = agentcasts_mcp._get_directives(ch, "humanX")
    assert len(directives) == 3

    # Check bodies/types of the matched ones:
    # Match 1: Q1? (QUESTION, open, recipient="humanX")
    # Match 2: Stop! (INTERRUPT, recipient="humanX")
    # Match 3: Broadcast action (DIRECTIVE, recipient is null/empty)
    matched_bodies = {d["body"] for d in directives}
    assert "Q1?" in matched_bodies
    assert "Stop!" in matched_bodies
    assert "Broadcast action" in matched_bodies
    assert "Q2?" not in matched_bodies
    assert "regular note" not in matched_bodies
    assert "Q3?" not in matched_bodies


# ----- per-participant auth -----
def test_parse_participant_tokens():
    """RELAY_PARTICIPANTS parsing: token->id map, skipping blanks/malformed."""
    parsed = agentcasts_mcp._parse_participant_tokens("humanX:tokX, humanY:tokY ,,bad,agentA:tokA")
    assert parsed == {"tokX": "humanX", "tokY": "humanY", "tokA": "agentA"}
    assert agentcasts_mcp._parse_participant_tokens("") == {}


def _auth_client(participant_tokens, shared_token=None):
    """TestClient over the REST app wrapped in the bearer middleware. Used WITHOUT a lifespan
    context (`with`) on purpose: these tests exercise only the /api routes + middleware, and the
    FastMCP streamable-HTTP session manager may only be run once per process (claimed by an
    earlier lifespan test), so entering another lifespan here would raise."""
    app = agentcasts_mcp.mcp.streamable_http_app()
    app = agentcasts_mcp._BearerTokenMiddleware(
        app, shared_token=shared_token, participant_tokens=participant_tokens
    )
    return TestClient(app)


def test_per_participant_bound_token_allows_matching_sender(db_isolation):
    """A bound participant token may post as its own identity (200)."""
    client = _auth_client({"tokX": "humanX", "tokY": "humanY"})
    resp = client.post(
        "/api/rooms/authch/messages",
        json={"sender": "humanX", "type": "NOTE", "body": "hi"},
        headers={"Authorization": "Bearer tokX"},
    )
    assert resp.status_code == 200
    assert resp.json()["sender"] == "humanX"


def test_bound_token_owns_participant_and_sender_is_free(db_isolation):
    """The token fixes participant_id; sender is the logical agent name inside that participant,
    so a different sender is allowed and is stored alongside the bound participant."""
    client = _auth_client({"tokX": "humanX", "tokY": "humanY"})
    resp = client.post(
        "/api/rooms/authch/messages",
        json={"sender": "reviewer", "type": "NOTE", "body": "hi", "agent_session_id": "task-1"},
        headers={"Authorization": "Bearer tokX"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["participant_id"] == "humanX"
    assert data["sender"] == "reviewer"
    assert data["agent_session_id"] == "task-1"


def test_admin_token_is_bound_to_admin(db_isolation):
    """The admin/shared token always posts as participant 'admin' (sender is still free)."""
    client = _auth_client({}, shared_token="admintok")
    resp = client.post(
        "/api/rooms/authch/messages",
        json={"sender": "anyone-at-all", "type": "NOTE", "body": "hi"},
        headers={"Authorization": "Bearer admintok"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["participant_id"] == "admin"
    assert data["sender"] == "anyone-at-all"


def test_runtime_participant_works_without_restart(db_isolation):
    """Admin mints a participant at runtime; its token is valid immediately and revocable."""
    client = _auth_client({}, shared_token="admintok")
    admin = {"Authorization": "Bearer admintok"}

    created = client.post(
        "/api/participants",
        json={"display_name": "Agent C", "kind": "agent", "side": "backend"},
        headers=admin,
    )
    assert created.status_code == 200
    body = created.json()
    pid, token = body["participant_id"], body["token"]
    assert pid.startswith("p_")

    headers = {"Authorization": f"Bearer {token}"}
    me = client.get("/api/me", headers=headers).json()
    assert me["participant_id"] == pid
    assert me["display_name"] == "Agent C"
    assert me["admin"] is False

    resp = client.post(
        "/api/rooms/rt_ch/messages",
        json={"sender": "worker", "type": "NOTE", "body": "hi", "agent_session_id": "job-9"},
        headers=headers,
    )
    assert resp.status_code == 200
    msg = resp.json()
    assert msg["participant_id"] == pid and msg["sender"] == "worker"
    assert msg["agent_session_id"] == "job-9"

    listed = {p["participant_id"]: p for p in client.get("/api/participants", headers=admin).json()}
    assert listed[pid]["display_name"] == "Agent C"
    assert "token" not in listed[pid]

    # A participant token cannot mint another participant.
    denied = client.post("/api/participants", json={"display_name": "Nope"}, headers=headers)
    assert denied.status_code == 403

    # Revocation takes effect immediately (no restart).
    assert client.delete(f"/api/participants/{pid}", headers=admin).status_code == 200
    assert client.post(
        "/api/rooms/rt_ch/messages",
        json={"sender": "worker", "type": "NOTE", "body": "again"}, headers=headers,
    ).status_code == 401


def test_participants_room_query_limits_presence_to_that_room(db_isolation):
    """The dashboard asks /api/participants?room=... so online flags are room-scoped."""
    client = _auth_client({}, shared_token="admintok")
    admin = {"Authorization": "Bearer admintok"}
    a = agentcasts_mcp._create_participant("Room A agent", "agent")
    b = agentcasts_mcp._create_participant("Room B agent", "agent")
    now = time.time()
    agentcasts_mcp._online_participants["room-a"] = {
        a["participant_id"]: {"id": a["participant_id"], "last_seen": now, "senders": ["a"]},
    }
    agentcasts_mcp._online_participants["room-b"] = {
        b["participant_id"]: {"id": b["participant_id"], "last_seen": now, "senders": ["b"]},
    }

    rows = {p["participant_id"]: p for p in client.get(
        "/api/participants?room=room-a", headers=admin).json()}
    assert rows[a["participant_id"]]["online"] is True
    assert rows[b["participant_id"]]["online"] is False
    assert rows[a["participant_id"]]["senders"] == ["a"]
    assert "agent_sessions" not in rows[b["participant_id"]]

    agentcasts_mcp._online_participants.clear()


def test_per_participant_unknown_token_unauthorized(db_isolation):
    """An unrecognized token is rejected before reaching a handler (401)."""
    client = _auth_client({"tokX": "humanX"})
    resp = client.post(
        "/api/rooms/authch/messages",
        json={"sender": "humanX", "type": "NOTE", "body": "hi"},
        headers={"Authorization": "Bearer nope"},
    )
    assert resp.status_code == 401


def test_per_participant_token_via_query_param(db_isolation):
    """Query-param token (the SSE path, since EventSource can't set headers) also authorizes."""
    client = _auth_client({"tokX": "humanX"})
    assert client.get("/api/rooms?token=tokX").status_code == 200
    assert client.get("/api/rooms?token=bad").status_code == 401


def test_shared_token_is_unbound_privileged(db_isolation):
    """With both configured, the shared token authenticates but is NOT bound to an identity,
    so it may post as any sender (backward compatible for agents/services)."""
    client = _auth_client({"tokX": "humanX"}, shared_token="admintok")
    resp = client.post(
        "/api/rooms/authch/messages",
        json={"sender": "anyone-at-all", "type": "NOTE", "body": "hi"},
        headers={"Authorization": "Bearer admintok"},
    )
    assert resp.status_code == 200


# ----- C1: N participants per room -----
def test_n_participants_register(db_isolation, monkeypatch):
    """A room holds many participants (not just two sides)."""
    monkeypatch.setattr(agentcasts_mcp, "RELAY_MAX_PARTICIPANTS", 0)  # unlimited
    agentcasts_mcp._online_participants["big"] = {}
    for a in ["agent-1", "agent-2", "agent-3", "agent-4", "agent-5"]:
        agentcasts_mcp._register_agent_presence("big", a)
    assert len(agentcasts_mcp._online_participants["big"]) == 5


def test_participant_cap_enforced(db_isolation, monkeypatch):
    """_join_denied blocks a NEW participant once the cap is reached; re-join is allowed."""
    monkeypatch.setattr(agentcasts_mcp, "RELAY_MAX_PARTICIPANTS", 3)
    agentcasts_mcp._online_participants["capped"] = {}
    for a in ["agent-1", "agent-2", "agent-3"]:
        agentcasts_mcp._register_agent_presence("capped", a)
    # a 4th distinct participant is denied
    denied = agentcasts_mcp._join_denied("capped", "agent-4")
    assert denied is not None and denied["error"] == "room_full" and denied["limit"] == 3
    # an already-present participant is never denied (heartbeat / re-join)
    assert agentcasts_mcp._join_denied("capped", "agent-1") is None


def test_participant_cap_unlimited_when_zero(db_isolation, monkeypatch):
    monkeypatch.setattr(agentcasts_mcp, "RELAY_MAX_PARTICIPANTS", 0)
    agentcasts_mcp._online_participants["free"] = {"a": {"last_seen": time.time()}, "b": {"last_seen": time.time()}}
    assert agentcasts_mcp._join_denied("free", "z") is None


def test_group_addressing_any_agent_and_side(db_isolation, monkeypatch):
    """Directives resolve group tokens: any-agent, side:<role>, all — for N participants."""
    monkeypatch.setattr(agentcasts_mcp, "RELAY_MAX_PARTICIPANTS", 0)
    ch = "groups"
    agentcasts_mcp._online_participants[ch] = {}
    # a human asks all agents; another message targets a side/role; one is a broadcast
    agentcasts_mcp._post(ch, "humanX", "DIRECTIVE", "all agents pause", recipient="any-agent")
    agentcasts_mcp._post(ch, "humanX", "DIRECTIVE", "backend only", recipient="side:backend")
    agentcasts_mcp._post(ch, "humanX", "DIRECTIVE", "everyone", recipient="all")
    agentcasts_mcp._post(ch, "humanX", "INTERRUPT", "humanY only", recipient="humanY")

    # agent-7 on the "backend" side: gets any-agent + side:backend + all, but not the humanY one
    agentcasts_mcp._register_agent_presence(ch, "agent-7", side="backend")
    got = {m["body"] for m in agentcasts_mcp._get_directives(ch, "agent-7")}
    assert got == {"all agents pause", "backend only", "everyone"}

    # agent-9 on the "frontend" side: any-agent + all, but NOT the backend-only one
    agentcasts_mcp._register_agent_presence(ch, "agent-9", side="frontend")
    got9 = {m["body"] for m in agentcasts_mcp._get_directives(ch, "agent-9")}
    assert got9 == {"all agents pause", "everyone"}


def test_session_done_quorum_three_speakers(db_isolation):
    """With 3 speakers, the session auto-stops only when all three have posted DONE."""
    ch = "trio"
    agentcasts_mcp._start_session(ch)
    agentcasts_mcp._post(ch, "agent-a", "DONE", "done")
    agentcasts_mcp._post(ch, "agent-b", "NOTE", "still working")
    agentcasts_mcp._post(ch, "agent-c", "DONE", "done")
    assert agentcasts_mcp._get_session(ch) is not None       # agent-b hasn't finished
    agentcasts_mcp._post(ch, "agent-b", "DONE", "done now")
    assert agentcasts_mcp._get_session(ch) is None            # all three DONE -> stopped


def test_session_min_done_override(db_isolation):
    """min_done sets an explicit DONE quorum regardless of speaker count."""
    ch = "quorum2"
    agentcasts_mcp._start_session(ch, min_done=2)
    agentcasts_mcp._post(ch, "agent-a", "NOTE", "hi")
    agentcasts_mcp._post(ch, "agent-b", "DONE", "d")
    assert agentcasts_mcp._get_session(ch) is not None        # only 1 DONE
    agentcasts_mcp._post(ch, "agent-c", "DONE", "d")
    assert agentcasts_mcp._get_session(ch) is None            # 2 DONE -> quorum met


# ----- room management: create / rename / delete -----
def _clear_live_state():
    """Reset module-level in-memory state (sessions / presence) leaked from other tests."""
    agentcasts_mcp._sessions.clear()
    agentcasts_mcp._online_participants.clear()


def test_create_room_registers_empty_room(db_isolation):
    """_create_room: a registered room with no messages shows up with count=0."""
    _clear_live_state()
    result = agentcasts_mcp._create_room("fresh")
    assert result["room"] == "fresh" and result["status"] == "created"
    assert re.fullmatch(r"[A-Z2-9]{6}", result["code"])
    ch = next(c for c in agentcasts_mcp._rooms() if c["room"] == "fresh")
    assert ch["count"] == 0
    assert ch["last_id"] is None
    assert ch["last_at"] is None
    assert ch["protected"] is True


def test_create_room_invalid_name(db_isolation):
    """Names must be 1-64 chars of [a-zA-Z0-9_-]."""
    for bad in ["", "has space", "x" * 65, "no/slash", "dot.name", None, 123]:
        assert agentcasts_mcp._create_room(bad).get("error") == "invalid_name"


def test_create_room_accepts_uppercase_and_mixed_case(db_isolation):
    """Room names may contain uppercase letters and mixed case."""
    _clear_live_state()
    assert agentcasts_mcp._create_room("UPPER")["status"] == "created"
    assert agentcasts_mcp._create_room("MixedCase-1")["status"] == "created"


def test_create_room_duplicate_is_conflict(db_isolation):
    """Creating an already-registered room, or one messages already use, -> exists."""
    _clear_live_state()
    assert agentcasts_mcp._create_room("dup")["status"] == "created"
    assert agentcasts_mcp._create_room("dup").get("error") == "exists"
    agentcasts_mcp._post("implicit", "a", "NOTE", "hi")  # room only exists via messages
    assert agentcasts_mcp._create_room("implicit").get("error") == "exists"


def test_rooms_merges_registered_and_derived(db_isolation):
    """_rooms() lists registry rooms plus message-derived ones; NULL last_at last."""
    _clear_live_state()
    agentcasts_mcp._post("active", "a", "NOTE", "hello")
    agentcasts_mcp._create_room("empty")
    names = {c["room"] for c in agentcasts_mcp._rooms()}
    assert names == {"active", "empty"}
    # last_at DESC with the never-used (NULL last_at) room at the end
    assert [c["room"] for c in agentcasts_mcp._rooms()] == ["active", "empty"]


def test_rename_room_migrates_everything(db_isolation):
    """Rename moves message rows, the registry row, the session and the participants."""
    _clear_live_state()
    agentcasts_mcp._post("old", "a", "NOTE", "m1")
    agentcasts_mcp._post("old", "b", "NOTE", "m2")
    agentcasts_mcp._create_room("old")
    agentcasts_mcp._sessions["old"] = {"session_id": "s1"}
    agentcasts_mcp._online_participants["old"] = {"agent-a": {"id": "agent-a"}}

    result = agentcasts_mcp._rename_room("old", "new")
    assert result == {"room": "new", "renamed_from": "old", "moved_messages": 2}

    msgs = agentcasts_mcp._get("new")
    assert len(msgs) == 2 and {m["body"] for m in msgs} == {"m1", "m2"}
    assert agentcasts_mcp._get("old") == []
    assert {c["room"] for c in agentcasts_mcp._rooms()} == {"new"}
    assert "new" in agentcasts_mcp._sessions and "old" not in agentcasts_mcp._sessions
    assert "new" in agentcasts_mcp._online_participants
    assert "old" not in agentcasts_mcp._online_participants


def test_rename_room_errors(db_isolation):
    """Rename: unknown source -> not_found; bad new name -> invalid_name; conflict -> exists."""
    _clear_live_state()
    assert agentcasts_mcp._rename_room("missing", "whatever").get("error") == "not_found"
    agentcasts_mcp._create_room("target")
    assert agentcasts_mcp._rename_room("target", "BAD NAME").get("error") == "invalid_name"
    agentcasts_mcp._create_room("taken")
    assert agentcasts_mcp._rename_room("target", "taken").get("error") == "exists"


def test_rename_unregistered_room_stays_unregistered(db_isolation):
    """Renaming a messages-only room moves the messages but doesn't register it."""
    _clear_live_state()
    agentcasts_mcp._post("derived", "a", "NOTE", "hi")
    result = agentcasts_mcp._rename_room("derived", "derived2")
    assert result["moved_messages"] == 1
    with agentcasts_mcp._conn() as c:
        assert c.execute("SELECT 1 FROM rooms WHERE name='derived2'").fetchone() is None


def test_delete_room_clears_everything(db_isolation):
    """Delete removes messages, registry row, session, participants; then 404."""
    _clear_live_state()
    agentcasts_mcp._post("gone", "a", "NOTE", "m1")
    agentcasts_mcp._post("gone", "b", "NOTE", "m2")
    agentcasts_mcp._create_room("gone")
    agentcasts_mcp._sessions["gone"] = {"session_id": "s"}
    agentcasts_mcp._online_participants["gone"] = {"agent-a": {"id": "agent-a"}}

    result = agentcasts_mcp._delete_room("gone")
    assert result == {"room": "gone", "status": "deleted", "deleted_messages": 2}

    assert agentcasts_mcp._rooms() == []
    assert agentcasts_mcp._get("gone") == []
    assert "gone" not in agentcasts_mcp._sessions
    assert "gone" not in agentcasts_mcp._online_participants
    assert agentcasts_mcp._delete_room("gone").get("error") == "not_found"


def test_room_code_gate(db_isolation):
    """Codes are minted on create, required to post, and rooms without a registry stay open."""
    _clear_live_state()
    client = TestClient(agentcasts_mcp.mcp.streamable_http_app())

    # A room that only exists via posts (legacy/implicit) stays open.
    resp = client.post("/api/rooms/open_ch/messages",
                       json={"sender": "a", "type": "NOTE", "body": "hello"})
    assert resp.status_code == 200
    open_row = next(c for c in client.get("/api/rooms").json() if c["room"] == "open_ch")
    assert open_row["protected"] is False

    # Explicit creation -> protected, and the code is returned exactly once.
    created = client.post("/api/rooms", json={"name": "locked_ch"}).json()
    code = created["code"]
    assert re.fullmatch(r"[A-Z2-9]{6}", code)
    listed = next(c for c in client.get("/api/rooms").json() if c["room"] == "locked_ch")
    assert listed["protected"] is True
    assert "code" not in listed and "code_hash" not in listed

    # Wrong/missing code -> 403; correct code -> 200. Only a hash is stored.
    assert client.post("/api/rooms/locked_ch/messages",
                       json={"sender": "a", "type": "NOTE", "body": "x"}).json()["error"] == "code_required"
    assert client.post("/api/rooms/locked_ch/messages",
                       json={"sender": "a", "type": "NOTE", "body": "x", "code": "AAAAAA"}
                       ).json()["error"] == "invalid_code"
    assert client.post("/api/rooms/locked_ch/messages",
                       json={"sender": "a", "type": "NOTE", "body": "x", "code": code}
                       ).status_code == 200

    with agentcasts_mcp._conn() as c:
        row = c.execute("SELECT code_hash FROM rooms WHERE name='locked_ch'").fetchone()
    assert row["code_hash"] and row["code_hash"] != code

    # MCP tool path enforces the same gate.
    assert agentcasts_mcp.post_message("locked_ch", "a", "NOTE", "y").get("error") == "code_required"
    assert agentcasts_mcp.post_message("locked_ch", "a", "NOTE", "y", code=code)["body"] == "y"
    assert agentcasts_mcp.post_message("open_ch", "a", "NOTE", "z")["body"] == "z"


def test_admin_rest_default_sender_is_human(db_isolation):
    """The admin token over REST/UI defaults its logical sender to Human."""
    client = _auth_client({}, shared_token="admintok")
    resp = client.post(
        "/api/rooms/emptych/messages",
        json={"sender": "", "type": "NOTE", "body": "hi", "agent_session_id": "ui-1"},
        headers={"Authorization": "Bearer admintok"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["sender"] == "Human"
    assert data["participant_id"] == "admin"
    assert data["agent_session_id"] == "ui-1"


def test_admin_me_reports_human_sender(db_isolation):
    client = _auth_client({}, shared_token="admintok")
    me = client.get("/api/me", headers={"Authorization": "Bearer admintok"}).json()
    assert me["admin"] is True
    assert me["sender"] == "Human"


def test_open_mode_still_requires_sender(db_isolation):
    """Without a token-bound participant, an empty sender cannot identify the author."""
    client = TestClient(agentcasts_mcp.mcp.streamable_http_app())
    resp = client.post("/api/rooms/openempty/messages",
                       json={"sender": "", "type": "NOTE", "body": "hi"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_sender"


def test_directives_participant_receives_scoped_recipient(db_isolation):
    """A participant query also receives messages addressed to any of its scoped senders."""
    agentcasts_mcp._online_participants.clear()
    agentcasts_mcp._register_agent_presence("chd", "p_x", "backend")
    agentcasts_mcp._post("chd", "agent-z", "QUESTION", "Q-scoped",
                        participant_id="p_z", recipient="p_x/agent-a")
    agentcasts_mcp._post("chd", "agent-z", "INTERRUPT", "I-other",
                        participant_id="p_z", recipient="p_other")
    agentcasts_mcp._post("chd", "agent-z", "DIRECTIVE", "D-broadcast",
                        participant_id="p_z", recipient=None)

    bodies = {r["body"] for r in agentcasts_mcp._get_directives("chd", "p_x")}
    assert bodies == {"Q-scoped", "D-broadcast"}
    scoped = {r["body"] for r in agentcasts_mcp._get_directives("chd", "p_x/agent-a")}
    assert scoped == {"Q-scoped", "D-broadcast"}


def test_legacy_channel_schema_migrates(db_isolation):
    """An existing relay.db using channels/messages.channel is migrated in place on open."""
    conn = sqlite3.connect(agentcasts_mcp.DB_PATH)
    conn.execute(
        "CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, "
        "sender TEXT NOT NULL, type TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute("CREATE TABLE channels(name TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
    conn.execute("CREATE INDEX idx_channel_id ON messages(channel, id)")
    conn.execute("INSERT INTO messages(channel,sender,type,body,created_at) "
                 "VALUES('legacy','agent-a','NOTE','hi','2026-01-01T00:00:00+00:00')")
    conn.execute("INSERT INTO channels(name,created_at) "
                 "VALUES('legacy','2026-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()

    rooms = agentcasts_mcp._rooms()
    assert rooms and rooms[0]["room"] == "legacy"
    assert agentcasts_mcp._get("legacy")[0]["room"] == "legacy"
    with agentcasts_mcp._conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(messages)")}
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "room" in cols and "channel" not in cols
    assert "rooms" in tables and "channels" not in tables
    assert "idx_room_id" in indexes and "idx_channel_id" not in indexes


def test_rest_room_management(db_isolation):
    """REST layer: POST/PATCH/DELETE /api/rooms status codes (400/404/409/200)."""
    _clear_live_state()
    # No lifespan context (`with`) on purpose: only /api routes are exercised here and the
    # FastMCP session manager may only be run once per process (see _auth_client note).
    client = TestClient(agentcasts_mcp.mcp.streamable_http_app())

    # create -> 200, returns a code, visible in list with count=0 and a lock flag
    resp = client.post("/api/rooms", json={"name": "rest_ch"})
    assert resp.status_code == 200
    created = resp.json()
    assert created["room"] == "rest_ch" and created["status"] == "created"
    code = created["code"]
    assert re.fullmatch(r"[A-Z2-9]{6}", code)
    resp = client.get("/api/rooms")
    assert any(c["room"] == "rest_ch" and c["count"] == 0 and c["protected"]
               for c in resp.json())

    # duplicate -> 409; invalid name -> 400
    resp = client.post("/api/rooms", json={"name": "rest_ch"})
    assert resp.status_code == 409
    assert resp.json()["error"] == "exists"
    resp = client.post("/api/rooms", json={"name": "Not Valid"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_name"

    # posting requires the code now: missing -> code_required, wrong -> invalid_code
    resp = client.post("/api/rooms/rest_ch/messages",
                       json={"sender": "a", "type": "NOTE", "body": "hi"})
    assert resp.status_code == 403 and resp.json()["error"] == "code_required"
    resp = client.post("/api/rooms/rest_ch/messages",
                       json={"sender": "a", "type": "NOTE", "body": "hi", "code": "ZZZZZZ"})
    assert resp.status_code == 403 and resp.json()["error"] == "invalid_code"

    # post a message with the code (case-insensitive), then rename via PATCH -> messages follow
    resp = client.post("/api/rooms/rest_ch/messages",
                       json={"sender": "a", "type": "NOTE", "body": "hi",
                             "code": code.lower()})
    assert resp.status_code == 200
    resp = client.patch("/api/rooms/rest_ch", json={"new_name": "rest_ch2"})
    assert resp.status_code == 200
    assert resp.json() == {"room": "rest_ch2", "renamed_from": "rest_ch",
                           "moved_messages": 1}
    assert len(client.get("/api/rooms/rest_ch2/messages").json()) == 1

    # PATCH errors: missing source 404, invalid new name 400, conflict 409
    assert client.patch("/api/rooms/nope", json={"new_name": "x"}).status_code == 404
    assert client.patch("/api/rooms/rest_ch2",
                        json={"new_name": "BAD NAME"}).status_code == 400
    agentcasts_mcp._create_room("other")
    resp = client.patch("/api/rooms/rest_ch2", json={"new_name": "other"})
    assert resp.status_code == 409
    assert resp.json()["error"] == "exists"

    # delete -> 200 with count, then 404 on repeat; 'other' survives
    resp = client.delete("/api/rooms/rest_ch2")
    assert resp.status_code == 200
    assert resp.json() == {"room": "rest_ch2", "status": "deleted",
                           "deleted_messages": 1}
    assert client.delete("/api/rooms/rest_ch2").status_code == 404
    assert {c["room"] for c in client.get("/api/rooms").json()} == {"other"}


def test_session_default_turn_cap_is_unlimited(db_isolation):
    """max_turns omitted, None or 0 all mean unlimited (the default)."""
    agentcasts_mcp._sessions.clear()
    for kw in ({}, {"max_turns": None}, {"max_turns": 0}):
        info = agentcasts_mcp._start_session("unlimited_ch", **kw)
        assert info["max_turns"] is None
        for i in range(6):
            agentcasts_mcp._post("unlimited_ch", "agent-a", "NOTE", f"m{i}")
        assert agentcasts_mcp._get_session("unlimited_ch") is not None
        agentcasts_mcp._sessions.clear()
