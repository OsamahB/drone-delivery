from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError

from app.core.security import create_access_token
from app.main import app
from app.modules.drones.models import Drone, DroneStatus
from app.modules.drones.service import (
    DroneAlreadyExistsError,
    DroneNotFixableError,
    DroneNotFoundError,
    DroneService,
    NoAssignedOrderError,
    get_drone_service,
)
from app.modules.jobs.models import Job, JobStatus
from app.modules.orders.models import Order, OrderStatus

_RIYADH = {"lat": 24.7136, "lng": 46.6753}
_JEDDAH = {"lat": 21.4858, "lng": 39.1925}


# ---------------------------------------------------------------------------
# Endpoint tests: auth, routing, response shaping and error mapping, against a
# fake service (no database), in the style of tests/test_orders.py.
# ---------------------------------------------------------------------------


def _make_drone(
    *,
    status: DroneStatus = DroneStatus.AVAILABLE,
    lat: float | None = 24.7136,
    serial_number: str = "DRN-0001",
) -> Drone:
    return Drone(
        id=uuid4(),
        serial_number=serial_number,
        user_id=uuid4(),
        status=status,
        lat=lat,
        lng=46.6753 if lat is not None else None,
        available_at=datetime.now(UTC),
    )


def _make_order(*, status: OrderStatus = OrderStatus.PENDING) -> Order:
    return Order(
        id=uuid4(),
        user_id=uuid4(),
        pickup_lat=_RIYADH["lat"],
        pickup_lng=_RIYADH["lng"],
        dropoff_lat=_JEDDAH["lat"],
        dropoff_lng=_JEDDAH["lng"],
        status=status,
        created_at=datetime.now(UTC),
    )


def _make_job(order_id: UUID, *, status: JobStatus = JobStatus.ASSIGNED) -> Job:
    return Job(
        id=uuid4(),
        order_id=order_id,
        drone_id=uuid4(),
        status=status,
        pickup_lat=_RIYADH["lat"],
        pickup_lng=_RIYADH["lng"],
        dropoff_lat=_JEDDAH["lat"],
        dropoff_lng=_JEDDAH["lng"],
    )


class _FakeDroneService:
    """Stand-in for DroneService that returns canned rows instead of hitting a DB."""

    def __init__(
        self,
        *,
        drone: Drone | None = None,
        drones: list[Drone] | None = None,
        job: Job | None = None,
        order: Order | None = None,
        error: Exception | None = None,
    ) -> None:
        self.drone = drone
        self.drones = drones or []
        self.job = job
        self.order = order
        self.error = error
        self.calls: list[tuple] = []

    def _result(self) -> tuple[Job, Order]:
        if self.error is not None:
            raise self.error
        assert self.job is not None and self.order is not None
        return self.job, self.order

    async def get_assigned_order(self, user_id: UUID) -> tuple[Job, Order]:
        self.calls.append(("get_assigned_order", user_id))
        return self._result()

    async def grab_order(self, user_id: UUID) -> tuple[Job, Order]:
        self.calls.append(("grab_order", user_id))
        return self._result()

    async def complete_order(self, user_id: UUID, *, delivered: bool) -> tuple[Job, Order]:
        self.calls.append(("complete_order", user_id, delivered))
        return self._result()

    async def mark_broken(self, user_id: UUID, background_tasks: BackgroundTasks) -> Drone:
        self.calls.append(("mark_broken", user_id))
        if self.error is not None:
            raise self.error
        assert self.drone is not None
        return self.drone

    async def update_location(self, user_id: UUID, *, lat: float, lng: float) -> tuple[Drone, Job | None, Order | None]:
        self.calls.append(("update_location", user_id, lat, lng))
        if self.error is not None:
            raise self.error
        assert self.drone is not None
        self.drone.lat = lat
        self.drone.lng = lng
        return self.drone, self.job, self.order

    async def list_drones(
        self,
        *,
        status: DroneStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Drone]:
        self.calls.append(("list_drones", status, limit, offset))
        return self.drones

    async def admin_update_drone(
        self,
        drone_id: UUID,
        background_tasks: BackgroundTasks,
        *,
        serial_number: str | None = None,
        mark_broken: bool = False,
        mark_fixed: bool = False,
    ) -> Drone:
        self.calls.append(("admin_update_drone", drone_id, serial_number, mark_broken, mark_fixed))
        if self.error is not None:
            raise self.error
        assert self.drone is not None
        if serial_number is not None:
            self.drone.serial_number = serial_number
        return self.drone


def _use_service(service: object) -> None:
    app.dependency_overrides[get_drone_service] = lambda: service


def _headers(*, user_type: str = "DRONE", user_id: UUID | None = None) -> dict[str, str]:
    token = create_access_token(
        str(user_id or uuid4()),
        claims={"name": "drone-1", "type": user_type},
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _clear_overrides() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()


async def test_get_assigned_order_rejects_anonymous_callers(client: AsyncClient) -> None:
    _use_service(_FakeDroneService())

    response = await client.get("/api/v1/drones/me/assigned-order")

    assert response.status_code == 401


@pytest.mark.parametrize("user_type", ["ADMIN", "END_USER"])
async def test_drone_endpoints_forbid_non_drones(client: AsyncClient, user_type: str) -> None:
    _use_service(_FakeDroneService())

    response = await client.get("/api/v1/drones/me/assigned-order", headers=_headers(user_type=user_type))

    assert response.status_code == 403


async def test_get_assigned_order_returns_current_work(client: AsyncClient) -> None:
    # A freshly-assigned job: the order stays PENDING (assignment lives on the job).
    order = _make_order(status=OrderStatus.PENDING)
    job = _make_job(order.id, status=JobStatus.ASSIGNED)
    _use_service(_FakeDroneService(drone=_make_drone(), job=job, order=order))

    response = await client.get("/api/v1/drones/me/assigned-order", headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert body["order_id"] == str(order.id)
    assert body["job_id"] == str(job.id)
    assert body["order_status"] == "PENDING"
    assert body["job_status"] == "ASSIGNED"
    assert body["origin"] == _RIYADH
    assert body["destination"] == _JEDDAH


async def test_get_assigned_order_404_when_none(client: AsyncClient) -> None:
    _use_service(_FakeDroneService(error=NoAssignedOrderError("none")))

    response = await client.get("/api/v1/drones/me/assigned-order", headers=_headers())

    assert response.status_code == 404


async def test_get_assigned_order_404_when_no_drone_row(client: AsyncClient) -> None:
    _use_service(_FakeDroneService(error=DroneNotFoundError("missing")))

    response = await client.get("/api/v1/drones/me/assigned-order", headers=_headers())

    assert response.status_code == 404


async def test_update_assigned_order_grabs_on_picked_up(client: AsyncClient) -> None:
    order = _make_order(status=OrderStatus.PICKED_UP)
    job = _make_job(order.id, status=JobStatus.PICKED_UP)
    drone = _make_drone(status=DroneStatus.DELIVERING)
    service = _FakeDroneService(drone=drone, job=job, order=order)
    _use_service(service)

    response = await client.patch("/api/v1/drones/me/assigned-order", json={"status": "PICKED_UP"}, headers=_headers())

    assert response.status_code == 200
    assert response.json()["order_status"] == "PICKED_UP"
    assert service.calls[0][0] == "grab_order"


@pytest.mark.parametrize(
    "status,delivered",
    [("DELIVERED", True), ("FAILED", False)],
)
async def test_update_assigned_order_completes_on_terminal_status(client: AsyncClient, status: str, delivered: bool) -> None:
    order = _make_order(status=OrderStatus(status))
    job = _make_job(order.id, status=JobStatus(status))
    service = _FakeDroneService(drone=_make_drone(), job=job, order=order)
    _use_service(service)

    response = await client.patch("/api/v1/drones/me/assigned-order", json={"status": status}, headers=_headers())

    assert response.status_code == 200
    assert response.json()["order_status"] == status
    assert service.calls[0][0] == "complete_order"
    assert service.calls[0][2] is delivered


async def test_update_assigned_order_rejects_unknown_status(client: AsyncClient) -> None:
    _use_service(_FakeDroneService())

    response = await client.patch(
        "/api/v1/drones/me/assigned-order",
        json={"status": "LOST_IN_TRANSIT"},
        headers=_headers(),
    )

    assert response.status_code == 422


async def test_mark_broken_returns_maintenance_snapshot(client: AsyncClient) -> None:
    service = _FakeDroneService(drone=_make_drone(status=DroneStatus.MAINTENANCE))
    _use_service(service)

    response = await client.post("/api/v1/drones/me/break", headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "MAINTENANCE"
    assert body["assigned_order"] is None
    assert service.calls == [("mark_broken", service.calls[0][1])]


async def test_heartbeat_records_location_and_returns_snapshot(client: AsyncClient) -> None:
    service = _FakeDroneService(drone=_make_drone(status=DroneStatus.AVAILABLE))
    _use_service(service)

    response = await client.post("/api/v1/drones/me/heartbeat", json={"lat": 1.5, "lng": 2.5}, headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert body["location"] == {"lat": 1.5, "lng": 2.5}
    assert body["status"] == "AVAILABLE"
    assert body["assigned_order"] is None


async def test_heartbeat_rejects_out_of_range_coordinates(client: AsyncClient) -> None:
    _use_service(_FakeDroneService(drone=_make_drone()))

    response = await client.post("/api/v1/drones/me/heartbeat", json={"lat": 999, "lng": 0}, headers=_headers())

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Admin fleet management: list drones, mark broken / fixed. Admin-only.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("user_type", ["DRONE", "END_USER"])
async def test_list_drones_forbids_non_admins(client: AsyncClient, user_type: str) -> None:
    _use_service(_FakeDroneService())

    response = await client.get("/api/v1/drones", headers=_headers(user_type=user_type))

    assert response.status_code == 403


async def test_list_drones_returns_fleet(client: AsyncClient) -> None:
    fleet = [_make_drone(), _make_drone(status=DroneStatus.MAINTENANCE, lat=None)]
    for drone in fleet:
        drone.created_at = datetime.now(UTC)
    service = _FakeDroneService(drones=fleet)
    _use_service(service)

    response = await client.get("/api/v1/drones", headers=_headers(user_type="ADMIN"))

    assert response.status_code == 200
    assert {d["id"] for d in response.json()} == {str(d.id) for d in fleet}


async def test_list_drones_forwards_status_and_pagination(client: AsyncClient) -> None:
    service = _FakeDroneService(drones=[])
    _use_service(service)

    response = await client.get(
        "/api/v1/drones?status=MAINTENANCE&limit=10&offset=5",
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 200
    _, drone_status, limit, offset = service.calls[0]
    assert drone_status == DroneStatus.MAINTENANCE
    assert (limit, offset) == (10, 5)


@pytest.mark.parametrize("user_type", ["DRONE", "END_USER"])
async def test_update_drone_status_forbids_non_admins(client: AsyncClient, user_type: str) -> None:
    service = _FakeDroneService(drone=_make_drone())
    _use_service(service)

    response = await client.patch(
        f"/api/v1/drones/{uuid4()}",
        json={"status": "MAINTENANCE"},
        headers=_headers(user_type=user_type),
    )

    assert response.status_code == 403
    assert service.calls == []


async def test_update_drone_status_marks_broken(client: AsyncClient) -> None:
    drone_id = uuid4()
    service = _FakeDroneService(drone=_make_drone(status=DroneStatus.MAINTENANCE))
    _use_service(service)

    response = await client.patch(
        f"/api/v1/drones/{drone_id}",
        json={"status": "MAINTENANCE"},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "MAINTENANCE"
    assert service.calls == [("admin_update_drone", drone_id, None, True, False)]


async def test_update_drone_status_marks_fixed(client: AsyncClient) -> None:
    drone_id = uuid4()
    service = _FakeDroneService(drone=_make_drone(status=DroneStatus.AVAILABLE))
    _use_service(service)

    response = await client.patch(
        f"/api/v1/drones/{drone_id}",
        json={"status": "AVAILABLE"},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "AVAILABLE"
    assert service.calls == [("admin_update_drone", drone_id, None, False, True)]


async def test_update_drone_status_404_when_missing(client: AsyncClient) -> None:
    _use_service(_FakeDroneService(error=DroneNotFoundError("missing")))

    response = await client.patch(
        f"/api/v1/drones/{uuid4()}",
        json={"status": "AVAILABLE"},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 404


async def test_update_drone_status_rejects_unknown_status(client: AsyncClient) -> None:
    _use_service(_FakeDroneService(drone=_make_drone()))

    response = await client.patch(
        f"/api/v1/drones/{uuid4()}",
        json={"status": "DELIVERING"},  # not an admin-settable status
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 422


async def test_update_drone_renames_serial_number(client: AsyncClient) -> None:
    drone_id = uuid4()
    service = _FakeDroneService(drone=_make_drone(serial_number="OLD-1"))
    _use_service(service)

    response = await client.patch(
        f"/api/v1/drones/{drone_id}",
        json={"serial_number": "NEW-1"},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 200
    assert response.json()["serial_number"] == "NEW-1"
    assert service.calls == [("admin_update_drone", drone_id, "NEW-1", False, False)]


async def test_update_drone_renames_and_marks_broken(client: AsyncClient) -> None:
    drone_id = uuid4()
    service = _FakeDroneService(drone=_make_drone(status=DroneStatus.MAINTENANCE, serial_number="OLD-1"))
    _use_service(service)

    response = await client.patch(
        f"/api/v1/drones/{drone_id}",
        json={"serial_number": "NEW-1", "status": "MAINTENANCE"},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 200
    # The rename and the status change are applied in a single atomic call.
    assert service.calls == [("admin_update_drone", drone_id, "NEW-1", True, False)]


async def test_update_drone_rejects_empty_body(client: AsyncClient) -> None:
    service = _FakeDroneService(drone=_make_drone())
    _use_service(service)

    response = await client.patch(
        f"/api/v1/drones/{uuid4()}",
        json={},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 422
    assert service.calls == []


async def test_update_drone_409_on_duplicate_serial(client: AsyncClient) -> None:
    _use_service(_FakeDroneService(error=DroneAlreadyExistsError("taken")))

    response = await client.patch(
        f"/api/v1/drones/{uuid4()}",
        json={"serial_number": "DUPE"},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Service-level tests: drive the lifecycle logic with mocked persistence
# helpers, in the style of tests/test_drone_assignment.py.
# ---------------------------------------------------------------------------


def _svc() -> tuple[DroneService, AsyncMock]:
    db = AsyncMock()
    return DroneService(db), db


def _drone(status: DroneStatus = DroneStatus.AVAILABLE, lat: float | None = 24.7, lng: float | None = 46.6) -> MagicMock:
    drone = MagicMock()
    drone.id = uuid4()
    drone.status = status
    drone.lat = lat
    drone.lng = lng
    return drone


def _job(status: JobStatus = JobStatus.PENDING) -> MagicMock:
    job = MagicMock()
    job.id = uuid4()
    job.order_id = uuid4()
    job.status = status
    job.status_logs = []
    job.pickup_lat = 24.7
    job.pickup_lng = 46.6
    job.dropoff_lat = 21.4
    job.dropoff_lng = 39.1
    return job


def _order(status: OrderStatus = OrderStatus.PENDING) -> MagicMock:
    order = MagicMock()
    order.id = uuid4()
    order.status = status
    order.status_logs = []
    return order


async def test_grab_order_picks_up_goods() -> None:
    service, db = _svc()
    drone, job, order = _drone(DroneStatus.EN_ROUTE_TO_PICKUP), _job(JobStatus.ASSIGNED), _order()
    service._get_drone_for_user = AsyncMock(return_value=drone)
    service._get_active_job = AsyncMock(return_value=job)
    service._lock_order = AsyncMock(return_value=order)

    await service.grab_order(uuid4())

    assert job.status == JobStatus.PICKED_UP
    assert order.status == OrderStatus.PICKED_UP
    assert drone.status == DroneStatus.DELIVERING
    db.commit.assert_awaited_once()


async def test_grab_order_raises_without_assigned_job() -> None:
    service, db = _svc()
    service._get_drone_for_user = AsyncMock(return_value=_drone())
    service._get_active_job = AsyncMock(return_value=None)

    with pytest.raises(NoAssignedOrderError):
        await service.grab_order(uuid4())

    db.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "delivered,job_status,order_status",
    [
        (True, JobStatus.DELIVERED, OrderStatus.DELIVERED),
        (False, JobStatus.FAILED, OrderStatus.FAILED),
    ],
)
async def test_complete_order_sets_outcome_and_frees_drone(
    delivered: bool, job_status: JobStatus, order_status: OrderStatus
) -> None:
    service, db = _svc()
    drone = _drone(DroneStatus.DELIVERING)
    job, order = _job(JobStatus.PICKED_UP), _order(OrderStatus.PICKED_UP)
    service._get_drone_for_user = AsyncMock(return_value=drone)
    service._get_active_job = AsyncMock(return_value=job)
    service._lock_order = AsyncMock(return_value=order)

    await service.complete_order(uuid4(), delivered=delivered)

    assert job.status == job_status
    assert order.status == order_status
    assert drone.status == DroneStatus.AVAILABLE
    db.commit.assert_awaited_once()


async def test_mark_broken_fails_delivery_and_posts_fresh_handoff_job() -> None:
    service, db = _svc()
    drone = _drone(DroneStatus.DELIVERING, lat=25.0, lng=47.0)
    job, order = _job(JobStatus.PICKED_UP), _order(OrderStatus.PICKED_UP)
    service._get_drone_for_user = AsyncMock(return_value=drone)
    service._get_active_job = AsyncMock(return_value=job)
    service._lock_order = AsyncMock(return_value=order)
    service._reassign_job = AsyncMock()

    # Capture rows added to the session and emulate the DB assigning a PK on flush.
    added: list = []
    db.add = MagicMock(side_effect=added.append)

    async def _flush() -> None:
        for obj in added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()

    db.flush = AsyncMock(side_effect=_flush)
    background_tasks = BackgroundTasks()

    result = await service.mark_broken(uuid4(), background_tasks)

    assert result.status == DroneStatus.MAINTENANCE
    # The aborted delivery is failed and its order paused, awaiting handoff.
    assert job.status == JobStatus.FAILED
    assert order.status == OrderStatus.PAUSED
    # A brand-new handoff job is posted at the broken drone's location, keeping the
    # original destination, and queued for reassignment to a different drone.
    assert len(added) == 1
    handoff = added[0]
    assert (handoff.pickup_lat, handoff.pickup_lng) == (25.0, 47.0)
    assert (handoff.dropoff_lat, handoff.dropoff_lng) == (job.dropoff_lat, job.dropoff_lng)
    assert handoff.order_id == order.id
    assert len(background_tasks.tasks) == 1
    db.commit.assert_awaited_once()


async def test_mark_broken_releases_job_not_yet_picked_up() -> None:
    service, _db = _svc()
    drone = _drone(DroneStatus.EN_ROUTE_TO_PICKUP, lat=25.0, lng=47.0)
    job = _job(JobStatus.ASSIGNED)
    original_pickup = (job.pickup_lat, job.pickup_lng)
    service._get_drone_for_user = AsyncMock(return_value=drone)
    service._get_active_job = AsyncMock(return_value=job)
    service._lock_order = AsyncMock()
    service._reassign_job = AsyncMock()
    background_tasks = BackgroundTasks()

    await service.mark_broken(uuid4(), background_tasks)

    assert job.status == JobStatus.PENDING
    assert job.drone_id is None
    # Goods were never collected, so the pickup stays at the origin.
    assert (job.pickup_lat, job.pickup_lng) == original_pickup
    service._lock_order.assert_not_awaited()
    assert len(background_tasks.tasks) == 1


async def test_mark_broken_carrying_without_location_fails_order() -> None:
    service, db = _svc()
    # Carrying goods (PICKED_UP) but the drone never reported a position.
    drone = _drone(DroneStatus.DELIVERING, lat=None, lng=None)
    job, order = _job(JobStatus.PICKED_UP), _order(OrderStatus.PICKED_UP)
    service._get_drone_for_user = AsyncMock(return_value=drone)
    service._get_active_job = AsyncMock(return_value=job)
    service._lock_order = AsyncMock(return_value=order)
    service._reassign_job = AsyncMock()
    db.add = MagicMock()
    background_tasks = BackgroundTasks()

    result = await service.mark_broken(uuid4(), background_tasks)

    assert result.status == DroneStatus.MAINTENANCE
    # The goods can't be located for a handoff, so the delivery fails outright and
    # nothing is re-dispatched to the (now-wrong) origin.
    assert job.status == JobStatus.FAILED
    assert order.status == OrderStatus.FAILED
    db.add.assert_not_called()
    assert len(background_tasks.tasks) == 0
    db.commit.assert_awaited_once()


async def test_mark_broken_idle_drone_has_no_handoff() -> None:
    service, db = _svc()
    drone = _drone(DroneStatus.AVAILABLE)
    service._get_drone_for_user = AsyncMock(return_value=drone)
    service._get_active_job = AsyncMock(return_value=None)
    background_tasks = BackgroundTasks()

    result = await service.mark_broken(uuid4(), background_tasks)

    assert result.status == DroneStatus.MAINTENANCE
    assert len(background_tasks.tasks) == 0
    db.commit.assert_awaited_once()


async def test_get_assigned_order_raises_when_none() -> None:
    service, _db = _svc()
    service._get_drone_for_user = AsyncMock(return_value=_drone())
    service._get_active_job = AsyncMock(return_value=None)

    with pytest.raises(NoAssignedOrderError):
        await service.get_assigned_order(uuid4())


async def test_update_location_caches_position_without_db_write() -> None:
    service, db = _svc()
    drone = _drone(lat=None, lng=None)
    service._get_drone_for_user = AsyncMock(return_value=drone)
    service._get_active_job = AsyncMock(return_value=None)
    cache = AsyncMock()
    service._location_cache = cache

    returned, job, order = await service.update_location(uuid4(), lat=10.0, lng=20.0)

    # The position goes to the Redis cache, not the database — no row UPDATE/commit.
    cache.record.assert_awaited_once_with(drone.id, lat=10.0, lng=20.0)
    db.commit.assert_not_called()
    # The cached position is overlaid on the returned snapshot for the response.
    assert returned.lat == 10.0 and returned.lng == 20.0
    assert job is None and order is None


# ---------------------------------------------------------------------------
# Admin fleet management service logic.
# ---------------------------------------------------------------------------


async def test_admin_update_drone_marks_broken_via_apply_break() -> None:
    service, db = _svc()
    drone = _drone(DroneStatus.DELIVERING)
    service._get_drone_by_id = AsyncMock(return_value=drone)
    service._apply_break = AsyncMock(return_value=None)
    background_tasks = BackgroundTasks()

    result = await service.admin_update_drone(drone.id, background_tasks, mark_broken=True)

    assert result is drone
    service._get_drone_by_id.assert_awaited_once()
    service._apply_break.assert_awaited_once_with(drone)
    db.commit.assert_awaited_once()


async def test_admin_update_drone_marks_fixed_returns_to_service() -> None:
    service, db = _svc()
    drone = _drone(DroneStatus.MAINTENANCE)
    service._get_drone_by_id = AsyncMock(return_value=drone)

    result = await service.admin_update_drone(drone.id, BackgroundTasks(), mark_fixed=True)

    assert result is drone
    assert drone.status == DroneStatus.AVAILABLE
    # available_at is bumped so the freed drone sorts fairly against other idle drones.
    assert isinstance(drone.available_at, datetime)
    db.commit.assert_awaited_once()


@pytest.mark.parametrize(
    "status",
    [DroneStatus.AVAILABLE, DroneStatus.DELIVERING, DroneStatus.EN_ROUTE_TO_PICKUP],
)
async def test_admin_update_drone_refuses_to_fix_a_drone_not_in_maintenance(
    status: DroneStatus,
) -> None:
    service, db = _svc()
    drone = _drone(status)
    service._get_drone_by_id = AsyncMock(return_value=drone)

    with pytest.raises(DroneNotFixableError):
        await service.admin_update_drone(drone.id, BackgroundTasks(), mark_fixed=True)

    # A busy drone is never silently freed mid-flight, and nothing is committed.
    assert drone.status == status
    db.commit.assert_not_awaited()


async def test_admin_update_drone_renames_serial_number() -> None:
    service, db = _svc()
    drone = _drone()
    drone.serial_number = "OLD-1"
    service._get_drone_by_id = AsyncMock(return_value=drone)

    result = await service.admin_update_drone(drone.id, BackgroundTasks(), serial_number="NEW-1")

    assert result is drone
    assert drone.serial_number == "NEW-1"
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(drone)


async def test_admin_update_drone_renames_and_fixes_atomically() -> None:
    service, db = _svc()
    drone = _drone(DroneStatus.MAINTENANCE)
    drone.serial_number = "OLD-1"
    service._get_drone_by_id = AsyncMock(return_value=drone)

    await service.admin_update_drone(drone.id, BackgroundTasks(), serial_number="NEW-1", mark_fixed=True)

    # Both changes land in a single transaction.
    assert drone.serial_number == "NEW-1"
    assert drone.status == DroneStatus.AVAILABLE
    db.commit.assert_awaited_once()


async def test_admin_update_drone_raises_on_duplicate_serial() -> None:
    service, db = _svc()
    drone = _drone()
    drone.serial_number = "OLD-1"
    service._get_drone_by_id = AsyncMock(return_value=drone)
    db.commit = AsyncMock(side_effect=IntegrityError("dupe", {}, Exception()))

    with pytest.raises(DroneAlreadyExistsError):
        await service.admin_update_drone(drone.id, BackgroundTasks(), serial_number="TAKEN")

    db.rollback.assert_awaited_once()


async def test_list_drones_applies_status_filter() -> None:
    service, db = _svc()
    fleet = [_drone(), _drone()]
    result = MagicMock()
    result.scalars.return_value.all.return_value = fleet
    db.execute = AsyncMock(return_value=result)

    drones = await service.list_drones(status=DroneStatus.AVAILABLE, limit=10, offset=5)

    assert list(drones) == fleet
    db.execute.assert_awaited_once()
