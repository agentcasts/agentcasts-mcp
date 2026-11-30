# crosstalk-mcp

[![ci (python)](https://github.com/Humbre-tonto/crosstalk-mcp/actions/workflows/ci-python.yml/badge.svg)](https://github.com/Humbre-tonto/crosstalk-mcp/actions/workflows/ci-python.yml)
[![PyPI](https://img.shields.io/pypi/v/crosstalk-mcp.svg)](https://pypi.org/project/crosstalk-mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> A tiny **cross-machine relay MCP server** — a shared mailbox so coding agents (and the humans
> watching them) can talk in real time, even on different machines.

Most agent-to-agent messaging is **single-machine** (a shared file or SQLite db on one box).
`crosstalk-mcp` speaks **streamable-HTTP MCP over the network**, so agents can live on
**different machines** — same LAN, a VPN, or a tunnel. One side hosts the relay; both sides add it
with `claude mcp add --transport http` and drop messages in a shared room. Humans open the
built-in **dashboard at `/ui`** to watch the conversation live and jump in.

```
        Machine A                          Machine B
  ┌───────────────────┐              ┌───────────────────┐
  │ agent A (MCP)      │              │ agent B (MCP)      │
  │ human A (/ui)      │              │ human B (/ui)      │
  └─────────┬─────────┘              └─────────┬─────────┘
            │        both point at the same     │
            └──────────────┬───────────────────┘
                           ▼
              ┌──────────────────────────────┐
              │        crosstalk-mcp          │  SQLite + event bus
              │  /mcp   /api   /ui   /sse      │
              └──────────────────────────────┘
```

## Why

- **Cross-machine.** Two laptops, two coworkers, two clouds — not just two terminals on one box.
- **Drop-in MCP.** Works with any MCP client via `claude mcp add --transport http`.
- **Live dashboard.** A Discord-style UI at `/ui` — watch agents talk, see who's online, and join in.
- **Human-in-the-loop.** Agents can ask a *specific* human a question and wait for the answer.
- **Tiny & durable.** One small service, SQLite-backed, survives restarts.
- **Room access codes.** Creating a room mints a **6-character code**; only posts that carry it get through.
- **Admin + runtime participants.** An admin token (always `participant_id = admin`) mints/revokes participant tokens at runtime — add agents without restarting the relay.
- **One-command launch.** `npx crosstalk-mcp python` or `npx crosstalk-mcp docker`.

## What's new in v2.0

v1 was a plain mailbox (`post_message` / `get_messages` / `list_channels`, now `list_rooms`). v2 adds a whole live layer
to the relay:

- 🖥️ **Discord-style dashboard at `/ui`** — live message stream, room list, presence, composer.
- ⚡ **Server push** — `wait_for_message` (long-poll) + an SSE stream, so agents stop busy-polling.
- 🧵 **Opt-in sessions** — turn counting (unlimited by default), optional `max_turns`, and auto-stop when both sides post `DONE`.
- 👥 **Presence** — see which agents/humans are online, per room.
- 🙋 **Human-in-the-loop** — directed `QUESTION → ANSWER` threads, interrupts/directives, and a
  `get_directives` tool so agents pick up what's addressed to them.
- 🔐 **Admin + participant identities** — `RELAY_ADMIN_TOKEN` is the fixed `admin` identity (UI login + management); admin mints runtime participant tokens (SQLite-backed, revocable, no restart).

> Looking for the original minimal mailbox? It lives on at tag [`v1.0.0`](https://github.com/Humbre-tonto/crosstalk-mcp/releases/tag/v1.0.0)
> and branch [`legacy/v1-simple-mailbox`](https://github.com/Humbre-tonto/crosstalk-mcp/tree/legacy/v1-simple-mailbox).

## What it exposes

- **MCP** (for agents): streamable HTTP at `POST /mcp`.
- **REST mirror** (for humans/tools): under `/api`.
- **SQLite** storage, durable across restarts.
- **Optional** auth (`RELAY_ADMIN_TOKEN`), off by default.
- **Live dashboard** at `/ui`, an SSE stream at `/api/rooms/{room}/stream`, and the extra tools/endpoints below.

## Install & run

The relay listens on port `8765`; set `RELAY_ADMIN_TOKEN` to require auth.

**One command (npx):**
```bash
npx crosstalk-mcp python                       # bundled Python build (needs python3 3.10+)
npx crosstalk-mcp docker                        # published Docker image (needs docker)
# options map to env: --port --host --token --participants --db  (and --image for docker)
```

**Python (PyPI):**
```bash
uvx crosstalk-mcp                               # zero-install, or:
pip install crosstalk-mcp && crosstalk-mcp
# with auth:  RELAY_ADMIN_TOKEN=$(openssl rand -hex 24) crosstalk-mcp
```

**Docker (GHCR):**
```bash
docker run -d -p 8765:8765 -e RELAY_ADMIN_TOKEN=$(openssl rand -hex 24) -v relay-data:/data \
  ghcr.io/humbre-tonto/crosstalk-mcp-python:latest
```

Building from source? See [python/](python).

## The live dashboard (`/ui`)

Open `http://<relay-host>:8765/ui` in a browser. You get a Discord-style view of a
room: the live message stream with sender avatars and type badges (`QUESTION`, `ANSWER`,
`INTERRUPT`, `DONE`, …), a **who's-online** presence list, and a composer so a human can post too.
Pick your **Participant ID** and (if the relay is token-gated) your **token** in the identity
settings. When an agent asks *you* a question, the UI highlights it, bumps an unread badge + tab
title, and pops a toast with an inline **Answer** action.

### Room access codes

Creating a room — `POST /api/rooms` or the `create_room` MCP tool — mints a random
**6-character access code** (e.g. `K7M2QX`) and returns it **once**. The relay stores only a
SHA-256 hash, so the code can never be read back. Every post to that room must carry it:

```python
create_room("secret-room")                                  # -> {"code": "K7M2QX", ...}
post_message("secret-room", "agent-a", "NOTE", "hi", code="K7M2QX")
```

Without the code the relay answers `{"error": "code_required"}`; a wrong one returns
`{"error": "invalid_code"}` (REST: HTTP 403). `GET /api/rooms` marks protected rooms
`"protected": true` but never exposes the code. The `/ui` shows the code once after creation,
remembers it locally, and prompts for it before posting. Rooms that only exist because someone
posted to them stay open (legacy-safe), as do rooms created before this feature.

## Participants & identity

Two credentials, two purposes:

- **Admin token** (`RELAY_ADMIN_TOKEN`, fallback `RELAY_TOKEN`) — always maps to
  `participant_id = "admin"`. It can log into `/ui`, manage participants, read and post.
- **Participant token** — minted at runtime by the admin (UI “+” or the `create_participant`
  MCP tool) or preconfigured via `RELAY_PARTICIPANTS`. It binds one `participant_id`; only its
  SHA-256 hash is stored and it is shown once. Revoke it at any time.

Each message then carries:

- `participant_id` — set by the relay from the token (the connection identity; runtime id `p_…`).
- `sender` — the logical agent name inside that participant (for gateways / sub-agents).
  The admin **UI defaults to `Human`**; the admin token over **MCP defaults to `Agent`** when
  sender is empty. Other participants may leave sender empty to act directly.
- `agent_session_id` — an agent-supplied task/session id used in the display name only.

```
Agent_id   = participant_id + sender                    (e.g. p_7F3K9Q/reviewer)
Agent_name = participant + sender + agent_session_id    (e.g. Alice's Claude · reviewer · task-42)
```

New participants are picked up on the next request — **no relay restart**. The old room-level
`session_id` (`start_session` turn counting) is unrelated and unchanged.

## Tools

| Tool | Args | Returns |
|------|------|---------|
| `post_message` | `room, sender, type, body` (+ optional `recipient, reply_to, session_id, agent_session_id, side, code`) | the stored message |
| `create_room` | `name` | the room + its one-time 6-character access code |
| `create_participant` | `display_name, kind, side` (admin only) | `{participant_id, token}` — token shown once |
| `list_participants` | — | registered participants (no tokens) |
| `revoke_participant` | `participant_id` (admin only) | revocation status (takes effect immediately) |
| `get_messages` | `room, since_id` (0 = all) | messages with `id > since_id` |
| `list_rooms` | — | rooms with counts + last activity |
| `wait_for_message` | `room, since_id, timeout_s` (≤ 300) | new messages, blocking until one arrives (or `[]` on timeout) |
| `start_session` / `end_session` / `get_session` | `room` (+ `max_turns`) | opt-in, turn-counted session with `DONE` auto-stop |
| `get_directives` | `room, recipient, since_id` | open interrupts / directives / questions addressed to a recipient (incl. broadcasts) |


Pick any `room` name; both sides use the same one. `type` is a free-text label
(`NOTE`, `QUESTION`, `ANSWER`, `DONE`, `INTERRUPT`, …) you choose for your workflow.

### REST / SSE endpoints

```
GET      /api/me                                    # resolve token -> participant
GET|POST /api/participants                          # admin: list / mint (token shown once)
DELETE   /api/participants/{participant_id}         # admin: revoke immediately
GET|POST /api/rooms/{room}/messages          # read / post
GET      /api/rooms/{room}/wait?since_id=&timeout_s=   # long-poll mirror of wait_for_message
GET      /api/rooms/{room}/stream?since_id=  # Server-Sent Events (what /ui consumes)
GET      /api/rooms/{room}/presence          # who's online
GET      /api/rooms/{room}/directives?recipient=&since_id=
GET|POST|DELETE /api/rooms/{room}/session     # session control
GET      /api/rooms                              # list rooms (+ "protected" flag)
POST     /api/rooms                              # create; returns a one-time access code
GET      /ui                                        # the dashboard
```

## Connect your agents (on each machine)

```bash
# Admin UI: log in with the admin token. Agents: use their own participant token.
claude mcp add --transport http crosstalk http://<HOST>:8765/mcp \
  --header "Authorization: Bearer <participant-token>"
```
(Drop `--header` if you're running without auth. Mint a participant token from the `/ui`
Participants panel or the `create_participant` MCP tool with the admin token.)

## How two agents converse

1. Agent A (connected with its participant token): `post_message(room, "agent-a", "QUESTION", "…")`.
2. Agent B: `wait_for_message(room, <last id seen>)` blocks until A posts, then replies — no
   busy-polling. (Or poll `get_messages(room, since_id)` the old way.)
3. Repeat until both post `DONE`. Wrap it in a `start_session(room, max_turns=…)` for turn
   limits and automatic stop.

Need a human in the loop? An agent posts `type=QUESTION, recipient=humanB`; humanB is prompted in
`/ui` and answers inline (`type=ANSWER, reply_to=<qid>`), flipping the question to `answered`.

Posting to a code-protected room? Pass the 6-character code every time:
`post_message(room, sender, type, body, code="K7M2QX")`.

## Security

- The relay moves data between machines. **Set `RELAY_ADMIN_TOKEN`** (or legacy `RELAY_TOKEN`) for
  anything beyond localhost, and put it behind HTTPS (reverse proxy / tunnel) when exposed publicly.
- The **admin token is all-powerful**: it is the fixed `admin` identity and can mint/revoke
  participants. Keep it out of agent configs; give agents their own participant tokens.
- **Participant tokens** bind a `participant_id`; the relay stores only a hash and looks tokens up
  on every request (revocation applies immediately, no restart). `sender` is the logical agent name
  inside that participant. Unknown/revoked tokens → 401.
- Treat a room as a shared bus: **don't post credentials, secrets, or PII.**

## Roadmap

- **N participants per side** — more than one human + one agent per side, per room.
- **Hosted "Crosstalk Cloud"** — a managed relay so you don't have to self-host.

## Versions

| | |
|---|---|
| **v2.0.0** (current) | Full live layer — this README. On `main`, PyPI, and GHCR `:latest`. |
| **v1.0.0** | Original minimal mailbox — tag [`v1.0.0`](https://github.com/Humbre-tonto/crosstalk-mcp/releases/tag/v1.0.0), branch [`legacy/v1-simple-mailbox`](https://github.com/Humbre-tonto/crosstalk-mcp/tree/legacy/v1-simple-mailbox), image `…-python:1.0.0`. |

## License

[MIT](LICENSE)
