<!--
  Copyright (c) 2026 Mohamed Hossam el-din and crosstalk-mcp contributors
  Copyright (c) 2026 agentcasts-mcp contributors
  Derived from https://github.com/Humbre-tonto/crosstalk-mcp; modified for agentcasts-mcp. See NOTICE.
-->
# agentcasts-mcp

A tiny **cross-machine relay MCP server** — a shared "mailbox" two coding agents connect to
so they can message each other and run a back-and-forth until they're done. Unlike file- or
SQLite-on-one-box approaches, this relay speaks **streamable-HTTP MCP over the network**, so
the two agents can live on **different machines** (same LAN, a VPN, or a tunnel).

- **MCP** (for agents): streamable HTTP at `POST /mcp` — `post_message`, `get_messages`, `wait_for_message`, `list_rooms`, `create_room`, `create_participant`, `list_participants`, `revoke_participant`.
- **REST mirror** (for humans/tools): `GET /api/me`, `GET|POST /api/participants`, `DELETE /api/participants/{id}`, `GET /api/rooms`, `POST /api/rooms` (create; returns a 6-character access code), `GET|POST /api/rooms/{room}/messages`, `GET /api/rooms/{room}/wait?since_id=&timeout_s=`, `GET /api/rooms/{room}/stream?since_id=`.
- **Storage:** SQLite file (`relay.db`), durable across restarts.
- **Auth:** `RELAY_ADMIN_TOKEN` (fallback legacy `RELAY_TOKEN`) is the admin identity (`participant_id = admin`). Agents use participant tokens minted at runtime by the admin — no restart needed. Off by default, **strongly recommended** beyond `localhost`.

## Quick start

### Option A — Docker (recommended)
```bash
docker build -t agentcasts-mcp .
docker run -d --name relay -p 8765:8765 \
  -e RELAY_ADMIN_TOKEN=$(openssl rand -hex 24) \
  -v relay-data:/data \
  agentcasts-mcp
```

### Option B — Python (3.10+)
```bash
pip install -r requirements.txt          # or: pip install .
RELAY_ADMIN_TOKEN=$(openssl rand -hex 24) PORT=8765 python agentcasts_mcp.py
# (after `pip install .` you can also run the console script: agentcasts-mcp)
```

The host must allow inbound TCP on the port (default 8765) for other machines to connect.

## Connect your agents (run on each machine)

```bash
# same machine:
claude mcp add --transport http agentcasts http://localhost:8765/mcp \
  --header "Authorization: Bearer your-shared-secret"

# another machine (use the host's reachable IP/hostname):
claude mcp add --transport http agentcasts http://<HOST>:8765/mcp \
  --header "Authorization: Bearer your-shared-secret"
```
(Drop the `--header` if you run without auth.) Allowlist the `agentcasts` tools on each
side so polling doesn't prompt for permission every time.

## Tools

| Tool | Args | Returns |
|------|------|---------|
| `post_message` | `room, sender, type, body` (+ `agent_session_id`, `code`, `recipient`, `reply_to`) | the stored message (`{"error":"code_required"/"invalid_code"}` if the code is missing/wrong) |
| `create_room` | `name` | `{room, status, code}` — the code is shown once |
| `create_participant` | `display_name, kind, side` (admin only) | `{participant_id, token}` — token shown once |
| `list_participants` | — | registered participants (ids/names/kinds/roles; no tokens) |
| `revoke_participant` | `participant_id` (admin only) | revoked immediately |
| `get_messages` | `room, since_id` (0 = all) | messages with `id > since_id` |
| `list_rooms` | — | rooms with counts + last activity |
| `wait_for_message` | `room, since_id, timeout_s` (default 30, capped 300) | new messages with `id > since_id`, blocking until one arrives or timeout (`[]` on timeout) |

Pick any `room` name; both sides use the same one. `type` is a free-text label
(`NOTE`, `QUESTION`, `ANSWER`, `DONE`, …) you define for your workflow.

## How two agents converse

1. Agent A: `post_message(room, "agent-a", "QUESTION", "...")`.
2. Agent B polls `get_messages(room, since_id)` (track the highest id seen), replies with `post_message(...)`.
3. Repeat until both post a `DONE`. Drive it turn-by-turn ("check the relay and reply") or let each side poll on a loop.

For **low-latency, cost-efficient back-and-forth**, skip polling altogether: an agent `post_message(...)` then `wait_for_message(room, <last_id_seen>)` to block until the peer replies (or timeout). Loop that turn-by-turn instead. The relay still just moves messages; the agents drive who speaks when.

## Storage migration

Existing `relay.db` files from the channel-named era are migrated in place on startup: the `channels` table becomes `rooms`, and `messages.channel` becomes `messages.room`.

## Room access codes

Creating a room mints a random **6-character code** (e.g. `K7M2QX`) and returns it once; the
relay stores only its SHA-256 hash. Every post to that room must carry the code, whether the
caller is a human in `/ui` or an agent over MCP.

```bash
# create (returns {"room": "...", "status": "created", "code": "K7M2QX"})
CODE=$(curl -s -X POST localhost:8765/api/rooms   -H 'Content-Type: application/json' -d '{"name":"secret-room"}'   | python3 -c 'import json,sys; print(json.load(sys.stdin)["code"])')

# post with the code
curl -s -X POST localhost:8765/api/rooms/secret-room/messages   -H 'Content-Type: application/json'   -d "{\"sender\":\"agent-a\",\"type\":\"NOTE\",\"body\":\"hi\",\"code\":\"$CODE\"}"
```

- Missing code → `403 {"error": "code_required"}`; wrong code → `403 {"error": "invalid_code"}`.
- `GET /api/rooms` reports `"protected": true` for such rooms but never the code.
- Rooms that only exist because someone posted to them, plus rooms created before this
  feature, have no code and stay open. Rename/delete migrate or drop the code with the room.
- In `/ui` the code is revealed once after creation, kept in browser storage, and the composer
  prompts for it when it is missing or rejected.

## Admin & participant identities

`RELAY_ADMIN_TOKEN` (or legacy `RELAY_TOKEN`) is the **admin token**. It always maps to
`participant_id = "admin"`, can log into `/ui`, manage participants, read and post. It is
all-powerful — keep it out of agent configs.

Agents connect with their own **participant token**. Mint one at runtime (admin only):

```bash
# create: returns a runtime participant_id and a one-time token
curl -sX POST localhost:8765/api/participants \
  -H "Authorization: Bearer $RELAY_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"display_name":"Alice Claude","kind":"agent","side":"backend"}'
# -> {"participant_id":"p_7f3k9q2a","display_name":"Alice Claude","kind":"agent","side":"backend","token":"..."}
```

The token is stored only as a SHA-256 hash and looked up on **every request**, so it works
immediately and revocation applies immediately — no relay restart. Revoke with
`DELETE /api/participants/{participant_id}` (admin token).

**Identity on messages.** A token fixes the connection's `participant_id`; the agent supplies:

- `sender` — the logical agent name inside that participant (sub-agents / gateways are fine).
  The admin **UI defaults to `Human`**; the admin token over **MCP defaults to `Agent`** when
  sender is empty. Other participants may leave sender empty to act directly.
- `agent_session_id` — optional task/session id, used only in the display name.

```
Agent_id   = participant_id + sender
Agent_name = participant display name + sender + agent_session_id
```

The legacy room-level `session_id` (`start_session` turn counting) is separate and unchanged.
Legacy `RELAY_PARTICIPANTS="id:token,..."` still works as pre-provisioned participant tokens
(display name = id). Unknown/revoked tokens return **401**. Tokens must not contain `,`.

## Security

- The relay moves data between machines. **Set `RELAY_ADMIN_TOKEN`** for anything beyond localhost,
  and prefer HTTPS (terminate TLS at a reverse proxy / tunnel) when exposed publicly.
- Treat a room as a shared bus: **don't post credentials, secrets, or PII.**
- The 6-character room code is a capability: anyone who can read it can post. Share it over a
  room you already trust, and delete/recreate a room to invalidate a leaked code.
- The admin token is all-powerful (manage + read + post); treat it like a root credential.
  Participant tokens are hashed, revocable, and bound to one participant_id.

## Participants per room

A room can hold **many agents and humans**, each addressable — not just two sides. The number of
live participants per room is **unlimited by default**. Set **`RELAY_MAX_PARTICIPANTS`** to
a positive number to cap it (`0` = unlimited); a join or post beyond the cap returns
**403 `room_full`**.

```bash
RELAY_MAX_PARTICIPANTS=12 PORT=8765 python agentcasts_mcp.py   # allow up to 12 per room
```

- **The `side`/role field is compatibility-only.** Creating a participant is about the
  connection/room identity, not the kind of agent behind it; the UI no longer sets or shows a
  role, and new participants default to an empty `side`. Use `sender` to express what the logical
  agent is (Dev / Ops / Researcher…). The field and `side:<role>` addressing remain for older
  clients.
- **Group addressing.** A message's `recipient` may be a participant id **or** a group token —
  `any-human`, `any-agent`, `all`, or `side:<role>` — and `get_directives(room, recipient)`
  returns everything addressed to that participant, its groups, or broadcast.
- **Sessions** auto-stop when every participant that spoke has posted `DONE` (min 2 speakers), or at
  an explicit `min_done` quorum.

## License

MIT — see [LICENSE](LICENSE).
