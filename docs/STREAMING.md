# Game streaming

How a move gets from an engine to a browser, what breaks on the way, and what we
do about it. Read this before touching `app/streaming/`,
`app/games/lifecycle.py` or `live.py`, `app/runners/`, or the runner's
`client.py` / `game.py`.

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

Sections 1–8 describe the code as of phase 2 (2026-12-08, runner 0.6.0); section 9's
plan is built. Evidence is marked: **[ran]** reproduced on a local stack, **[prod]** seen in the production journal, **[read]** from reading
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
| Online flag, slots in use, unsent commands | `RunnerConnection` (backend memory) | the socket; reconciling rebuilds the slots |
| Subscriber queues, UCI tail, live-board set | `LiveGame` / `LiveStream` (backend memory) | the backend process; startup puts every `PLAYING` game back on a bus |
| Runner's games, free slots, unacknowledged endings | `Games` (`client.py`) | **the runner process** |
| fastchess process and containers | game task on the runner | **the runner process**; a killed one leaves them, and the next start removes them |
| Trace log, PGN | a temp directory on the runner | the game task |

**A game lives as long as the runner process playing it** (P1), not the socket
it was started on: point 1 above. Stopping the runner (SIGTERM, Ctrl-C) drains it:
it takes no new games and exits once its games end. Killing it loses them.

What survives what (✅ survives, 🔁 a tournament game is replayed as a new game,
❌ lost):

| | Tournament game | Single game | Open game page |
| --- | --- | --- | --- |
| Frontend deploy | ✅ | ✅ | ✅ |
| Browser drops its network | ✅ | ✅ | ✅ reconnects |
| Backend restart | ✅ | ✅ | ✅ catches up |
| Runner's network blips | ✅ | ✅ | ✅ "runner reconnecting", then catches up |
| Runner stop or restart | ✅ waits for it | ✅ waits for it | ✅ |
| Runner killed, or stopped twice | 🔁 | ❌ | "aborted", with a link to the replay |
| Runner gone for good | 🔁 if it ever comes back | ❌ after an hour | "runner reconnecting" for an hour, then "aborted" |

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
| → backend | `hello` | first frame: protocol and package version, runner id, hostname, `max_games`, hardware, the games it holds (1.1), and whether it is draining (1.2) |
| → backend | `draining` | it takes no new games and exits once its games end (1.2); resent on every connect while it lasts |
| → backend | `telemetry` | CPU/RAM every 2 s, never persisted |
| → backend | `refuse_game` | the runner won't play a `start_game`; back to `PENDING`, no wake-up |
| → backend | `snapshot` | replaces moves, evals, score, clocks |
| → backend | `move` | appended; updates score, clocks |
| → backend | `engine_info` | a search in progress; not persisted, throttled to ~6/s |
| → backend | `uci_log` | transcript lines; the last 100 are saved when the game ends |
| → backend | `game_end` | a result (`1-0`, `0-1`, `1/2-1/2`), termination, PGN → `ENDED` |
| → backend | `game_abort` | a code and maybe a detail → `ABORTED`. A code the backend doesn't know still aborts, with no `abort_reason` |
| → runner | `start_game` | both images by digest, base and increment in seconds, opening moves. A no-op for a game the runner already has |
| → runner | `stop_game` | cancel the game task, remove containers, answer `game_abort` `stopped` |
| → runner | `game_end_ack` | the backend has stored that game's `game_end` or `game_abort`, or has no use for it (1.1) |

The runner keeps each `game_end` and `game_abort` until its `game_end_ack`, and on
every connect resends it after the game's final `snapshot`: the moves played while it
was offline were dropped. The backend acks every ending it handles, of a game it
knows or not, so resending is always safe; it sends acks only to a runner whose
hello says 1.1 or later (P8).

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
- **Reconnect:** full-jitter backoff from 0.5 s to 30 s, reset after a session of 5 s,
  and capped at 5 s for the first minute after a drop: the games play on meanwhile,
  unwatched.
- **One session per runner:** a new connection closes the old one with `REFUSED`
  ("replaced by a newer connection of this runner") and waits for its session,
  cleanup included, before reconciling, so two sessions never write one game. The
  old one is usually a socket not yet noticed dead; a second live process with the
  same id is refused and exits.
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

### Connect: reconcile

On every connect the runner says what it has, the backend what it wants, and they
converge (P2): `session.reconcile`, before the dispatch worker starts, so the worker
sees the slots the games hold. The same table covers a blip, a deploy, a lost
`start_game` and a lost `stop_game`:

| Runner lists it | Backend has it as | Then |
| --- | --- | --- |
| yes | `PLAYING` on this runner | adopt: take the slot, put it on a bus, accept its `snapshot` |
| yes | anything else (cancelled, ended, unknown) | `stop_game`; the slot is held until the runner reports the containers gone |
| no | `PLAYING` on this runner | abort `runner_restarted`; a tournament retries |

Then the runner sends a `snapshot` of every game it plays and its unacknowledged
endings, enqueued with no `await` between them and the queue swap, so no event falls
in the gap. A runner before 1.1 lists nothing: its games are aborted and retried.

While the runner is away its games stay `PLAYING` on their buses. The **reaper**
(`runners/reaper.py`, every 30 s) aborts them as `runner_disconnected` once their
runner has been offline for `RUNNER_GRACE`, an hour, counted from the later of its
`last_seen_at` and the backend's start; nothing to persist. A short grace buys
nothing: a tournament can't move on without its runner, and a runner that comes back
without its games is caught by the table at once.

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
reconnecting browser simply gets a new snapshot. Reconciling is the same trick for
runners. A `move` is stored only on top of the ply before it (`len(moves) == ply`);
after a gap it is dropped, and the runner's next snapshot repairs the game.

`/stream/live` carries at most 8 games, promotes another when one ends, and picks
up a resumed game on its `snapshot`. A runner with 16 slots has boards that only
move when the tournament page polls.

The game page watches `/stream/runners` while the game plays: with its runner
offline it says "runner reconnecting" and stops the clocks, which the next snapshot
sets again.

### Game status

```mermaid
stateDiagram-v2
    [*] --> PENDING: create
    PENDING --> PLAYING: slot reserved
    PLAYING --> ENDED: runner reports a result
    PLAYING --> ABORTED: cancel, engine fault, runner back without it, runner gone an hour
    PENDING --> ABORTED: cancel, version missing
    ENDED --> [*]
    ABORTED --> [*]
```

`ENDED` has a result and counts. `ABORTED` is `*` with a reason and never counts.
A finished game never comes back: a retry is a new `Game` (P3).

## 4. Scheduling

- Every game is inserted `PENDING`, pinned to one runner, and those documents
  *are* the queue. `POST /game` inserts one, and fails with 503 only if the runner
  is offline; a user may have 2 waiting. A **tournament** inserts every pairing up
  front.
- The runner's dispatch worker (`runners/dispatch.py`), which starts and stops
  with its session, is the only scheduler. It schedules nothing on a draining
  runner, whose queued games wait for its next process; `POST /game` and a new
  tournament refuse one with 503, and the pickers show it as shutting down. It fills free slots with single games
  first, oldest first, then tournament games, oldest tournament first, in
  `tournament_seq` order. It runs when the runner connects, and a game being
  queued or the end of any game on the runner wakes it (`app/signals.py`).
- **Retries:** a running tournament's games the backend aborted for a `retryable`
  `AbortReason` (`runner_restarted`, `runner_disconnected`) are replayed by the
  worker's next pass, which for a runner that left is its reconnect: a new `PENDING`
  game with the same pairing, `tournament_seq` and opening, and `attempt` one higher.
  The old one gets `retried_as`, leaves the tournament's counts and pairings, and its
  page links to the replay. A pairing is played at most `MAX_ATTEMPTS` (3) times; the
  last abort then counts as aborted. Engine faults, any abort a runner reports, and
  single games are not retried.
- **Ratings** have one global worker, woken by every result. A tournament's last
  pass rates before marking it `COMPLETED`, since its page stops polling then.
- **Capacity** is `RunnerConnection._game_ids`, filled by the runner's worker and by
  reconciling.
- The runner maps a slot to a CPU core; both engines of a game share it.

Tournament healing works: a 4-slot tournament put through a backend outage, a
runner killed outright and four socket drops finished 8 of 8 games **[ran]**, back
when every drop restarted the runner's games.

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

**Principles**, all of which hold:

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
    participant U as Browser
    participant B as Backend
    participant R as Runner
    participant F as fastchess
    R-->>B: Move 41
    Note over B: restarts
    F->>F: plays on
    R->>R: moves 42–45 update the local board, events dropped
    Note over B: up: PLAYING games go back on a bus, nothing is aborted
    U->>B: reconnect
    B-->>U: Snapshot at ply 41
    R->>B: hello { games: [A, B] }
    B->>B: reconcile
    R-->>B: Snapshot A at ply 45
    B-->>U: Snapshot at ply 45
    R-->>B: Snapshot B, GameEnd B, finished while away
    B-->>R: GameEndAck B
```

| Fault | Today | Verdict |
| --- | --- | --- |
| Socket drops for 0.1 s | Games play on; the runner reconnects within 5 s and resumes them **[ran]** | fixed (bug 1) |
| Backend deploy or crash | Same, on every runner at once; boards catch up from the snapshots **[ran]** | fixed (bug 1) |
| Deploy with a migration | Same, for as long as it takes | fixed (bug 1) |
| Half-open link | Up to 40 s of a frozen board, "runner reconnecting" once the backend notices, then resumed **[ran]** | fine |
| Drop just as a game ends | The ending is kept, and resent with the final snapshot until acknowledged **[ran]** | fixed (bug 1) |
| Newer runner sends an unknown message | Logged and skipped | fixed (bug 2) |
| Newer backend sends an unknown command | Logged and skipped | fixed (bug 2) |
| Runner older than `MIN_PROTOCOL` | Refused with "upgrade machineplay"; it exits **[ran]** | fixed (P9) |
| Runner on protocol 1.0 | Lists no games and gets no acks: as before phase 1, a drop loses its games, and tournaments replay them | fine |
| Reconnect before the old socket is noticed | The new session closes the old one and waits for it to finish | fixed |
| Two processes with one `RUNNER_ID` | The newer connection replaces the older, whose process is refused and exits. A runner's start sweeps the containers labelled with its id, the other's included **[read]** | rare |
| nginx reload / restart | Reload keeps sockets; a restart is a blip | fine |
| Mongo restarts | Receiver raises, session ends, games stay `PLAYING`; the runner reconnects and resumes them **[read]** | fine |

### On the runner

| Fault | Today | Verdict |
| --- | --- | --- |
| Ctrl-C, SIGTERM | Drains: sends `draining`, refuses `start_game`, exits once every game has ended and its result is acknowledged. fastchess and `docker` run in sessions of their own, so the terminal's Ctrl-C doesn't reach them **[ran]** | fixed (phase 2) |
| A second Ctrl-C or SIGTERM | Games cancelled, containers removed, exit; reconnecting aborts them as `runner_restarted`. `uv run` forwards the terminal's Ctrl-C to a runner that already got it, so a repeat within a second counts once **[ran]** | fine |
| systemd stop/restart | `KillMode=mixed`: SIGTERM to uv alone, which forwards it, so the runner drains; SIGKILL to the rest after `TimeoutStopSec` (1 h), and the next start sweeps the containers | fixed (phase 2) |
| `kill`, OOM, SIGKILL of the runner alone | fastchess and the containers play on as orphans until the next start removes the containers labelled with its runner id; fastchess then exits. Its games are aborted as `runner_restarted` **[ran]** | fixed (bug 10) |
| Laptop suspends | Games resume on wake, unless it slept past a game's wallclock limit (`wallclock_timeout`, seen with SIGSTOP) or past the reaper's hour **[ran]** | fine |
| Docker down, pull fails | Aborted: `image_pull_failed` / `runner_error` | fine |
| Over capacity | `refuse_game`: back to `PENDING`, dispatched again on the runner's next freed slot. Only if backend and runner disagree on its slots | fine |
| Game task crashes | Aborted: `runner_error`, `runner error: …` | fine |
| A runner that dies on every game | Each pairing is played at most 3 times | fixed (bug 11) |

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
| Runner drops during scheduling | Stays `PLAYING`: the runner lists it on reconnect if the `start_game` arrived, else reconciling aborts it and a tournament replays it | fixed (bug 9) |
| Cancel while the runner is away | Aborted at once; on reconnect the runner lists it and gets `stop_game` | fine |
| Backend dies between inserting and scheduling a single game | The runner's worker starts it on its next pass | fixed (bug 9) |

## 7. Known bugs

| # | Bug | Fixed by |
| --- | --- | --- |
| 1 | Any disconnect or restart threw away every in-flight game and unsent result | **fixed** (phase 1) |
| 2 | One unknown message ended the session (backend) or the process (runner). Runners up to 0.3.0 still do it, but can't talk to this backend anyway | **fixed** (P5) |
| 3 | A runner up to 0.2.0 ignored `StartGame.opening` and played from the initial position, while the backend recorded the dealt opening | **fixed**: its `intro` isn't a `hello`, so it is refused with "upgrade machineplay" |
| 4 | `finish_game` isn't conditional: two endings both apply, and a cancelled game can keep a rating change | **fixed** (P4) |
| 5 | `/stream/game` for a game that isn't on the bus yielded `GameEndEvent(result, pgn)`: status `ended`, no reason, no final moves | **fixed**: snapshot, then its real end |
| 6 | EventSource never recovers from a 502 | **fixed**: socket activation + `openStream` |
| 7 | A full subscriber queue dropped moves (`Broadcast._publish`) unnoticed | **fixed**: the stream closes instead |
| 8 | A retry reused the id: a viewer who joined before the new `snapshot` kept the old board and skipped the new moves **[ran]**, `pgn`/`moves` weren't reset, container names collided | **fixed** (P3) |
| 9 | Games stuck in `PLAYING` | **fixed**: a disconnect writes nothing, reconciling catches a lost `start_game`, the reaper a runner that never returns, and the runner's worker serves every `PENDING` game |
| 10 | A killed runner left orphans, and nothing swept on start | **fixed**: containers carry the runner id, and a start removes them |
| 11 | Retries were unlimited | **fixed**: at most 3 plays of a pairing |
| 12 | The list streams (Home, tournament, runners) didn't catch up after a reconnect | **fixed**: they refetch on every reopen |
| 13 | The backend resends its UCI buffer on reconnect and `useGame` appended it to what was already shown | **fixed**: a snapshot clears it |
| 14 | A pending game's page never goes live: `useGame` streams only a `playing` game and fetches once | **fixed**: it refetches a pending game |
| 15 | Aborting a game freed its slot in the backend at once, but on the runner only when its containers were gone, so the next `StartGame` was refused | **fixed**: the slot is held until the runner reports the game's end |
| 16 | A dispatch that read a game as `PENDING` before it was aborted still sends `StartGame`. The game keeps a slot, plays to the end, and `finish_game` turns it from `aborted` to `ended` **[ran, forced]** | **fixed** (P4) |

## 8. Deploying today

| Command | Live games |
| --- | --- |
| `frontend: just deploy` | untouched |
| `backend: just deploy` | nothing lost: games play on, runners reconnect within seconds and resume them, pages wait out the restart on the socket. The official runner is *not* restarted: it keeps old code against a new backend |
| `machineplay: just deploy` | nothing lost: pulls, then `restart --no-block`s the official runner, which drains and comes back on the new code once its games end (`just logs` shows when). The backend isn't restarted: its deploy already pulled the same `machineplay` (P8) |
| PyPI release | nothing, until a volunteer upgrades |
| `malganis: just deploy` | nothing, unless nginx, Mongo or Docker restarts. A change to the runner's unit restarts it, and the switch waits for its drain |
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
| Phase 0 | restart all | restart all | restart all | restart all, orphans |
| Phase 1, built | **nothing lost** | **nothing lost** | restart all | restart all, swept |
| Phase 2, built | nothing lost | nothing lost | **waits for games** | restart all, swept |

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
connect (P2): section 3, "Connect: reconcile". Protocol 1.1, runner 0.5.0.

Backend:

- [x] Startup puts `PLAYING` games back on a bus (`live.restore`) in place of
      aborting them.
- [x] Disconnect marks the runner offline and leaves its games alone.
- [x] Reconcile before the dispatch worker starts, so it sees true capacity.
- [x] One session per runner: a new connection closes the old one and waits for its
      session to finish before adopting.
- [x] Reaper, every 30 s: abort `PLAYING` games whose runner has been offline longer than
      `RUNNER_GRACE`, counting from the later of the disconnect and backend startup.
- [x] `$push` a move only when `len(moves) == ply`; otherwise log and wait for a `snapshot`.
- [x] `LiveStream` also picks up a game on `snapshot`, as there is no second `game_start`.
- [x] Retry makes a new `Game`; the old one gets `retried_as` and leaves the tournament's
      counts (P3). The game page links to it. Cap the chain at 3.
- [x] `game_end_ack` for every `game_end` and `game_abort`, to runners on 1.1.

Runner:

- [x] Games, slots and finished results move from the connection to the process.
- [x] While offline, drop events; `Game` already holds board, evals and clocks. On
      connect, swap in the new queue and enqueue every `snapshot()` with no `await`
      between, so nothing falls in the gap.
- [x] Keep a finished game's ending, with its final snapshot, until `game_end_ack`.
- [x] `start_game` for a game already here is a no-op.
- [x] On start, remove leftover containers of this runner (labelled with the runner id).
- [x] Cap the backoff at 5 s for the first minute.

Frontend:

- [x] When the game's runner is offline (`/stream/runners`), show "runner
      reconnecting" and stop ticking the clock.

`tests/test_resume.py` covers a backend restart mid-game, a drop during the last move,
a cancel while offline, a reconnect before the old socket is noticed and a restart of
both at once. On the local stack **[ran]**: a uvicorn reload mid-game, a frozen runner
whose socket the backend dropped, a game that ended while a proxy between them was
down (all 83 plies and the result arrived on reconnect), and a SIGKILLed runner
whose orphans the next start swept.

### Phase 2: drain

Protocol 1.2, runner 0.6.0.

- [x] First SIGTERM or Ctrl-C: send `draining`, take no games, exit when the last one
      ends and its result is acknowledged. Second: cancel games and exit.
- [x] fastchess gets its own session, or the terminal's Ctrl-C hits it directly.
- [x] Backend: draining runners are skipped by dispatch and refused in the UI.
- [x] systemd: `KillMode=mixed` (the default sends SIGTERM to fastchess as well),
      `TimeoutStopSec=1h`, and `restart --no-block` in the deploy script. `uv run`
      forwards SIGTERM **[ran]**, so it stays.
- [x] `deploy-machineplay-cli` stops restarting the backend.

`tests/test_resume.py` covers a runner draining mid-session and one that connects
draining. On the local stack **[ran]**: Ctrl-C to a runner's process group with two
games playing, a uvicorn reload during the drain (the runner reconnected draining and
both games resumed), both results stored, and the runner exiting with no container
left.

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
