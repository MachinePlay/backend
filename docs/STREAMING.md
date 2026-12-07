# Game streaming

How a move gets from an engine to a browser, what breaks on the way, and what we
do about it. Read this before touching `app/streaming/`,
`app/games/lifecycle.py`, `app/runners/` (`connections.py`, `session.py`,
`dispatch.py`), or the runner's `client.py` / `game.py`.

- [1. The shape](#1-the-shape)
- [2. Who owns what](#2-who-owns-what)
- [3. The protocols](#3-the-protocols)
- [4. Scheduling](#4-scheduling)
- [5. Decisions](#5-decisions)
- [6. What happens when things fail](#6-what-happens-when-things-fail)
- [7. Known bugs](#7-known-bugs)
- [8. Deploying today](#8-deploying-today)
- [9. Plan](#9-plan)
- [10. Open questions](#10-open-questions)

Sections 1–8 describe the code as of phase 0 (2026-12-08, runner 0.4.0). Section 9's
phases 1 and 2 are not built. Evidence is marked: **[ran]** reproduced on
a local stack, **[prod]** seen in the production journal, **[read]** from reading
the code only, as is anything unmarked.

## 1. The shape

```mermaid
flowchart LR
    subgraph browsers [Browsers]
        B1[Game page]
        B2[Home / tournament]
        B3[Runner pages]
    end

    subgraph backend [Backend: one process, one event loop]
        direction TB
        SSE[SSE endpoints]
        BUS[In-memory buses<br/>LiveGame · LiveStream · RunnerStream]
        SESS[Runner session<br/>one per WebSocket]
        SCHED[Scheduling<br/>games · tournaments]
    end

    DB[(MongoDB)]

    subgraph runner [Runner machine]
        direction TB
        CL[client.py]
        G[game.py<br/>one task per game]
        FC[fastchess<br/>clocks and rules]
        LOG[/trace log · PGN/]
        E1[White container]
        E2[Black container]
        CL --- G
        G -->|spawns| FC
        FC <-->|UCI| E1
        FC <-->|UCI| E2
        FC -->|writes| LOG
        LOG -->|tailed| G
    end

    B1 & B2 & B3 -->|subscribe| SSE
    SSE -.->|events| B1 & B2 & B3
    BUS --> SSE
    SESS -->|1 persist| DB
    SESS -->|2 publish| BUS
    SCHED <--> DB
    SCHED -->|commands| SESS
    CL <-->|WebSocket, dialed by the runner| SESS
```

Three things to keep in mind:

1. **The network is never inside the game loop.** fastchess runs on the runner's
   machine, keeps both clocks and applies the rules. The backend and the browser
   only watch. A dropped socket cannot change a move, a clock or a result.
2. **The trace log is the game.** The runner doesn't play chess; it tails
   fastchess's log and translates it into events.
3. **The database is the truth; memory is a cache of it.** Every move is persisted
   *before* it is published, so a subscriber that starts late can always be
   caught up from Mongo.

## 2. Who owns what

Most reliability questions here are the question "this state lives in *X*; what
kills *X*?"

| State | Lives in | Dies with |
| --- | --- | --- |
| Moves, evals, score, clocks, result, status | Mongo `Game` | nothing here |
| Game queue (`PENDING` games) | Mongo `Game` | nothing here |
| Runner identity, owner, name | Mongo `Runner`, `runner.json` on the runner | nothing here |
| Online flag, slots in use, unsent commands | `RunnerConnection` (backend memory) | **the socket** |
| Subscriber queues, UCI tail, live-board set | `LiveGame` / `LiveStream` (backend memory) | the backend process |
| Runner's table of games, free slots, unsent events | locals of `connect_backend_ws` | **the socket** |
| fastchess process and containers | game task on the runner | **the socket** |
| Trace log, PGN | a temp directory on the runner | the game task |

The four lines in bold are one design choice, and the root of most of section 6:
**a game lives exactly as long as the WebSocket it was started on.** Point 1
above says it doesn't have to.

What survives what, today (✅ survives, 🔁 tournament game restarts from move 1,
❌ lost):

| | Tournament game | Single game | Open game page |
| --- | --- | --- | --- |
| Frontend deploy | ✅ | ✅ | ✅ |
| Browser drops its network | ✅ | ✅ | ✅ reconnects |
| Backend restart | 🔁 | ❌ | ❌ frozen, or "ended" |
| Runner's network blips | 🔁 | ❌ | ❌ "aborted", no link to the replay |
| Runner restart | 🔁 | ❌ | ❌ same |

## 3. The protocols

### Life of a game

```mermaid
sequenceDiagram
    autonumber
    participant U as Browser
    participant B as Backend
    participant M as MongoDB
    participant R as Runner
    participant F as fastchess

    U->>B: POST /game (or create a tournament)
    B->>M: insert Game, PENDING
    B->>B: the runner's worker: reserve slot, register bus
    B-->>R: StartGame
    B->>M: PENDING → PLAYING
    B-->>U: GameStart
    R-->>B: Snapshot (book moves replayed)
    R->>R: docker pull ×2
    R->>F: spawn

    U->>B: GET /stream/game/{id}
    B-->>U: Snapshot from Mongo
    loop every move
        F->>F: engine plays, log line appears
        R-->>B: EngineInfo, UciLog (not persisted)
        R-->>B: Move
        B->>M: $push move
        B-->>U: Move
    end
    F->>R: exit, PGN on disk
    R-->>B: GameEnd
    B->>M: status, result, PGN, UCI tail
    B-->>U: GameEnd
    B->>B: wake the workers: rate, dispatch the next pairing
```

### Runner ↔ backend: one WebSocket, `/ws`

Schemas are in `machineplay/schemas.py`, imported by both sides: JSON text
frames, discriminated on `type`. Both sides skip a message they can't parse. Every
game message carries its `game_id`; a `ply` counts the plies played before the move,
search or log line, so a game's first move is ply 0.

| Direction | Message | Effect |
| --- | --- | --- |
| → backend | `hello` | first frame: protocol and package version, runner id, hostname, `max_games`, hardware |
| → backend | `telemetry` | CPU/RAM every 2 s, never persisted |
| → backend | `refuse_game` | the runner won't play a `start_game`; back to `PENDING`, no wake-up |
| → backend | `snapshot` | replaces moves, evals, score, clocks |
| → backend | `move` | appended; updates score, clocks |
| → backend | `engine_info` | a search in progress; not persisted, throttled to ~6/s |
| → backend | `uci_log` | transcript lines; the last 100 are saved when the game ends |
| → backend | `game_end` | a result (`1-0`, `0-1`, `1/2-1/2`), termination, PGN → `ENDED` |
| → backend | `game_abort` | a code and maybe a detail → `ABORTED`. A code the backend doesn't know still aborts, with no `abort_reason` |
| → runner | `start_game` | both images by digest, base and increment in seconds, opening moves |
| → runner | `stop_game` | cancel the game task, remove containers, answer `game_abort` `stopped` |

A stopped game keeps its slot until the runner answers with its `game_end`, `game_abort`
or `refuse_game` (or disconnects), since its containers outlive the abort; that answer
frees the slot and wakes the runner's dispatch worker. Its other events are ignored.

Browsers get the backend's own events (`app/streaming/schemas.py`), so the frontend can
change them without a protocol change. The backend sends `game_start` itself when it
marks a game `PLAYING`. On the home stream: `game_start`, `snapshot`, `move` and
`game_end`.

- **Auth:** an `mp_` bearer token on the handshake, checked once. A bad token is
  HTTP 403, and the runner exits. Revoking a token does not close an open socket.
- **Heartbeat:** WebSocket pings from both ends, 20 s interval and 20 s timeout. A
  half-open connection takes up to 40 s to notice.
- **Reconnect:** full-jitter backoff from 0.5 s to 30 s, reset after a session of 5 s.
  Even a 5 s outage can end in a long wait: 12.2 s after one deploy **[prod]**.
- **Ordering:** one TCP stream and one receiver task per runner, so events of a game
  arrive and are handled in order. All of a runner's games share that receiver:
  a slow Mongo write delays the others.
- **Version:** `PROTOCOL` (`machineplay/schemas.py`), `MAJOR.MINOR`, versions `/ws`
  and `/play/ws` together (P6). Both hellos carry it and the package version; the
  backend stores them on `Runner` and shows them on its page. A hello below
  `MIN_PROTOCOL` (`app/ws.py`), or without a version, is closed with `REFUSED` and
  "upgrade machineplay" (P9), and the client exits with that reason. Runners up to
  0.3.0 speak the earlier, `cmd`-discriminated protocol: they are refused, take it
  for a drop and retry every ≤30 s.
- **Contract tests:** `backend/tests/protocol/<version>.json` records every message each
  released version sends and receives; `tests/test_protocol.py` checks that today's
  schemas still parse each one and keep its every field. Record the new file before a
  release that bumps `PROTOCOL`, and never edit a released one.

`/play/ws` (human games, `app/play/`) is a separate socket with the same hello rules.

### Backend → browser: SSE

| Endpoint | First thing sent | Queue | Used by |
| --- | --- | --- | --- |
| `/stream/game/{id}` | `snapshot` from Mongo + UCI tail; off the bus, then `game_end` if it ended, and the stream closes | 256 | game page |
| `/stream/live` | nothing: the page's own fetch is the snapshot. The tournament page polls every 3 s, Home doesn't | 512 | home, tournament page |
| `/stream/runners` | every online runner | 256 | runner pages |

FastAPI sends a keep-alive comment every 15 s, and turns off proxy buffering. A
subscriber whose queue fills is closed rather than skipped (`Broadcast.events`).

Every frontend stream goes through `openStream` (`frontend/src/stream.ts`): it reopens a
source the browser closed for good (a 502) with backoff, and tells the page on every
reopen, which refetches what a list stream can't replay. The game page also reopens when
a `move` doesn't follow the last ply, and a snapshot resets its UCI log.

**Snapshot, then tail.** `game_event_stream` subscribes *first*, then reads the
snapshot, then skips queued moves the snapshot already contains (`ply <
len(moves)`). Because the receiver persists before it publishes, there is no
gap. There are no event ids and no replay buffer, and none are needed: a
reconnecting browser simply gets a new snapshot. Section 9 reuses this trick for
runners.

`/stream/live` carries at most 8 games, and promotes another when one ends. A
runner with 16 slots has boards that only move when the tournament page polls.

### Game status

```mermaid
stateDiagram-v2
    [*] --> PENDING: create
    PENDING --> PLAYING: slot reserved
    PLAYING --> ENDED: runner reports a result
    PLAYING --> ABORTED: cancel, disconnect, engine fault, backend restart
    PENDING --> ABORTED: cancel, version missing
    ABORTED --> PENDING: tournament retry (same game id)
    ENDED --> [*]
    ABORTED --> [*]
```

`ENDED` has a result and counts. `ABORTED` is `*` with a reason and never counts.
The `ABORTED → PENDING` edge is the awkward one: a finished document comes back
to life under the same id (bugs 4 and 8).

## 4. Scheduling

- Every game is inserted `PENDING`, pinned to one runner, and those documents
  *are* the queue. `POST /game` inserts one, and fails with 503 only if the runner
  is offline; a user may have 2 waiting. A **tournament** inserts every pairing up
  front.
- The runner's dispatch worker (`runners/dispatch.py`), which starts and stops
  with its session, is the only scheduler. It fills free slots with single games
  first, oldest first, then tournament games, oldest tournament first, in
  `tournament_seq` order. It runs when the runner connects, and a game being
  queued or the end of any game on the runner wakes it (`app/signals.py`).
- **Retries:** games the backend aborted for a `retryable` `AbortReason`
  (`runner_disconnected`, `backend_restarted`) go back to `PENDING` on the
  worker's next pass, which for a runner that left is its reconnect, without a
  limit. Engine faults, and any abort a runner reports, stay `ABORTED`.
- **Ratings** have one global worker, woken by every result. A tournament's last
  pass rates before marking it `COMPLETED`, since its page stops polling then.
- **Capacity** is `RunnerConnection._game_ids`, filled only by the runner's worker.
- The runner maps a slot to a CPU core; both engines of a game share it.

Tournament healing works: a 4-slot tournament put through a backend outage, a
runner killed outright and four socket drops finished 8 of 8 games **[ran]**. It
paid with about 24 restarted games.

## 5. Decisions

Change these on purpose, not by accident.

| # | Decision | Why | Revisit when |
| --- | --- | --- | --- |
| D1 | One backend process, in-memory fan-out, no Redis | Nothing to operate, and no cross-process ordering. Serializing an event costs 3–5 µs per subscriber **[ran]**, so CPU is not close. Memory is the limit on a 1 GB, 1 vCPU box, and a broker would make it worse | a second backend process is needed, see below |
| D2 | SSE to browsers, WebSocket to runners | Browsers only listen, and get reconnection free. Runners need commands, and dial out so volunteers open no ports | – |
| D3 | Runners are dumb: start, stop, report | We can't update volunteers' machines, so logic there is logic we can't fix | never, if possible |
| D4 | The backend persists before it publishes | makes snapshot-then-tail gapless | – |
| D5 | Snapshots instead of event replay | no sequence numbers, buffers or acks for moves; a lost event costs nothing once a snapshot follows | – |
| D6 | fastchess keeps the clocks, on the runner | network latency can't affect a result | – |
| D7 | Tournaments are pinned to one runner | equal hardware for every game | – |
| D8 | Mongo `PENDING` games are the queue | survives everything; nothing to reconcile | – |
| D9 | `finish_game` is the only way a playing game ends; `abort_pending` ends one that never started. Every status change is a `lifecycle.transition`, conditional on the status it leaves (P4) | one place for slots, persistence, wake-ups; two racing changes can't both apply | – |

**Principles** for section 9. P4–P9 hold today; P1–P3 come with phase 1:

| # | Decision | Why |
| --- | --- | --- |
| P1 | **A game outlives its socket.** Disconnecting is not an event in the game | the network isn't in the game loop, so dropping a game because of it is self-inflicted |
| P2 | **Level-triggered, not edge-triggered.** On every connect the runner says what it *has*, the backend says what it *wants*, and they converge | lost commands repair themselves, so neither side needs a durable command queue |
| P3 | **A game id is one play, never reused.** A retry is a new `Game` | removes stale-event, stale-board and container-name problems without touching the protocol |
| P4 | **Every state change is conditional** on the state it leaves (`PLAYING → …`) | two endings race, one wins, workers wake once |
| P5 | **Unknown messages are logged and skipped**, both sides | otherwise no message can ever be added |
| P6 | **One protocol version, `MAJOR.MINOR`, for `/ws` and `/play/ws`**, apart from the package version. MINOR: a new message, command or optional field. MAJOR: anything removed, renamed or changed in meaning. The first change after a release bumps it on `main`; later ones until the next release share it | one package ships both clients, so one number; the package version moves for reasons the wire doesn't care about |
| P7 | **The wire protocol is the exception to "backward compatibility is worth nothing".** The backend supports only the current major until a volunteer runner exists, then the current and previous | it is the only API whose clients we can't redeploy |
| P8 | **Backend first.** The backend understands a message before any client sends it, and sends a command only to clients whose minor is new enough. It doesn't send its own version: it is never older than a client | makes the deploys independent; the minor does what a capability list would |
| P9 | **A client below `MIN_PROTOCOL` is refused** after its first message, with close code `REFUSED` and "upgrade machineplay"; a client that sends no version is `0.0` | no outside runner exists, so refusing costs nothing; keeping an old runner's games while giving it no new ones can wait until one does |

**When Redis?** Only when one process isn't enough, and the box comes first: the
official runner's engines and the backend share one core today. Two processes would
break `_online`, the command queues, `game_registry`, the workers and their
wake-ups, the ratings lock and all three buses. Of those, only the buses are what Redis pub/sub is for.
Runner sockets need affinity (the process holding the socket) and the locks need
Mongo leases. Splitting "runner gateway + scheduler" (one process) from "SSE
fan-out" (many processes) is the cheaper cut, with pub/sub between them and
`Broadcast` as the seam.

## 6. What happens when things fail

### Between browser and backend

| Fault | Today | Verdict |
| --- | --- | --- |
| Game page loses network | EventSource reconnects, gets a snapshot and the UCI tail afresh | fixed (bug 13) |
| Home loses network | Reconnects and refetches its list | fixed (bug 12) |
| Page opened on a pending game | Says "Waiting for a slot" and refetches until the game starts | fixed (bug 14) |
| Backend restarts | systemd holds the socket, so a reconnect waits instead of getting nginx's 502. During a migration the socket is stopped too: a 502 closes EventSource for good (HTML spec), and `openStream` opens a new one **[ran]** | fixed (bug 6) |
| …and lands after the gap | Game isn't on the bus: a snapshot from Mongo, then its real end **[ran]** | fixed (bug 5) |
| Slow viewer | Queue full: the stream closes, the browser reconnects to a snapshot | fixed (bug 7) |
| Frontend deploy | Restarts `machineplay-web`, but SSE goes straight to the API, so live pages are unaffected **[read]** | fine |

### Between backend and runner

```mermaid
sequenceDiagram
    participant R as Runner
    participant B as Backend
    participant M as MongoDB
    Note over R,B: today: the socket drops, for any reason
    R->>R: cancel every game, kill fastchess, docker rm -f
    R->>R: discard unsent events, including finished results
    B->>M: every game → ABORTED
    B->>M: tournament games → PENDING
    R->>B: reconnect after 0–30 s
    B-->>R: StartGame, same ids, from move 1
```

| Fault | Today | Verdict |
| --- | --- | --- |
| Socket drops for 0.1 s | All in-flight games restart **[ran]** | bug 1 |
| Backend deploy or crash | Same, on every runner at once **[ran]** | bug 1 |
| Deploy with a migration | Same, for as long as it takes | bug 1 |
| Half-open link | Up to 40 s of a frozen board, then as above | bug 1 |
| Drop just as a game ends | The result dies in the runner's queue and the game is replayed or aborted **[read]** | bug 1 |
| Newer runner sends an unknown message | Logged and skipped | fixed (bug 2) |
| Newer backend sends an unknown command | Logged and skipped | fixed (bug 2) |
| Runner older than `MIN_PROTOCOL` | Refused with "upgrade machineplay"; it exits **[ran]** | fixed (P9) |
| Reconnect before the old session is cleaned up | Cleanup and new dispatch interleave **[ran]**. Safe today because the per-session game list is private, but nothing enforces it | P1 must |
| Two processes with one `RUNNER_ID` | The second hides the first; when it leaves, the runner shows offline with a socket open **[read]** | rare |
| nginx reload / restart | Reload keeps sockets, restart drops volunteers (the official runner bypasses nginx) | bug 1 |
| Mongo restarts | Receiver raises, session ends; cleanup raises too, so later games stay `PLAYING` until the backend restarts **[read]** | bug 9 |

### On the runner

| Fault | Today | Verdict |
| --- | --- | --- |
| Ctrl-C | Clean: games cancelled, containers removed | fine |
| systemd stop/restart | No SIGTERM handler; the cgroup kill takes fastchess with it and containers exit on EOF **[ran]**. An engine that ignores EOF stays | ok in practice |
| `kill`, OOM, SIGKILL of the runner alone | fastchess and all containers **play on as orphans** **[ran]**, stealing CPU from the games that replace them | bug 10 |
| Retried game, same id → same container names | New `docker run` can collide with the old `docker rm -f`. The window was ~0.3 s, not hit in 4 tries **[ran]** | bug 8 |
| Laptop suspends | Socket dies, games aborted. The clocks would probably have survived (monotonic time stops too) | bug 1 |
| Docker down, pull fails | Aborted: `image_pull_failed` / `runner_error` | fine |
| Over capacity | `refuse_game`: back to `PENDING`, dispatched again on the runner's next freed slot. Only if backend and runner disagree on its slots | fine |
| Game task crashes | Aborted: `runner_error`, `runner error: …` | fine |
| A runner that dies on every game | Retried forever **[read]** | bug 11 |

### Engines and users

| Fault | Today | Verdict |
| --- | --- | --- |
| Engine crashes, any move | fastchess exits 1 with an **empty PGN** **[ran]** → aborted, no one loses | tracked in TODO |
| Hang, flag fall | Loses on time; a wall-clock limit backs it up | fine |
| Illegal move | Loses; the runner leaves it off the board | fine |
| Output flood | Throttled and capped on the runner | fine |
| Cancel a game | Aborted at once; the runner's late events are ignored, and its slot is reused once the runner reports the containers gone **[ran]** | fixed (bug 15) |
| Cancel a tournament during a dispatch | The game is stopped right after its `StartGame` | fixed (bug 16) |
| Cancel exactly as it ends | The first ending applies; the second is dropped and wakes nothing | fixed (bug 4) |
| Runner drops during scheduling | Aborted; a tournament game is requeued on reconnect | fixed (bug 9) |
| Backend dies between inserting and scheduling a single game | The runner's worker starts it on its next pass | fixed (bug 9) |

## 7. Known bugs

| # | Bug | Fixed by |
| --- | --- | --- |
| 1 | Any disconnect or restart throws away every in-flight game and unsent result | phase 1 |
| 2 | One unknown message ended the session (backend) or the process (runner). Runners up to 0.3.0 still do it, but can't talk to this backend anyway | **fixed** (P5) |
| 3 | A runner up to 0.2.0 ignored `StartGame.opening` and played from the initial position, while the backend recorded the dealt opening | **fixed**: its `intro` isn't a `hello`, so it is refused with "upgrade machineplay" |
| 4 | `finish_game` isn't conditional: two endings both apply, and a cancelled game can keep a rating change | **fixed** (P4) |
| 5 | `/stream/game` for a game that isn't on the bus yielded `GameEndEvent(result, pgn)`: status `ended`, no reason, no final moves | **fixed**: snapshot, then its real end |
| 6 | EventSource never recovers from a 502 | **fixed**: socket activation + `openStream` |
| 7 | A full subscriber queue dropped moves (`Broadcast._publish`) unnoticed | **fixed**: the stream closes instead |
| 8 | A retry reuses the id: a viewer who joins before the new `snapshot` keeps the old board and skips the new moves **[ran]**, `pgn`/`moves` aren't reset, container names collide | phase 1 (P3) |
| 9 | Games stuck in `PLAYING`: Mongo failure in cleanup. (A drop during `schedule_game` is **fixed**: it re-checks `is_current` after its update; a crash before scheduling too, as the runner's worker serves every `PENDING` game) | the phase 1 reaper |
| 10 | A killed runner leaves orphans, and nothing sweeps on start | phase 1 sweep |
| 11 | Retries are unlimited | phase 1: cap, count on the retry link |
| 12 | The list streams (Home, tournament, runners) didn't catch up after a reconnect | **fixed**: they refetch on every reopen |
| 13 | The backend resends its UCI buffer on reconnect and `useGame` appended it to what was already shown | **fixed**: a snapshot clears it |
| 14 | A pending game's page never goes live: `useGame` streams only a `playing` game and fetches once | **fixed**: it refetches a pending game |
| 15 | Aborting a game freed its slot in the backend at once, but on the runner only when its containers were gone, so the next `StartGame` was refused | **fixed**: the slot is held until the runner reports the game's end |
| 16 | A dispatch that read a game as `PENDING` before it was aborted still sends `StartGame`. The game keeps a slot, plays to the end, and `finish_game` turns it from `aborted` to `ended` **[ran, forced]** | **fixed** (P4) |

## 8. Deploying today

| Command | Live games |
| --- | --- |
| `frontend: just deploy` | untouched |
| `backend: just deploy` | **all games on all runners** restart or are lost; pages and runners wait out the restart on the socket. The official runner is *not* restarted: it keeps old code against a new backend |
| `machineplay: just deploy` | restarts the official runner, then the backend, so the same |
| PyPI release | nothing, until a volunteer upgrades |
| `malganis: just deploy` | nothing, unless nginx, Mongo or Docker restarts |

Until phase 1, look first:

```sh
curl -s https://api.machineplay.org/runners |
  jq -r '.[] | select(.active_games > 0) | "\(.name): \(.active_games)"'
```

## 9. Plan

Each phase ships alone and is useful alone.

```mermaid
flowchart LR
    P0["Phase 0<br/>Make change possible<br/><i>tolerate, version, release</i>"]
    P1["Phase 1<br/>Resume<br/><i>backend restarts are free</i>"]
    P2["Phase 2<br/>Drain<br/><i>runner restarts are polite</i>"]
    P0 --> P1 --> P2
```

| | Backend restart | Network blip | Runner update | Runner crash |
| --- | --- | --- | --- | --- |
| Today | restart all | restart all | restart all | restart all, orphans |
| Phase 1 | **nothing lost** | **nothing lost** | restart all | restart all, swept |
| Phase 2 | nothing lost | nothing lost | **waits for games** | restart all, swept |

A machine reboot or a Docker daemon restart still kills games in every phase.

### Phase 0: make change possible

Do this first: it is what lets the protocol change later.

- [x] Both `/ws` receivers: on `ValidationError`, log and continue (P5).
- [x] Timeout on the runner's intro and on play's `Hello` (`app/ws.py`).
- [x] `PROTOCOL = "1.0"` in `machineplay`, one for both sockets (P6). `hello`
      and `Hello` send it with the package version; play's integer goes. Store both
      on `Runner`, show them on its page.
- [x] `MIN_PROTOCOL` in the backend, shared by both sockets (P9). The runner exits on
      `REFUSED` with its reason, as `machineplay play` does. A runner up to 0.3.0
      takes any close for a drop and retries every ≤30 s; harmless, and only ours
      exist.
- [x] Publish as runner 0.4.0 (0.3.0 only added `machineplay play`).
- [x] Contract tests: check in JSON of every message each released protocol version
      sends and receives; tests assert today's schemas still parse it. This is what
      stops a well-meant refactor from breaking volunteers.
- [x] `finish_game` updates `where status in (PENDING, PLAYING)` and wakes nothing if
      nothing matched (P4). `schedule_game` re-checks `is_current` after its update and
      aborts the game if the runner is gone; if the game was aborted meanwhile, it frees
      the slot and sends `StopGame`.
- [x] A stopped game keeps its slot until the runner reports its end or disconnects.
      Needs the conditional `finish_game`, which makes that late end harmless.
- [x] Rating and dispatch run off the receiver: a game end only wakes a worker
      (`app/signals.py`), one for ratings and one per online runner for dispatch. The
      dispatch worker rates before completing a tournament, which must not read
      `COMPLETED` before its last game is rated. Tests wait for them with `drain()`.
- [x] `/stream/game` off the bus: send the snapshot, then `game_end` only if it
      really ended, with status and reason.
- [x] Slow viewer: close its stream; EventSource comes back to a snapshot.
- [x] Frontend: one `EventSource` wrapper that recreates a CLOSED source with backoff,
      and checks that each `move.ply` follows. It replaces five copies of open, parse and
      close, and invalidates the page's query on every `onopen` after the first.
- [x] Frontend: clear `uciLines` and `nextSeq` on a `snapshot`.
- [x] Frontend: refetch a `pending` game every few seconds.
- [x] systemd socket activation for the backend: `machineplay.socket` holds `:8888` and
      uvicorn gets `--fd 3`. Requests made during a restart wait instead of failing.
      Tried locally through `uv run`: a request made during a 4 s boot waited and got
      200 **[ran]**. Runners connect on their first attempt too.

### Phase 1: resume

The game stops belonging to the socket (P1), and the two sides compare notes on
connect (P2).

```mermaid
sequenceDiagram
    participant U as Browser
    participant B as Backend
    participant R as Runner
    participant F as fastchess
    R-->>B: Move 41
    Note over B: restarts
    F->>F: plays on
    R->>R: moves 42–45 update the local board, events dropped
    Note over B: up: PLAYING games go back on the bus, nothing is aborted
    U->>B: reconnect
    B-->>U: Snapshot at ply 41
    R->>B: intro { games: [A, B] }
    B->>B: reconcile
    R-->>B: Snapshot A at ply 45
    B-->>U: Snapshot at ply 45
    R-->>B: GameEnd B, finished while away
    B-->>R: GameEndAck B
```

**Reconcile**, in full. The same table covers a blip, a deploy, a lost `StartGame`
and a lost `StopGame`:

| Runner lists it | Backend has it as | Then |
| --- | --- | --- |
| yes | `PLAYING` on this runner | adopt: take the slot, accept its `snapshot` |
| yes | anything else (cancelled, unknown, another runner's) | send `StopGame` |
| no | `PLAYING` on this runner | abort `runner restarted`; a tournament retries |

Backend:

- [ ] Startup puts `PLAYING` games back on the bus in place of `abort_orphan_games`.
- [ ] Disconnect marks the runner offline and leaves its games alone.
- [ ] Reconcile before the dispatch worker starts, so it sees true capacity.
- [ ] One session per runner: a new connection closes the old one and *waits for its
      receiver to finish* before adopting, or both could write to a game.
- [ ] Reaper, every 30 s: abort `PLAYING` games whose runner has been offline longer than
      `RUNNER_GRACE`, counting from the later of the disconnect and backend startup.
      Derived from state, no timers to persist.
- [ ] `$push` a move only when `len(moves) == ply`; otherwise log and wait for a `snapshot`.
- [ ] `LiveStream` also picks up a game on `snapshot`, as there is no second `game_start`.
- [ ] Retry makes a new `Game`; the old one gets `retried_as` and leaves the tournament's
      counts (P3). The game page links to it. Cap the chain at 3.

Runner:

- [ ] Games, slots and finished results move from the connection to the process.
- [ ] While offline, drop events; `Game` already holds board, evals and clocks. On
      connect, swap in the new queue and enqueue every `snapshot()` **with no `await`
      between**, so nothing falls in the gap.
- [ ] Keep a finished `GameEnd` until `GameEndAck`. The backend acks an unknown or
      already finished game too, so resending is always safe.
- [ ] `StartGame` for a game already running is a no-op.
- [ ] On start, remove leftover `mp-*` containers of this runner (label them with the
      runner id).
- [ ] Cap the backoff near 5 s for the first minute.

Frontend: when the game's runner is offline (`/stream/runners` already says so), show
"runner reconnecting" and stop ticking the clock.

A runner whose minor predates the list sends none, so by the table its games are
aborted and retried, as today.

**`RUNNER_GRACE`: 1 hour.** A short grace buys nothing: a tournament is pinned to that
runner and can't move on without it, and a runner that comes back *without* the game
is detected at once by the table. Only a runner that never returns waits it out.

Tests that matter: backend restart mid-game, drop during the last move, cancel while
offline, reconnect before the old socket is noticed, restart of both at once.

### Phase 2: drain

- [ ] First SIGTERM or Ctrl-C: send `draining`, take no games, exit when the last one
      ends. Second: cancel games and exit, as Ctrl-C does today.
- [ ] fastchess gets its own session, or the terminal's Ctrl-C hits it directly.
- [ ] Backend: draining runners are skipped by dispatch and refused in the UI.
- [ ] systemd: `KillMode=mixed` (the default sends SIGTERM to fastchess as well),
      a long `TimeoutStopSec`, and `restart --no-block` in the deploy script. Check that
      `uv run` forwards SIGTERM, or exec the venv's binary.
- [ ] `deploy-machineplay-cli` stops restarting the backend.

How long it takes, at worst, is the runner's own wall-clock limit:

| TC | Worst-case drain |
| --- | --- |
| 10+0.1 | 3 min |
| 30+0.3 | 6 min |
| 300+3 | 42 min |
| 3600+30 | 7 h |

Fine for what is played now (17 of 22 prod tournaments are 30+0.3). Hours-long games
make an update wait hours, or lose them. Drain is also how a volunteer turns their
machine off.

### Considered and not planned

- **Restart a game from its last position** with the remaining clocks. fastchess could be
  told to (PGN opening, per-engine `tc`), but engines lose their hash tables mid-game and it is
  no longer the same game. Not for rated play.
- **Reattach**: fastchess runs detached and writes to a game directory, so a restarted
  runner replays its log and keeps tailing. A game outlived its systemd unit this way
  **[ran]**. It binds the runner to fastchess's process model and log format, and makes
  the game directory a contract between runner versions; drain is enough.
- **Two runner versions side by side**, old one draining while the new one takes freed slots
  (flock per slot). Good, but it needs several sockets per runner id.
- **Checkpointing containers (CRIU)**: root, kernel features, fragile.
- **Self-updating runners**: code on other people's machines changing by itself needs more
  trust than we have earned. P9's "upgrade machineplay" is enough for now.
- **Event ids / `Last-Event-ID`, durable command queue, Redis Streams**: D5 and P2 make them
  unnecessary.

## 10. Open questions

1. Single games aren't retried. After phase 1 they are lost only when the runner itself
   dies. Leave it?
2. A runner offline for an hour with a rated game: abort, or keep waiting?
