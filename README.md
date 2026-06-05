# Drone Delivery API

An async-first **FastAPI** service for managing a fleet of delivery drones,
organized as a **modular monolith**, backed by **PostgreSQL** and **Redis**,
packaged with **Poetry**, and fully **Dockerized**.

End users submit delivery orders; the service auto-assigns each order to the
nearest available drone; drones report their position and carry the goods from
an origin to a destination; admins oversee orders and the fleet. A broken drone
stops and hands its goods off to another drone.

## Stack

| Concern            | Choice                                  |
| ------------------ | --------------------------------------- |
| Web framework      | FastAPI (async)                         |
| Package manager    | Poetry                                  |
| Database           | PostgreSQL 16 + SQLAlchemy 2.0 (async)  |
| Migrations         | Alembic (async env)                     |
| Cache / write-behind | Redis 7                               |
| Validation/config  | Pydantic v2 + pydantic-settings         |
| Auth               | Self-signed JWT (PyJWT), bearer token   |
| Resilience         | tenacity (retry/backoff on assignment)  |
| Real-time          | Server-Sent Events (live order tracking)|
| Runtime            | Uvicorn                                  |
| Containerization   | Docker + Docker Compose                 |

## How it works

The domain is modelled with three rows, kept deliberately separate:

- **Order** — the customer's request: an origin, a destination, and its
  customer-facing `status`.
- **Job** — the internal unit of work a drone actually serves (pickup/dropoff +
  the assigned drone). Splitting it from the order lets a broken drone's goods be
  re-posted as a *new* job at the drone's current location without disturbing the
  original order.
- **Drone** — a fleet member with a live position and a `status`.

**Push-based assignment.** Assignment is **push, not pull** — there is no
drone-side reserve/claim. When an order is submitted, a background task assigns
its job to the **nearest available drone** that has reported a position.
Candidates are ranked by great-circle distance (ties broken in favour of the
longest-idle drone) and the chosen row is locked `FOR UPDATE … SKIP LOCKED`, so
two concurrent assignments can never grab the same drone. If no drone is free the
task waits and retries (tenacity) until one frees up or `ASSIGN_WAIT_TIMEOUT_SECONDS`
elapses.

**The drone serves its job.** A drone reads its assignment
(`GET /drones/me/assigned-order`) and advances it: `PICKED_UP` to grab the goods,
then `DELIVERED` or `FAILED`. Completing an order frees the drone back to
`AVAILABLE`.

**Heartbeats are write-behind cached.** Drones post their position to
`/drones/me/heartbeat`. To spare the database the churn of a high-frequency
stream, each position is written to Redis and flushed to Postgres only once the
drone falls quiet (`DRONE_LOCATION_STALE_SECONDS`) by a background sweeper;
anything still cached is flushed on shutdown.

**Broken-drone handoff.** When a drone is marked broken — by itself via
`/drones/me/break` or by an admin via `PATCH /drones/{id}` — it stops
(`MAINTENANCE`), its order is `PAUSED`, and its goods are re-posted as a fresh job
at its last reported position so a *different* drone can collect them. Marking the
drone fixed later returns it to service but never reclaims those handed-off goods.

**Live progress & ETA.** Order detail and the SSE tracking stream report the
assigned drone's current location and an ETA derived from the remaining
great-circle distance ÷ `DRONE_SPEED_KMPH` (en-route orders include the pickup leg).

State machines:

| Entity | States |
| ------ | ------ |
| Order  | `PENDING → PICKED_UP → DELIVERED`; plus `CANCELLED` (withdrawn before pickup), `PAUSED` (carrier broke), `FAILED` |
| Job    | `PENDING → ASSIGNED → PICKED_UP → DELIVERED`; plus `CANCELLED`, `FAILED` |
| Drone  | `AVAILABLE → EN_ROUTE_TO_PICKUP → DELIVERING → AVAILABLE`; plus `MAINTENANCE`, `OUT_OF_SERVICE` |

## Project layout

```
app/
├── main.py                 # App factory + lifespan (starts the location sweeper)
├── api.py                  # Aggregates all module routers under /api/v1
├── dependencies.py         # Auth: get_current_user + role guards (require_admin, …)
├── pre_start.py            # Waits for Postgres + Redis before the app boots
├── core/                   # Cross-cutting infrastructure
│   ├── config.py           # Settings (env-driven)
│   ├── database.py         # Async engine, session, declarative Base
│   ├── security.py         # JWT sign/verify helpers
│   ├── redis.py            # Async Redis connection pool
│   ├── geo.py              # Haversine distance (Python helper + SQL expression)
│   └── logging.py          # Structured logging setup (optional JSON)
└── modules/                # Feature modules (each is self-contained)
    ├── health/             # Liveness probe
    │   └── router.py
    ├── users/              # Auth (JWT login) + user provisioning
    │   ├── models.py
    │   ├── schemas.py
    │   ├── service.py
    │   └── router.py
    ├── orders/             # End-user orders + admin order management
    │   ├── models.py
    │   ├── schemas.py
    │   ├── service.py
    │   └── router.py
    ├── drones/             # Drone lifecycle, admin fleet, assignment engine
    │   ├── models.py
    │   ├── schemas.py
    │   ├── service.py
    │   ├── router.py
    │   └── location_cache.py  # Redis write-behind cache for heartbeats
    ├── jobs/               # Internal assignment unit (the row a drone serves)
    │   └── models.py
    └── centers/            # Drone home bases (distribution centers)
        ├── models.py
        ├── schemas.py
        ├── service.py
        └── router.py

alembic/                    # Database migrations
tests/                      # Pytest suite
```

Each **module** owns its `models`, `schemas`, `service`, and `router`. To add a
feature, create `app/modules/<name>/` and register its router in `app/api.py`.

## Authentication & authorization

The API is authenticated with a **self-signed JWT** carried as a bearer token.
Tokens are minted by `POST /api/v1/auth/login`, which takes a `name` and a user
`type` — `ADMIN`, `END_USER`, or `DRONE` (no password; the service is assumed to
sit behind an allow list). Users are provisioned out-of-band by an admin, so a
login only succeeds when the `name`, `type`, **and the caller's IP address** all
match an existing record.

```bash
# 1. Obtain a token (name + type + caller IP must match a provisioned user)
curl -s -X POST http://localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"name": "alice", "type": "ADMIN"}'
# -> {"access_token": "<jwt>", "token_type": "bearer", "expires_in": 3600}

# 2. Call protected endpoints with the bearer token
curl -s http://localhost:8000/api/v1/auth/me \
  -H "Authorization: Bearer <jwt>"
```

Protected routes depend on `get_current_user`, which validates the token and
exposes the caller's identity (`id`, `name`, `type`) straight from its claims —
no database round-trip per request. Role-restricted endpoints add a guard from
`app/dependencies.py`:

```python
from app.dependencies import require_admin

@router.get("/drones", dependencies=[Depends(require_admin)])
async def list_drones(...): ...
```

`require_admin`, `require_end_user`, `require_drone`, and the shared
`require_end_user_or_admin` return `403` for the wrong type; missing, invalid, or
expired tokens return `401`. Logging in with an unknown name, a mismatched type,
or from an unexpected IP returns `401`.

Configure signing via `.env`: `JWT_SECRET_KEY` (required), `JWT_ALGORITHM`
(default `HS256`), `JWT_ISSUER`, and `ACCESS_TOKEN_EXPIRE_MINUTES`.

### Provisioning users

Admins create users (and the backing drone for a `DRONE`) via `POST /api/v1/users`:

```bash
# Provision an end user
curl -s -X POST http://localhost:8000/api/v1/users \
  -H "Authorization: Bearer <admin-jwt>" -H 'Content-Type: application/json' \
  -d '{"name": "bob", "ip_address": "203.0.113.7", "type": "END_USER"}'

# Provision a drone (serial_number is required for DRONE, rejected otherwise)
curl -s -X POST http://localhost:8000/api/v1/users \
  -H "Authorization: Bearer <admin-jwt>" -H 'Content-Type: application/json' \
  -d '{"name": "drone-1", "ip_address": "203.0.113.8", "type": "DRONE", "serial_number": "DRN-0001"}'
```

## API reference

All routes are under the `/api/v1` prefix. Interactive docs are at `/docs`.

### Auth & users

| Method | Path           | Access | Purpose                              |
| ------ | -------------- | ------ | ------------------------------------ |
| POST   | `/auth/login`  | public | Issue a JWT for a provisioned user   |
| GET    | `/auth/me`     | any    | Inspect the current token's identity |
| POST   | `/users`       | admin  | Provision a new user (or drone)      |

### Orders — end users & admins

| Method | Path                  | Access            | Purpose                                                   |
| ------ | --------------------- | ----------------- | --------------------------------------------------------- |
| POST   | `/orders`             | end user / admin  | Submit an order (origin + destination)                    |
| GET    | `/orders`             | end user / admin  | List orders (own; **all** for admins); filter + paginate  |
| GET    | `/orders/{id}`        | end user / admin  | Order detail: progress, live location, ETA                |
| GET    | `/orders/{id}/track`  | end user / admin  | Stream the drone's live location/ETA as Server-Sent Events|
| DELETE | `/orders/{id}`        | end user          | Withdraw an order not yet picked up (`409` after pickup)  |
| PATCH  | `/orders/{id}`        | admin             | Change an order's origin and/or destination               |

### Drones — the drone itself

All `/drones/me/...` routes are scoped to the calling drone (resolved from the JWT);
a drone can only ever act on its own job/order.

| Method | Path                        | Access | Purpose                                                  |
| ------ | --------------------------- | ------ | -------------------------------------------------------- |
| GET    | `/drones/me/assigned-order` | drone  | Get the order it is currently assigned                   |
| PATCH  | `/drones/me/assigned-order` | drone  | Advance it: `PICKED_UP` (grab) / `DELIVERED` / `FAILED`  |
| POST   | `/drones/me/break`          | drone  | Mark itself broken and hand off its goods                |
| POST   | `/drones/me/heartbeat`      | drone  | Update its `lat`/`lng` and get a status snapshot         |

### Drones — admin fleet management

| Method | Path             | Access | Purpose                                                    |
| ------ | ---------------- | ------ | ---------------------------------------------------------- |
| GET    | `/drones`        | admin  | List the fleet (status filter + pagination)                |
| PATCH  | `/drones/{id}`   | admin  | Mark a drone broken/fixed and/or rename its serial number  |

### Centers — drone home bases

Distribution centers are the bases a drone flies home to; the nearest-center
lookup is what a drone uses to choose one.

| Method | Path                          | Access | Purpose                                       |
| ------ | ----------------------------- | ------ | --------------------------------------------- |
| POST   | `/centers`                    | admin  | Register a new center                         |
| GET    | `/centers`                    | any    | List centers (filter by active state)         |
| GET    | `/centers/nearest?lat=&lng=`  | any    | Nearest active center to a point + distance   |
| GET    | `/centers/{id}`               | any    | Get a center by id                            |
| PATCH  | `/centers/{id}`               | admin  | Update a center                               |

### Health

| Method | Path      | Access | Purpose        |
| ------ | --------- | ------ | -------------- |
| GET    | `/health` | public | Liveness probe |

Postgres and Redis readiness are checked once at container startup (`app.pre_start`)
before migrations run, rather than per request.

## Quick start (Docker — recommended)

```bash
cp .env.example .env
docker compose up --build
```

- API:    http://localhost:8000
- Docs:   http://localhost:8000/docs
- Health: http://localhost:8000/api/v1/health

On container start the entrypoint waits for Postgres + Redis, runs migrations
(`alembic upgrade head`), then launches the API.

## Local development (without Docker)

```bash
poetry install
# Start Postgres + Redis (e.g. via docker compose up postgres redis)
poetry run alembic upgrade head
poetry run uvicorn app.main:app --reload
```

## Configuration

Copy `.env.example` to `.env` and adjust as needed. The essentials:

- **JWT** — `JWT_SECRET_KEY` (required), `JWT_ALGORITHM`, `JWT_ISSUER`, `ACCESS_TOKEN_EXPIRE_MINUTES`
- **PostgreSQL** — `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`
- **Redis** — `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, `REDIS_PASSWORD`
- **App / logging / CORS** — `ENVIRONMENT`, `DEBUG`, `API_V1_PREFIX`, `LOG_LEVEL`, `LOG_JSON`, `BACKEND_CORS_ORIGINS`

Optional tunables (sensible defaults in `app/core/config.py`):

- **Assignment** — `ASSIGN_WAIT_TIMEOUT_SECONDS`, `ASSIGN_WAIT_POLL_SECONDS`
- **Drones** — `DRONE_SPEED_KMPH`, `DRONE_LOCATION_STALE_SECONDS`, `DRONE_LOCATION_SWEEP_SECONDS`
- **Order tracking** — `ORDER_TRACK_INTERVAL_SECONDS`, `ORDER_TRACK_MAX_SECONDS`

## Testing

The Pytest suite covers auth, security, the order/drone lifecycles, the
assignment engine, the broken-drone handoff, the Redis location cache, the geo
math, centers, and health.

```bash
make test          # run the suite in Docker (Postgres + Redis provided)
make test-local    # run pytest against your local services
```

## Common commands

```bash
make up            # docker compose up --build
make down          # stop and remove containers
make logs          # tail API logs
make test          # run pytest in a disposable container
make test-local    # run pytest locally
make lint          # ruff + mypy
make format        # run pre-commit hooks
make migration m="add table"   # autogenerate a migration
make migrate       # apply migrations
make shell         # open a shell in the running API container
```
