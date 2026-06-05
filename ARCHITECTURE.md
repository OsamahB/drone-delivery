# Architecture

This document describes how the Drone Delivery API is implemented and, in
particular, how an **order flows** through the system from submission to
delivery — including the failure and handoff paths. It complements the
[README](README.md) (which covers setup and the API surface) by explaining the
*why* behind the structure and the runtime behaviour of each stage.

- [1. Architectural style](#1-architectural-style)
- [2. Runtime topology](#2-runtime-topology)
- [3. Code structure & layering](#3-code-structure--layering)
- [4. The domain model: Order, Job, Drone](#4-the-domain-model-order-job-drone)
- [5. The order flow](#5-the-order-flow) ← the core of this document
- [6. State machines](#6-state-machines)
- [7. Cross-cutting concerns](#7-cross-cutting-concerns)
- [8. Key design decisions & trade-offs](#8-key-design-decisions--trade-offs)

---

## 1. Architectural style

The service is an **async-first, modular monolith** built on FastAPI.

- **Modular monolith** — one deployable process, internally split into
  self-contained feature modules (`users`, `orders`, `drones`, `jobs`,
  `centers`, `health`). Each module owns its own `models`, `schemas`, `service`
  and `router`. Modules talk to each other through their **service classes**,
  not by reaching into each other's tables. This keeps the boundaries that would
  let any module later be extracted into its own service, without paying the
  operational cost of microservices up front.
- **Layered within a module** — every request passes through three layers with
  a strict dependency direction:

  ```
  router  (transport: HTTP, status codes, auth guards, (de)serialisation)
     │
     ▼
  service (domain logic, transactions, state transitions)  ← transport-agnostic
     │
     ▼
  models  (SQLAlchemy ORM rows)  +  schemas (Pydantic DTOs)
  ```

  Services raise **plain domain exceptions** (e.g. `OrderNotFoundError`,
  `OrderNotCancellableError`) and the router maps them to HTTP status codes via a
  small `_STATUS_BY_ERROR` table. The service never imports `HTTPException`, so
  the same logic could be driven by gRPC, a CLI, or a test without change.
- **Async end-to-end** — async SQLAlchemy 2.0 over asyncpg, async Redis, and
  `async def` handlers, so the event loop is never blocked on I/O.

---

## 2. Runtime topology

```mermaid
flowchart TB
    subgraph clients["Clients"]
        EU["End user"]
        AD["Admin"]
        DR["Drone"]
    end

    subgraph app["FastAPI process (app.main:app)"]
        direction TB
        RT["Routers /api/v1/*"]
        SVC["Services<br/>(Order / Drone / User / Center)"]
        BG["BackgroundTasks<br/>(assignment, reassignment)"]
        SW["Location sweeper<br/>(lifespan task)"]
        RT --> SVC
        SVC --> BG
    end

    PG[("PostgreSQL 16<br/>source of truth")]
    RD[("Redis 7<br/>heartbeat write-behind cache")]

    EU -->|HTTPS + JWT| RT
    AD -->|HTTPS + JWT| RT
    DR -->|HTTPS + JWT| RT

    SVC --> PG
    SVC --> RD
    BG --> PG
    SW --> RD
    SW --> PG
```

| Component | Role |
| --------- | ---- |
| **FastAPI app** | Serves all `/api/v1` routes; hosts background tasks and the lifespan-managed location sweeper. |
| **PostgreSQL** | System of record for users, orders, jobs, drones, centers. All state transitions commit here. |
| **Redis** | Write-behind cache for high-frequency drone heartbeats; also the lock that elects a single sweeper across workers. |
| **Background tasks** | FastAPI `BackgroundTasks` run *after* the response is sent (drone assignment, handoff reassignment). Each opens its **own** DB session because the request-scoped one is already closed. |
| **Location sweeper** | A loop started in the [lifespan](app/main.py) that periodically flushes stale cached positions to Postgres, and flushes everything on shutdown. |

Readiness of Postgres and Redis is checked once at container start
([`app/pre_start.py`](app/pre_start.py)) before migrations run — not per request.

---

## 3. Code structure & layering

```
app/
├── main.py            # App factory + lifespan (starts the location sweeper)
├── api.py             # Aggregates all module routers under /api/v1
├── dependencies.py    # get_current_user + role guards (require_admin, …)
├── pre_start.py       # Waits for Postgres + Redis before boot
├── core/              # Cross-cutting infrastructure
│   ├── config.py      # Env-driven Settings (pydantic-settings)
│   ├── database.py    # Async engine, SessionLocal, declarative Base
│   ├── security.py    # JWT sign/verify
│   ├── redis.py       # Async Redis connection pool
│   ├── geo.py         # Haversine — Python helper + SQL expression twin
│   └── logging.py     # Structured logging
└── modules/
    ├── users/         # Auth (JWT login) + provisioning
    ├── orders/        # End-user orders + admin order management
    ├── drones/        # Drone lifecycle, admin fleet, assignment engine
    │   └── location_cache.py  # Redis write-behind cache + sweeper
    ├── jobs/          # Internal unit of work (models only)
    └── centers/       # Drone home bases (distribution centers)
```

A few conventions worth calling out, because they shape every flow below:

- **Service construction is dependency-injected.** Routers depend on
  `get_order_service` / `get_drone_service`, which build a service bound to a
  request-scoped DB session (and a Redis client where needed). Background tasks
  and the SSE stream instead open their **own** short-lived sessions via
  `SessionLocal()` — see [`OrderService.iter_order_tracking`](app/modules/orders/service.py)
  and [`_post_create`](app/modules/orders/service.py).
- **Identity comes from the token, not the database.**
  [`get_current_user`](app/dependencies.py) decodes the JWT and returns a
  `CurrentUser` straight from its claims — no per-request user lookup.
- **Locks are explicit.** Mutating paths select rows `FOR UPDATE` (and the
  assignment engine adds `SKIP LOCKED`) so concurrent requests serialise
  correctly. This is the backbone of the assignment guarantees in §5.2.

---

## 4. The domain model: Order, Job, Drone

The single most important design decision is that the customer's **Order** and
the drone's **unit of work** are *separate rows*:

| Entity | File | Meaning |
| ------ | ---- | ------- |
| **Order** | [orders/models.py](app/modules/orders/models.py) | The customer's request: `pickup` + `dropoff` coordinates and a customer-facing `status`. One per submission, owned by a user. |
| **Job** | [jobs/models.py](app/modules/jobs/models.py) | The internal task a drone actually serves: its own `pickup`/`dropoff`, the assigned `drone_id`, and a `status`. **One order can spawn several jobs over its life.** |
| **Drone** | [drones/models.py](app/modules/drones/models.py) | A fleet member with a live `lat`/`lng`, a `status`, and `available_at` (used for fair tie-breaking). |

```mermaid
erDiagram
    USER ||--o{ ORDER : "submits"
    USER ||--o| DRONE : "backs (DRONE type)"
    ORDER ||--o{ JOB : "is served by 1+"
    DRONE ||--o{ JOB : "works"

    ORDER {
        uuid id
        uuid user_id
        float pickup_lat
        float pickup_lng
        float dropoff_lat
        float dropoff_lng
        enum status
        jsonb status_logs
    }
    JOB {
        uuid id
        uuid order_id
        uuid drone_id "nullable"
        float pickup_lat
        float pickup_lng
        float dropoff_lat
        float dropoff_lng
        enum status
        jsonb status_logs
    }
    DRONE {
        uuid id
        string serial_number
        uuid user_id
        enum status
        float lat "nullable"
        float lng "nullable"
        timestamptz available_at
    }
```

**Why split Order from Job?** Because a delivery can change hands. When a drone
breaks mid-flight, its current job is failed and a **brand-new job** is posted at
the broken drone's location so a *different* drone can collect the goods — all
while the original Order keeps its identity, its owner, and its full history. The
Order is what the customer tracks; the Job is the disposable, re-postable work
item. (This is the mechanism behind §5.7.)

Both Order and Job carry a `status_logs` JSONB column — an append-only trail of
`{status, timestamp, reason?}` entries — so the full progress history of a
delivery is auditable from the row itself, and surfaced to the customer in the
order-detail response.

---

## 5. The order flow

This section traces a delivery end to end. The happy path is
**submit → assign → grab → deliver**; the remaining subsections cover tracking
and the alternate paths (withdraw, retarget, break/handoff).

### End-to-end happy path

```mermaid
sequenceDiagram
    autonumber
    participant EU as End user
    participant OR as Orders router
    participant OS as OrderService
    participant PG as PostgreSQL
    participant BG as Background task
    participant DS as DroneService
    participant DRN as Drone

    EU->>OR: POST /orders {origin, destination}
    OR->>OS: create_order(...)
    OS->>PG: INSERT order (PENDING) + job (PENDING)
    OS-->>OR: order
    OR-->>EU: 201 Created (status=PENDING)
    Note over OS,BG: response already sent
    OS->>BG: schedule _post_create(job_id)

    BG->>DS: assign_drone_to_job(job_id)
    loop until a drone frees up or timeout
        DS->>PG: nearest AVAILABLE drone<br/>FOR UPDATE SKIP LOCKED
    end
    DS->>PG: drone → EN_ROUTE_TO_PICKUP,<br/>job → ASSIGNED (order stays PENDING)

    DRN->>OR: GET /drones/me/assigned-order
    OR-->>DRN: job + order detail

    DRN->>OR: PATCH /drones/me/assigned-order {PICKED_UP}
    OR->>DS: grab_order()
    DS->>PG: job+order → PICKED_UP, drone → DELIVERING

    DRN->>OR: PATCH /drones/me/assigned-order {DELIVERED}
    OR->>DS: complete_order(delivered=True)
    DS->>PG: job+order → DELIVERED, drone → AVAILABLE
```

### 5.1 Submission

[`OrderService.create_order`](app/modules/orders/service.py) inserts an **Order**
(`PENDING`) and its first **Job** (`PENDING`) inside a single transaction. The
order is flushed first so its DB-generated `id` can be used as the job's foreign
key, then both commit together.

Assignment is deliberately **not** done inline. Instead the service schedules a
FastAPI background task, `_post_create(job_id)`, and returns immediately — so the
customer gets a `201` with a `PENDING` order without waiting on drone matching.
The background task opens its **own** session (the request's is already closed)
and calls the assignment engine.

### 5.2 Assignment — push-based, nearest-drone, concurrency-safe

This is the heart of the system: [`DroneService.assign_drone_to_job`](app/modules/drones/service.py).

Assignment is **push, not pull**. There is no drone-side "reserve/claim"
endpoint; when a job needs a drone, the engine pushes it to the best candidate.
(The "reserve a job" acceptance criterion is satisfied by this server-side
matching rather than a client-driven claim.)

1. **Guard against duplicates.** If the job is no longer `PENDING` (e.g. a
   duplicate background task fired), it returns immediately.
2. **Find the nearest available drone** — [`_get_nearest_available_drone`](app/modules/drones/service.py):
   ```sql
   SELECT * FROM drones
   WHERE status = 'AVAILABLE' AND lat IS NOT NULL AND lng IS NOT NULL
   ORDER BY <haversine distance to pickup> ASC, available_at ASC
   LIMIT 1
   FOR UPDATE SKIP LOCKED
   ```
   - Only **idle drones that have reported a position** are candidates.
   - Ranking is by **great-circle distance** computed *in the database* via
     [`haversine_km_expr`](app/core/geo.py), so the fleet is never materialised
     into Python to be sorted.
   - Ties break toward the **longest-idle** drone (`available_at ASC`), spreading
     work fairly.
   - `FOR UPDATE SKIP LOCKED` is the concurrency guarantee: two simultaneous
     assignments can never select the same drone — the second skips the locked
     row and takes the next-nearest.
3. **Wait and retry if the fleet is busy** — [`_wait_for_available_drone`](app/modules/drones/service.py)
   wraps the lookup in `tenacity`: re-check every `ASSIGN_WAIT_POLL_SECONDS`
   (default 10s) for up to `ASSIGN_WAIT_TIMEOUT_SECONDS` (default 15 min). Between
   polls it rolls back so no idle transaction is held open.
4. **Commit the assignment.** The chosen drone moves to `EN_ROUTE_TO_PICKUP` and
   the job to `ASSIGNED` (recording `drone_id`). A placeholder `_send_drone_command`
   marks where a real fleet-control integration would dispatch the route.
5. **No drone in time → fail.** If the timeout elapses, [`_fail_job`](app/modules/drones/service.py)
   marks both job and order `FAILED` with a `"No available drone"` reason.

> **The order stays `PENDING` through assignment.** It only advances to
> `PICKED_UP` when the drone actually grabs the goods. This is intentional: a
> drone may be en route, but until the goods are physically collected the
> customer can still **withdraw** the order (§5.6).

### 5.3 The drone reads and serves its job

The drone polls [`GET /drones/me/assigned-order`](app/modules/drones/router.py),
scoped to itself via the JWT (`/drones/me/...` always resolves the drone from
`current_user.id` — a drone can only ever act on its own work). The returned
`origin` is whatever the job encodes, which transparently handles both a normal
pickup and a handoff pickup (§5.7).

### 5.4 Pickup (grab)

`PATCH /drones/me/assigned-order {status: PICKED_UP}` →
[`DroneService.grab_order`](app/modules/drones/service.py). It locks the drone,
its `ASSIGNED` job, and the order (all `FOR UPDATE`), then advances **job →
`PICKED_UP`, order → `PICKED_UP`, drone → `DELIVERING`** in one transaction.
After this point withdrawal is rejected.

### 5.5 Delivery or failure

`PATCH /drones/me/assigned-order {status: DELIVERED | FAILED}` →
[`DroneService.complete_order`](app/modules/drones/service.py). It marks the job
and order to the terminal state and frees the drone back to `AVAILABLE`, stamping
`available_at = now`. Crucially it first **persists the drone's cached position**
(`_persist_cached_location`) so the freed drone re-enters the nearest-drone search
ranked from where it actually finished, not a stale point.

### 5.6 Tracking & ETA (live, while in flight)

Customers (and admins) can follow an order two ways, both in
[orders/router.py](app/modules/orders/router.py):

- **`GET /orders/{id}`** — a point-in-time detail view with progress trail, live
  location, and ETA.
- **`GET /orders/{id}/track`** — a **Server-Sent Events** stream that re-emits a
  fresh snapshot every `ORDER_TRACK_INTERVAL_SECONDS`, until the order reaches a
  terminal state or the `ORDER_TRACK_MAX_SECONDS` lifetime cap (clients may
  reconnect to keep following).

Two implementation details make these accurate and cheap:

- **Live-location overlay.** A drone's row position lags reality because
  heartbeats are cached in Redis (§7.2). Both read paths call
  [`_overlay_cached_location`](app/modules/orders/service.py), which overlays the
  *cached* position onto the drone object **for the response only** (the session
  is never committed), falling back to the persisted row when nothing is cached.
- **ETA** ([`_estimate_eta_seconds`](app/modules/orders/service.py)) is remaining
  great-circle distance ÷ `DRONE_SPEED_KMPH`. While the order is still `PENDING`
  the estimate includes the drone→pickup leg *plus* pickup→dropoff; once
  `PICKED_UP` only the remaining dropoff leg counts.
- The SSE stream **does not** pin the request's DB connection: each tick opens a
  short-lived `SessionLocal()` and owns its own Redis client, so a long-lived
  stream never holds a pooled connection hostage.

### 5.7 Alternate path: withdrawal

[`OrderService.withdraw_order`](app/modules/orders/service.py) (end-user only,
`DELETE /orders/{id}`) succeeds **only while the order is `PENDING`**; once
`PICKED_UP` it raises `OrderNotCancellableError` → `409`. On success it:

1. Sets the order `CANCELLED`.
2. Cancels the live backing job(s) (`PENDING`/`ASSIGNED`).
3. **Recalls a dispatched drone** — if a job already had a drone `EN_ROUTE_TO_PICKUP`,
   that drone is returned to `AVAILABLE` so it isn't stranded heading to a pickup
   that no longer exists.

### 5.8 Alternate path: admin retargeting

[`OrderService.update_order`](app/modules/orders/service.py) (admin only,
`PATCH /orders/{id}`) changes an order's origin and/or destination and **keeps
the backing job(s) in sync**, since the job is what the drone actually serves — a
drone already en route simply re-reads the job and heads to the new coordinates.
The rules:

- **Terminal** orders can't be edited.
- The **origin** may only move while `PENDING` — after pickup the origin no longer
  reflects where the goods are.
- The **destination** may change any time the order is non-terminal.

### 5.9 Alternate path: broken-drone handoff

The defining edge case. A drone is marked broken either by itself
(`POST /drones/me/break`) or by an admin (`PATCH /drones/{id}` →
`MAINTENANCE`). Both routes converge on [`_apply_break`](app/modules/drones/service.py),
so the behaviour is identical:

```mermaid
flowchart TD
    BREAK["Drone marked broken"] --> REFRESH["Refresh drone position<br/>from heartbeat cache"]
    REFRESH --> Q{"Has an active job?"}
    Q -->|"No"| MNT
    Q -->|"Job ASSIGNED<br/>(not yet picked up)"| REOPEN["Re-open SAME job:<br/>drone_id = NULL, status = PENDING<br/>(goods still at origin)"]
    Q -->|"Job PICKED_UP<br/>(goods aboard)"| LOC{"Drone has a<br/>known position?"}
    LOC -->|"Yes"| HANDOFF["Old job → FAILED<br/>Order → PAUSED<br/>NEW handoff job at drone's location → dropoff"]
    LOC -->|"No"| FAIL["Old job → FAILED<br/>Order → FAILED<br/>(manual recovery)"]
    REOPEN --> MNT["Drone → MAINTENANCE"]
    HANDOFF --> MNT
    FAIL --> MNT
    MNT --> REASSIGN["If a job needs a drone,<br/>re-run assignment engine<br/>(background task)"]
```

The three cases:

- **Not yet picked up (`ASSIGNED`)** — the goods are still at the origin, so the
  *same* job is simply re-opened (`drone_id` cleared, back to `PENDING`).
- **Picked up, drone has a position** — the in-flight job is `FAILED`, the order
  is `PAUSED`, and a **brand-new handoff job** is created at the drone's current
  location (pickup) → original dropoff, so a *different* drone collects the goods.
  Using a fresh job (rather than re-opening the old one) preserves the broken
  delivery's history and ensures the goods survive even if the drone is later
  marked fixed.
- **Picked up, no known position** — the goods can't be located, so the order is
  `FAILED` for manual recovery rather than dispatching a rescue to the wrong place.

In all cases the drone moves to `MAINTENANCE`. If a job now needs a drone, the
engine is re-run via a background task ([`_reassign_job`](app/modules/drones/service.py)),
which proposes a currently-available — and therefore different — drone.

> **Per the project rule, marking a drone fixed never reclaims handed-off goods.**
> Because the abandoned delivery lives on a *separate* job,
> [`admin_update_drone`](app/modules/drones/service.py) with `mark_fixed` only
> returns the drone to `AVAILABLE`; the handoff job has already moved on to
> another drone. `mark_fixed` is rejected unless the drone is actually in
> `MAINTENANCE`, so a busy drone is never silently freed mid-flight. A rename and
> a status change in the same request are applied atomically — a clash on either
> rolls back the whole edit.

---

## 6. State machines

The three entities advance through distinct but coordinated lifecycles. The Job
is the bridge: it tracks the *physical* work, while the Order tracks the
*customer-facing* state.

### Order

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> PICKED_UP: drone grabs goods
    PENDING --> CANCELLED: owner withdraws
    PENDING --> FAILED: no drone available
    PICKED_UP --> DELIVERED: drone delivers
    PICKED_UP --> FAILED: delivery failed / broke w/ no location
    PICKED_UP --> PAUSED: carrier broke (awaiting handoff)
    PAUSED --> PICKED_UP: handoff drone grabs goods
    DELIVERED --> [*]
    CANCELLED --> [*]
    FAILED --> [*]
```

### Job

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> ASSIGNED: drone assigned
    PENDING --> CANCELLED: order withdrawn
    PENDING --> FAILED: no drone available
    ASSIGNED --> PICKED_UP: drone grabs goods
    ASSIGNED --> PENDING: carrier broke before pickup (re-opened)
    ASSIGNED --> CANCELLED: order withdrawn
    PICKED_UP --> DELIVERED: delivered
    PICKED_UP --> FAILED: failed / carrier broke (a new handoff job is created)
    DELIVERED --> [*]
    CANCELLED --> [*]
    FAILED --> [*]
```

### Drone

```mermaid
stateDiagram-v2
    [*] --> AVAILABLE
    AVAILABLE --> EN_ROUTE_TO_PICKUP: assigned a job
    EN_ROUTE_TO_PICKUP --> DELIVERING: grabbed goods
    EN_ROUTE_TO_PICKUP --> AVAILABLE: order withdrawn (recalled)
    DELIVERING --> AVAILABLE: delivered / failed
    AVAILABLE --> MAINTENANCE: marked broken
    EN_ROUTE_TO_PICKUP --> MAINTENANCE: marked broken
    DELIVERING --> MAINTENANCE: marked broken (goods handed off)
    MAINTENANCE --> AVAILABLE: marked fixed
```

`OUT_OF_SERVICE` exists in the enum for a decommissioned drone but is not entered
by any current flow.

---

## 7. Cross-cutting concerns

### 7.1 Authentication & authorization

- **Login** ([users/router.py](app/modules/users/router.py)) mints a self-signed
  JWT for a provisioned `name` + `type`. There's no password — the API is assumed
  to sit behind an allow list — so a login matches against an existing record plus
  a per-type credential: an **IP address** for admins/end-users, or the hardware
  **serial number** for drones (which roam between networks). See
  [`UserService.authenticate`](app/modules/users/service.py).
- **Per-request auth** ([dependencies.py](app/dependencies.py)) decodes the bearer
  token and builds `CurrentUser` from its claims — **no DB round-trip**. Role
  guards (`require_admin`, `require_end_user`, `require_drone`,
  `require_end_user_or_admin`) are thin dependencies that `403` on the wrong type;
  missing/invalid/expired tokens `401`.

### 7.2 Heartbeats: write-behind location cache

Drones beat their position frequently. Writing each beat to Postgres would be a
row `UPDATE` + commit per beat per drone. Instead
[`DroneService.update_location`](app/modules/drones/service.py) writes the
position to **Redis** ([`DroneLocationCache`](app/modules/drones/location_cache.py)):

- Each position is a Redis hash; a sorted set (`drone:location:dirty`) scored by
  heartbeat time indexes which drones hold an unpersisted position, written
  together in one `MULTI/EXEC`.
- A background **sweeper** ([`run_location_sweeper`](app/modules/drones/location_cache.py))
  runs every `DRONE_LOCATION_SWEEP_SECONDS` and flushes to Postgres only the
  positions that have gone `DRONE_LOCATION_STALE_SECONDS` without a new beat — i.e.
  it persists a drone's *resting* position once it falls quiet, collapsing a burst
  of beats into a single write.
- Under a multi-worker deployment every process runs the loop, so each tick first
  claims a short-lived Redis lock (`SET NX EX`); only the claimant sweeps, and the
  lock's TTL paces the global cadence.
- Anything still cached is flushed on shutdown via the lifespan
  (`flush_all_locations`), so a restart loses no position.

Reads that must reflect *now* (order detail, tracking, and the pickup point for a
handoff) overlay the cached position on top of the row, as described in §5.6.

### 7.3 Concurrency & transactions

- Mutating service methods load their target rows `FOR UPDATE`, so concurrent
  actions on the same order/drone serialise rather than racing.
- The assignment engine's `FOR UPDATE SKIP LOCKED` is what makes parallel
  assignments safe (§5.2).
- Each logical operation is one transaction; background tasks and the SSE stream
  use their own sessions because they outlive the originating request.

### 7.4 Resilience & configuration

- **Retry/backoff** via `tenacity` on assignment (poll for a free drone within a
  bounded window).
- **Bounded everything** — list endpoints paginate; the tracking stream has a hard
  lifetime cap; the assignment wait has a timeout that fails the order cleanly.
- **Config** is entirely env-driven through [`Settings`](app/core/config.py)
  (`pydantic-settings`), with sensible defaults for the assignment, drone-speed,
  location-cache, and tracking tunables. Secrets use `SecretStr`.

---

## 8. Key design decisions & trade-offs

| Decision | Rationale | Trade-off |
| -------- | --------- | --------- |
| **Order/Job split** | Lets a broken drone's goods be re-posted as a *new* job without disturbing the customer's order or losing history. | A delivery is two rows, and reads sometimes join order ↔ job. |
| **Push assignment (no drone-side claim)** | Server picks the optimal (nearest, fairest) drone and guarantees no double-assignment via DB locks. | No room for a drone to decline; matching quality depends on fresh positions. |
| **Order stays `PENDING` until grab** | Preserves the customer's right to withdraw right up to physical pickup. | "Assigned but not picked up" is represented at the *job* level, not the order. |
| **Assignment in a background task** | Submission returns instantly; matching (which may wait minutes) happens off the request path. | Assignment failures surface on the order's status/logs, not in the POST response. |
| **Write-behind heartbeats in Redis** | Spares Postgres a high-frequency write stream; one resting write per quiet drone. | A drone's *row* lags; live reads must overlay the cache, and a crash can lose at most the last unflushed beats. |
| **Identity from JWT claims** | No per-request user lookup. | Revoking a user/role only takes effect when the token expires. |
| **Modular monolith** | Clear module boundaries with single-process simplicity. | Shared database; modules are isolated by convention + service APIs, not by process. |

### Known simplifications

- Waiting jobs each poll independently for a free drone rather than draining a
  shared FIFO queue (noted as a `TODO` in the assignment engine) — fine for
  modest fleets, but under heavy contention a queue would give fairer ordering.
- `_send_drone_command` is a placeholder for real fleet-control dispatch.
- `discard` in the location cache uses a check-then-remove that can, in a
  sub-millisecond race, drop a single beat (the prior position remains in the DB);
  deemed an acceptable trade to avoid a Lua script.

---

*See the [README](README.md) for setup, the full API reference, and configuration
options; [ProjectRequirements.md](ProjectRequirements.md) for the original
acceptance criteria.*
