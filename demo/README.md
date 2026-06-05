# Drone Delivery — Demo & Fleet Simulator

A browser UI that logs in as one or more **drones**, picks up their auto-assigned
orders, and flies them to the customer — live on a map. You can log in several
drones at once and watch them serve orders in parallel, plus act as the
**operator** (an admin) to spawn orders and monitor the whole fleet.

![flow](https://img.shields.io/badge/login-→_assign_→_pickup_→_deliver-4da3ff)

## What it does

- **Log in drones** — each becomes an independent client with its own JWT.
- **Auto-fly & deliver** — a drone polls `GET /drones/me/assigned-order`, flies to
  the pickup (heartbeating its position the whole way), grabs the goods
  (`PATCH …assigned-order PICKED_UP`), flies to the dropoff, and delivers
  (`PATCH …DELIVERED`). Toggle it off to drive each step by hand.
- **Operator panel** — create orders (random, or click pickup + dropoff on the
  map). The backend auto-assigns each to the nearest free drone.
- **Break / fix** — break a drone mid-flight to watch its goods get handed off to
  another drone; fix it (an admin action) to return it to service.
- **Live map** — drones move in real time; pickups 📦 and dropoffs 🏁 are pinned.

## How the pieces fit

```
browser  ──>  demo/serve.py  ──>  FastAPI (localhost:8000)
  UI         static + /api proxy      the real API
             (adds X-Forwarded-For)
```

The login flow matches a user by **name + type + IP address**. The demo proxy
stamps a fixed `X-Forwarded-For` on every forwarded request, and the seed
provisions every user with that same IP — so logins always match regardless of
where the browser actually sits. The browser only ever talks to the proxy, so
there's no CORS to configure.

**Parked until logged in.** The backend auto-assigns each order to the nearest
*available* drone — so a drone you haven't logged into could grab an order and
then never fly it. To prevent that, the seed leaves the whole fleet **parked**
(`MAINTENANCE`, which assignment skips). Logging a drone in from the UI
**activates** it (an admin "fix": `MAINTENANCE → AVAILABLE`) at its seeded
position, so only drones you're actually controlling compete for orders.

## Run it

From the **project root** (not the `demo/` folder):

```bash
# 1. Start the backend (Postgres + Redis + API)
docker compose up --build -d
#    …or run it locally: poetry run uvicorn app.main:app --reload

# 2. Seed the demo users, drones and centers (idempotent)
poetry run python -m demo.seed

# 3. Serve the UI (static files + API proxy)
poetry run python -m demo.serve
```

Open **http://127.0.0.1:8080**.

### Try this

1. Click **Log in drone** a few times to bring up `skyhawk-1`, `skyhawk-2`, …
   (they default to *auto-fly*).
2. Hit **🎲 Random** a handful of times to spawn orders.
3. Watch the drones fan out, pick up, and deliver in parallel. Stats update at
   the top; the activity log scrolls at the bottom.
4. Break a delivering drone and watch its order get picked up by another one.

## Configuration

| What | Where | Default |
| ---- | ----- | ------- |
| Demo IP (login match) | `demo/config.py` `DEMO_IP` | `203.0.113.10` |
| Backend target | `API_TARGET` env / `demo/config.py` | `http://127.0.0.1:8000` |
| UI port | `PORT` env | `8080` |
| Fleet / operator names | `demo/config.py` **and** `demo/config.js` | `skyhawk-1..5`, `operator` |

> The login names live in two files — `config.py` (used by the seed) and
> `config.js` (used by the browser). Keep them in sync if you change the fleet.

### Reset between runs

```bash
poetry run python -m demo.seed --reset   # wipe orders/jobs, re-home the fleet
```

## Notes

- Sim speed (the per-drone slider) is deliberately unrealistic (hundreds–thousands
  of km/h) so trips finish in seconds. The backend's own ETA still uses
  `DRONE_SPEED_KMPH`.
- Movement is driven by the demo itself sending heartbeats, so the UI polls the
  API rather than using the SSE tracking stream.
