"""Provision the demo's users, drones and centers directly in the database.

``POST /api/v1/users`` is admin-only and an admin login itself needs a matching
record, so the very first users can't be created over the API — there's a
bootstrap chicken-and-egg. This script side-steps it by writing the rows
straight through the app's own models, exactly as the API would.

Run it once before launching the demo:

    poetry run python -m demo.seed          # provision (idempotent)
    poetry run python -m demo.seed --reset  # also wipe orders/jobs, re-home drones

Every user is created with ``ip_address = demo.config.DEMO_IP``; the demo proxy
(``demo/serve.py``) stamps that same address onto each forwarded request so the
IP check in the login flow always matches.
"""

import argparse
import asyncio

from sqlalchemy import delete, select

from app.core.database import SessionLocal, engine
from app.modules.centers.models import Center
from app.modules.drones.models import Drone, DroneStatus
from app.modules.jobs.models import Job
from app.modules.orders.models import Order
from app.modules.users.models import User, UserType
from demo.config import CENTERS, DEMO_IP, DRONES, END_USER_NAME, HOME_LAT, HOME_LNG, OPERATOR_NAME


def _drone_home(index: int) -> tuple[float, float]:
    """Scatter the fleet in a small ring around the home region so they're distinct on the map."""
    offsets = [
        (0.020, 0.018),
        (-0.022, 0.015),
        (0.016, -0.024),
        (-0.018, -0.020),
        (0.028, 0.000),
    ]
    dlat, dlng = offsets[index % len(offsets)]
    return HOME_LAT + dlat, HOME_LNG + dlng


async def _ensure_user(db, *, name: str, type: UserType) -> User:
    user = (await db.execute(select(User).where(User.name == name))).scalar_one_or_none()
    if user is None:
        user = User(name=name, ip_address=DEMO_IP, type=type)
        db.add(user)
        await db.flush()
        print(f"  + user {name!r} ({type.value})")
    elif user.ip_address != DEMO_IP or user.type != type:
        user.ip_address = DEMO_IP
        user.type = type
        print(f"  ~ user {name!r} updated (ip/type)")
    return user


async def seed() -> None:
    async with SessionLocal() as db:
        print("Seeding centers…")
        for name, lat, lng in CENTERS:
            existing = (await db.execute(select(Center).where(Center.name == name))).scalar_one_or_none()
            if existing is None:
                db.add(Center(name=name, lat=lat, lng=lng, is_active=True))
                print(f"  + center {name!r}")

        print("Seeding operator + end user…")
        await _ensure_user(db, name=OPERATOR_NAME, type=UserType.ADMIN)
        await _ensure_user(db, name=END_USER_NAME, type=UserType.END_USER)

        print("Seeding drones (parked until logged in)…")
        # Drones are seeded PARKED (MAINTENANCE) with a known position. The backend
        # only ever assigns orders to AVAILABLE drones, so a parked drone can't
        # silently grab an order the UI isn't there to fly. When you log a drone in,
        # the UI activates it (admin "fix": MAINTENANCE → AVAILABLE), and its seeded
        # position — which the nearest-drone query reads from the row — makes it
        # immediately assignable.
        for i, (name, serial) in enumerate(DRONES):
            user = await _ensure_user(db, name=name, type=UserType.DRONE)
            drone = (await db.execute(select(Drone).where(Drone.user_id == user.id))).scalar_one_or_none()
            lat, lng = _drone_home(i)
            if drone is None:
                db.add(
                    Drone(
                        serial_number=serial,
                        user_id=user.id,
                        status=DroneStatus.MAINTENANCE,
                        lat=lat,
                        lng=lng,
                    )
                )
                print(f"  + drone {serial!r} @ ({lat:.4f}, {lng:.4f})")
            else:
                drone.status = DroneStatus.MAINTENANCE
                drone.lat, drone.lng = lat, lng

        await _park_strays(db)
        await db.commit()
    print("Done. Provisioned with IP", DEMO_IP)


async def _park_strays(db) -> None:
    """Park any drone that isn't part of the demo fleet so it can't win assignments.

    A reused database can hold leftover drones from earlier runs/tests; left AVAILABLE they'd compete for (and strand) orders
    the UI can't serve. Set them to MAINTENANCE and clear their position so the nearest-drone query skips them.
    """
    serials = {serial for _, serial in DRONES}
    strays = (await db.execute(select(Drone).where(Drone.serial_number.notin_(serials)))).scalars().all()
    for drone in strays:
        drone.status = DroneStatus.MAINTENANCE
        drone.lat = drone.lng = None
    if strays:
        print(f"  ~ parked {len(strays)} stray drone(s) not in the demo fleet")


async def reset() -> None:
    """Wipe all orders/jobs and re-home every drone, leaving users intact.

    Handy between demo runs so the fleet starts idle and the map is clean.
    """
    serials = {serial for _, serial in DRONES}
    async with SessionLocal() as db:
        await db.execute(delete(Job))
        await db.execute(delete(Order))
        # Re-park the whole fleet at its home position; strays get their position
        # cleared too. Everything starts MAINTENANCE and is activated on UI login.
        by_serial = {s: i for i, (_, s) in enumerate(DRONES)}
        drones = (await db.execute(select(Drone))).scalars().all()
        for drone in drones:
            drone.status = DroneStatus.MAINTENANCE
            if drone.serial_number in serials:
                drone.lat, drone.lng = _drone_home(by_serial[drone.serial_number])
            else:
                drone.lat = drone.lng = None
        await db.commit()
    fleet = len(serials)
    print(f"Reset: cleared orders/jobs, re-homed {fleet} demo drone(s), parked all.")


async def main(do_reset: bool) -> None:
    await seed()
    if do_reset:
        await reset()
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed the drone-delivery demo data.")
    parser.add_argument("--reset", action="store_true", help="Also wipe orders/jobs and re-home the fleet.")
    args = parser.parse_args()
    asyncio.run(main(args.reset))
