import json
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks
from httpx import AsyncClient

from app.core.config import get_settings
from app.core.geo import haversine_km
from app.core.security import create_access_token
from app.main import app
from app.modules.drones.models import Drone, DroneStatus
from app.modules.jobs.models import JobStatus
from app.modules.orders.models import Order, OrderStatus
from app.modules.orders.service import (
    OrderNotCancellableError,
    OrderNotEditableError,
    OrderNotFoundError,
    OrderService,
    get_order_service,
)

_RIYADH = {"lat": 24.7136, "lng": 46.6753}
_JEDDAH = {"lat": 21.4858, "lng": 39.1925}


def _make_order(
    *,
    status: OrderStatus = OrderStatus.PENDING,
    user_id: UUID | None = None,
) -> Order:
    return Order(
        id=uuid4(),
        user_id=user_id or uuid4(),
        pickup_lat=_RIYADH["lat"],
        pickup_lng=_RIYADH["lng"],
        dropoff_lat=_JEDDAH["lat"],
        dropoff_lng=_JEDDAH["lng"],
        status=status,
        status_logs=[{"status": status.value, "timestamp": datetime.now(UTC).isoformat()}],
        created_at=datetime.now(UTC),
    )


def _make_drone(*, lat: float | None = 24.7, lng: float | None = 46.6) -> Drone:
    return Drone(
        id=uuid4(),
        serial_number="DRN-0001",
        user_id=uuid4(),
        status=DroneStatus.EN_ROUTE_TO_PICKUP,
        lat=lat,
        lng=lng,
        available_at=datetime.now(UTC),
    )


class _FakeOrderService:
    """Stand-in for OrderService that records calls instead of hitting a DB."""

    def __init__(
        self,
        *,
        orders: list[Order] | None = None,
        drone: Drone | None = None,
        eta_seconds: float | None = None,
        error: Exception | None = None,
    ) -> None:
        self.created: list[Order] = []
        self.orders = orders or []
        self.drone = drone
        self.eta_seconds = eta_seconds
        self.error = error
        self.calls: list[tuple] = []
        # Records the is_admin flag the router forwarded on the last read/edit call.
        self.is_admin_seen: bool | None = None

    async def create_order(
        self,
        *,
        user_id: UUID,
        pickup_lat: float,
        pickup_lng: float,
        dropoff_lat: float,
        dropoff_lng: float,
        background_tasks: BackgroundTasks,
    ) -> Order:
        order = Order(
            id=uuid4(),
            user_id=user_id,
            pickup_lat=pickup_lat,
            pickup_lng=pickup_lng,
            dropoff_lat=dropoff_lat,
            dropoff_lng=dropoff_lng,
            status=OrderStatus.PENDING,
            created_at=datetime.now(UTC),
        )
        self.created.append(order)
        return order

    async def list_orders(
        self,
        *,
        requester_id: UUID,
        is_admin: bool = False,
        status: OrderStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Order]:
        self.calls.append(("list_orders", requester_id, status, limit, offset))
        self.is_admin_seen = is_admin
        return self.orders

    async def get_order(
        self, order_id: UUID, *, requester_id: UUID, is_admin: bool = False
    ) -> tuple[Order, Drone | None, float | None]:
        self.calls.append(("get_order", order_id, requester_id))
        self.is_admin_seen = is_admin
        if self.error is not None:
            raise self.error
        return self.orders[0], self.drone, self.eta_seconds

    async def iter_order_tracking(
        self, order_id: UUID, *, requester_id: UUID, is_admin: bool = False
    ) -> AsyncIterator[tuple[Order, Drone | None, float | None]]:
        self.calls.append(("iter_order_tracking", order_id, requester_id))
        self.is_admin_seen = is_admin
        # Emit a single snapshot then stop, so the stream is finite under test.
        yield self.orders[0], self.drone, self.eta_seconds

    async def withdraw_order(self, order_id: UUID, *, requester_id: UUID, is_admin: bool = False) -> Order:
        self.calls.append(("withdraw_order", order_id, requester_id))
        if self.error is not None:
            raise self.error
        return self.orders[0]

    async def update_order(
        self,
        order_id: UUID,
        *,
        requester_id: UUID,
        is_admin: bool = True,
        pickup_lat: float | None = None,
        pickup_lng: float | None = None,
        dropoff_lat: float | None = None,
        dropoff_lng: float | None = None,
    ) -> Order:
        self.calls.append(("update_order", order_id, pickup_lat, pickup_lng, dropoff_lat, dropoff_lng))
        self.is_admin_seen = is_admin
        if self.error is not None:
            raise self.error
        return self.orders[0]


def _use_service(service: object) -> None:
    app.dependency_overrides[get_order_service] = lambda: service


def _headers(*, user_type: str = "END_USER", user_id: UUID | None = None) -> dict[str, str]:
    token = create_access_token(
        str(user_id or uuid4()),
        claims={"name": "alice", "type": user_type},
    )
    return {"Authorization": f"Bearer {token}"}


def _payload(origin: dict | None = None, destination: dict | None = None) -> dict:
    return {"origin": origin or _RIYADH, "destination": destination or _JEDDAH}


@pytest.fixture(autouse=True)
def _clear_overrides() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()


async def test_create_order_submits_and_returns_the_record(client: AsyncClient) -> None:
    service = _FakeOrderService()
    _use_service(service)
    user_id = uuid4()

    response = await client.post(
        "/api/v1/orders",
        json=_payload(),
        headers=_headers(user_id=user_id),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["origin"] == _RIYADH
    assert body["destination"] == _JEDDAH
    assert body["status"] == "PENDING"
    assert "id" in body and "created_at" in body
    # The owner is taken from the token, never the request body.
    assert [o.user_id for o in service.created] == [user_id]


async def test_create_order_rejects_anonymous_callers(client: AsyncClient) -> None:
    service = _FakeOrderService()
    _use_service(service)

    response = await client.post("/api/v1/orders", json=_payload())

    assert response.status_code == 401
    assert service.created == []


async def test_create_order_allows_admins(client: AsyncClient) -> None:
    service = _FakeOrderService()
    _use_service(service)
    admin_id = uuid4()

    response = await client.post(
        "/api/v1/orders",
        json=_payload(),
        headers=_headers(user_type="ADMIN", user_id=admin_id),
    )

    assert response.status_code == 201
    # The owner is taken from the token, so the admin owns the order they submit.
    assert [o.user_id for o in service.created] == [admin_id]


async def test_create_order_forbids_drones(client: AsyncClient) -> None:
    service = _FakeOrderService()
    _use_service(service)

    response = await client.post(
        "/api/v1/orders",
        json=_payload(),
        headers=_headers(user_type="DRONE"),
    )

    assert response.status_code == 403
    assert service.created == []


async def test_create_order_rejects_missing_destination(client: AsyncClient) -> None:
    service = _FakeOrderService()
    _use_service(service)

    response = await client.post(
        "/api/v1/orders",
        json={"origin": _RIYADH},
        headers=_headers(),
    )

    assert response.status_code == 422
    assert service.created == []


@pytest.mark.parametrize(
    "bad_point",
    [
        {"lat": 91, "lng": 0},  # latitude out of range
        {"lat": 0, "lng": 181},  # longitude out of range
        {"lat": "north", "lng": 0},  # non-numeric
    ],
)
async def test_create_order_rejects_bad_coordinates(client: AsyncClient, bad_point: dict) -> None:
    service = _FakeOrderService()
    _use_service(service)

    response = await client.post(
        "/api/v1/orders",
        json=_payload(origin=bad_point),
        headers=_headers(),
    )

    assert response.status_code == 422
    assert service.created == []


# ---------------------------------------------------------------------------
# List / get / withdraw endpoints (auth, routing, response shaping, errors)
# against a fake service, in the style of the create tests above.
# ---------------------------------------------------------------------------


# The GET (read) endpoints are open to both end users and admins; only drones are
# forbidden. The DELETE (withdraw) endpoint stays end-user only.
@pytest.mark.parametrize(
    "method,path,user_type",
    [
        ("GET", "", "DRONE"),
        ("GET", "/{id}", "DRONE"),
        ("DELETE", "/{id}", "DRONE"),
        ("DELETE", "/{id}", "ADMIN"),
    ],
)
async def test_order_endpoints_forbid_disallowed_roles(client: AsyncClient, method: str, path: str, user_type: str) -> None:
    _use_service(_FakeOrderService(orders=[_make_order()]))
    url = "/api/v1/orders" + path.replace("{id}", str(uuid4()))

    response = await client.request(method, url, headers=_headers(user_type=user_type))

    assert response.status_code == 403


async def test_get_order_rejects_anonymous_callers(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(orders=[_make_order()]))

    response = await client.get(f"/api/v1/orders/{uuid4()}")

    assert response.status_code == 401


async def test_list_orders_returns_callers_orders(client: AsyncClient) -> None:
    user_id = uuid4()
    orders = [_make_order(user_id=user_id), _make_order(user_id=user_id)]
    service = _FakeOrderService(orders=orders)
    _use_service(service)

    response = await client.get("/api/v1/orders", headers=_headers(user_id=user_id))

    assert response.status_code == 200
    body = response.json()
    assert {o["id"] for o in body} == {str(o.id) for o in orders}
    # The caller is taken from the token and scoped to their own orders.
    assert service.calls[0][:2] == ("list_orders", user_id)


async def test_list_orders_forwards_status_and_pagination(client: AsyncClient) -> None:
    service = _FakeOrderService(orders=[])
    _use_service(service)

    response = await client.get("/api/v1/orders?status=PENDING&limit=10&offset=5", headers=_headers())

    assert response.status_code == 200
    _, _requester, order_status, limit, offset = service.calls[0]
    assert order_status == OrderStatus.PENDING
    assert (limit, offset) == (10, 5)


async def test_get_order_returns_progress_location_and_eta(client: AsyncClient) -> None:
    order = _make_order(status=OrderStatus.PICKED_UP)
    drone = _make_drone(lat=23.0, lng=43.0)
    service = _FakeOrderService(orders=[order], drone=drone, eta_seconds=4200.0)
    _use_service(service)

    response = await client.get(f"/api/v1/orders/{order.id}", headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "PICKED_UP"
    assert body["status_logs"]  # progress trail surfaced
    assert body["current_location"] == {"lat": 23.0, "lng": 43.0}
    assert body["eta_seconds"] == 4200.0


async def test_get_order_without_drone_has_null_location_and_eta(client: AsyncClient) -> None:
    service = _FakeOrderService(orders=[_make_order()], drone=None, eta_seconds=None)
    _use_service(service)

    response = await client.get(f"/api/v1/orders/{uuid4()}", headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert body["current_location"] is None
    assert body["eta_seconds"] is None


async def test_get_order_404_when_not_visible(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(error=OrderNotFoundError("nope")))

    response = await client.get(f"/api/v1/orders/{uuid4()}", headers=_headers())

    assert response.status_code == 404


async def test_track_order_streams_location_as_sse(client: AsyncClient) -> None:
    order = _make_order(status=OrderStatus.PICKED_UP)
    drone = _make_drone(lat=23.0, lng=43.0)
    service = _FakeOrderService(orders=[order], drone=drone, eta_seconds=4200.0)
    _use_service(service)

    response = await client.get(f"/api/v1/orders/{order.id}/track", headers=_headers())

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    # The body is one or more SSE frames; each data line is an OrderTrackingEvent.
    frames = [line for line in response.text.splitlines() if line.startswith("data:")]
    assert frames, "expected at least one SSE data frame"
    payload = json.loads(frames[0].removeprefix("data:").strip())
    assert payload["order_id"] == str(order.id)
    assert payload["current_location"] == {"lat": 23.0, "lng": 43.0}
    assert payload["eta_seconds"] == 4200.0
    # Visibility is resolved up front (get_order) before the stream is opened.
    assert service.calls[0][0] == "get_order"
    assert ("iter_order_tracking", order.id, service.calls[1][2]) in service.calls


async def test_track_order_404_when_not_visible(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(error=OrderNotFoundError("nope")))

    response = await client.get(f"/api/v1/orders/{uuid4()}/track", headers=_headers())

    assert response.status_code == 404


async def test_track_order_rejects_anonymous_callers(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(orders=[_make_order()]))

    response = await client.get(f"/api/v1/orders/{uuid4()}/track")

    assert response.status_code == 401


async def test_withdraw_order_cancels_and_returns_record(client: AsyncClient) -> None:
    order = _make_order(status=OrderStatus.CANCELLED)
    service = _FakeOrderService(orders=[order])
    _use_service(service)

    response = await client.delete(f"/api/v1/orders/{order.id}", headers=_headers())

    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"
    assert service.calls[0][0] == "withdraw_order"


async def test_withdraw_order_404_when_not_visible(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(error=OrderNotFoundError("nope")))

    response = await client.delete(f"/api/v1/orders/{uuid4()}", headers=_headers())

    assert response.status_code == 404


async def test_withdraw_order_409_after_pickup(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(error=OrderNotCancellableError("already picked up")))

    response = await client.delete(f"/api/v1/orders/{uuid4()}", headers=_headers())

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Admin endpoints: bulk list (sees all), and PATCH to change origin/destination.
# ---------------------------------------------------------------------------


async def test_admin_list_orders_sees_all(client: AsyncClient) -> None:
    orders = [_make_order(user_id=uuid4()), _make_order(user_id=uuid4())]
    service = _FakeOrderService(orders=orders)
    _use_service(service)

    response = await client.get("/api/v1/orders", headers=_headers(user_type="ADMIN"))

    assert response.status_code == 200
    assert {o["id"] for o in response.json()} == {str(o.id) for o in orders}
    # The admin role is forwarded so the service drops the ownership filter.
    assert service.is_admin_seen is True


async def test_admin_get_order_forwards_admin_flag(client: AsyncClient) -> None:
    service = _FakeOrderService(orders=[_make_order(user_id=uuid4())])
    _use_service(service)

    response = await client.get(f"/api/v1/orders/{uuid4()}", headers=_headers(user_type="ADMIN"))

    assert response.status_code == 200
    assert service.is_admin_seen is True


@pytest.mark.parametrize("user_type", ["END_USER", "DRONE"])
async def test_update_order_forbids_non_admins(client: AsyncClient, user_type: str) -> None:
    service = _FakeOrderService(orders=[_make_order()])
    _use_service(service)

    response = await client.patch(
        f"/api/v1/orders/{uuid4()}",
        json={"destination": _JEDDAH},
        headers=_headers(user_type=user_type),
    )

    assert response.status_code == 403
    assert service.calls == []


async def test_update_order_changes_destination(client: AsyncClient) -> None:
    order = _make_order()
    service = _FakeOrderService(orders=[order])
    _use_service(service)
    new_dest = {"lat": 26.0, "lng": 50.0}

    response = await client.patch(
        f"/api/v1/orders/{order.id}",
        json={"destination": new_dest},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 200
    name, _oid, p_lat, p_lng, d_lat, d_lng = service.calls[0]
    assert name == "update_order"
    assert (p_lat, p_lng) == (None, None)  # origin omitted → not forwarded
    assert (d_lat, d_lng) == (new_dest["lat"], new_dest["lng"])


async def test_update_order_rejects_empty_body(client: AsyncClient) -> None:
    service = _FakeOrderService(orders=[_make_order()])
    _use_service(service)

    response = await client.patch(f"/api/v1/orders/{uuid4()}", json={}, headers=_headers(user_type="ADMIN"))

    assert response.status_code == 422
    assert service.calls == []


async def test_update_order_404_when_missing(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(error=OrderNotFoundError("nope")))

    response = await client.patch(
        f"/api/v1/orders/{uuid4()}",
        json={"destination": _JEDDAH},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 404


async def test_update_order_409_when_not_editable(client: AsyncClient) -> None:
    _use_service(_FakeOrderService(error=OrderNotEditableError("already picked up")))

    response = await client.patch(
        f"/api/v1/orders/{uuid4()}",
        json={"origin": _RIYADH},
        headers=_headers(user_type="ADMIN"),
    )

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Service-level tests: drive ownership, ETA and withdrawal logic with mocked
# persistence, in the style of tests/test_drones.py.
# ---------------------------------------------------------------------------


def _svc() -> tuple[OrderService, AsyncMock]:
    db = AsyncMock()
    return OrderService(db), db


def _order_mock(status: OrderStatus = OrderStatus.PENDING, user_id: UUID | None = None) -> MagicMock:
    order = MagicMock()
    order.id = uuid4()
    order.user_id = user_id or uuid4()
    order.status = status
    order.status_logs = []
    order.pickup_lat, order.pickup_lng = _RIYADH["lat"], _RIYADH["lng"]
    order.dropoff_lat, order.dropoff_lng = _JEDDAH["lat"], _JEDDAH["lng"]
    return order


def _drone_mock(lat: float | None = 24.7, lng: float | None = 46.6) -> MagicMock:
    drone = MagicMock()
    drone.id = uuid4()
    drone.lat = lat
    drone.lng = lng
    return drone


def _result_with_jobs(jobs: list) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = jobs
    return result


def _job_mock(*, drone_id: UUID | None) -> MagicMock:
    job = MagicMock()
    job.id = uuid4()
    job.drone_id = drone_id
    job.status = JobStatus.ASSIGNED if drone_id else JobStatus.PENDING
    job.status_logs = []
    return job


async def test_get_visible_order_rejects_another_users_order() -> None:
    service, db = _svc()
    other = _order_mock(user_id=uuid4())
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=other)))

    with pytest.raises(OrderNotFoundError):
        await service._get_visible_order(other.id, requester_id=uuid4(), is_admin=False)


async def test_get_visible_order_allows_admin_to_see_any_order() -> None:
    service, db = _svc()
    other = _order_mock(user_id=uuid4())
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=other)))

    result = await service._get_visible_order(other.id, requester_id=uuid4(), is_admin=True)

    assert result is other


async def test_get_visible_order_404_when_missing() -> None:
    service, db = _svc()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))

    with pytest.raises(OrderNotFoundError):
        await service._get_visible_order(uuid4(), requester_id=uuid4(), is_admin=False)


def test_estimate_eta_counts_only_dropoff_leg_once_picked_up() -> None:
    service, _db = _svc()
    order = _order_mock(OrderStatus.PICKED_UP)
    drone = _drone_mock(lat=23.0, lng=43.0)
    speed = get_settings().DRONE_SPEED_KMPH

    eta = service._estimate_eta_seconds(order, drone)

    expected_km = haversine_km(23.0, 43.0, order.dropoff_lat, order.dropoff_lng)
    assert eta == pytest.approx(expected_km / speed * 3600)


def test_estimate_eta_includes_pickup_leg_while_pending() -> None:
    service, _db = _svc()
    order = _order_mock(OrderStatus.PENDING)
    drone = _drone_mock(lat=25.0, lng=47.0)
    speed = get_settings().DRONE_SPEED_KMPH

    eta = service._estimate_eta_seconds(order, drone)

    expected_km = haversine_km(25.0, 47.0, order.pickup_lat, order.pickup_lng) + haversine_km(
        order.pickup_lat, order.pickup_lng, order.dropoff_lat, order.dropoff_lng
    )
    assert eta == pytest.approx(expected_km / speed * 3600)


@pytest.mark.parametrize(
    "order_status,drone",
    [
        (OrderStatus.PENDING, None),  # no drone assigned yet
        (OrderStatus.DELIVERED, _drone_mock()),  # terminal: nothing in flight
        (OrderStatus.PICKED_UP, _drone_mock(lat=None, lng=None)),  # drone has no position
    ],
)
def test_estimate_eta_is_none_when_not_in_flight(order_status: OrderStatus, drone: MagicMock | None) -> None:
    service, _db = _svc()
    assert service._estimate_eta_seconds(_order_mock(order_status), drone) is None


async def test_withdraw_order_cancels_job_and_frees_assigned_drone() -> None:
    service, db = _svc()
    order = _order_mock(OrderStatus.PENDING)
    job = _job_mock(drone_id=uuid4())
    service._get_visible_order = AsyncMock(return_value=order)
    db.execute = AsyncMock(return_value=_result_with_jobs([job]))

    result = await service.withdraw_order(order.id, requester_id=order.user_id)

    assert result is order
    assert order.status == OrderStatus.CANCELLED
    assert job.status == JobStatus.CANCELLED
    # One execute for the job lookup, one to recall the dispatched drone.
    assert db.execute.await_count == 2
    db.commit.assert_awaited_once()


async def test_withdraw_order_pending_without_drone_skips_drone_update() -> None:
    service, db = _svc()
    order = _order_mock(OrderStatus.PENDING)
    job = _job_mock(drone_id=None)
    service._get_visible_order = AsyncMock(return_value=order)
    db.execute = AsyncMock(return_value=_result_with_jobs([job]))

    await service.withdraw_order(order.id, requester_id=order.user_id)

    assert job.status == JobStatus.CANCELLED
    # Only the job lookup ran; no drone needed recalling.
    assert db.execute.await_count == 1
    db.commit.assert_awaited_once()


async def test_withdraw_order_rejected_after_pickup() -> None:
    service, db = _svc()
    order = _order_mock(OrderStatus.PICKED_UP)
    service._get_visible_order = AsyncMock(return_value=order)

    with pytest.raises(OrderNotCancellableError):
        await service.withdraw_order(order.id, requester_id=order.user_id)

    db.commit.assert_not_awaited()


def _job_with_coords(status: JobStatus = JobStatus.ASSIGNED) -> MagicMock:
    job = MagicMock()
    job.id = uuid4()
    job.status = status
    job.status_logs = []
    job.pickup_lat, job.pickup_lng = _RIYADH["lat"], _RIYADH["lng"]
    job.dropoff_lat, job.dropoff_lng = _JEDDAH["lat"], _JEDDAH["lng"]
    return job


async def test_update_order_changes_destination_and_syncs_jobs() -> None:
    service, db = _svc()
    order = _order_mock(OrderStatus.PICKED_UP)
    job = _job_with_coords(JobStatus.PICKED_UP)
    service._get_visible_order = AsyncMock(return_value=order)
    db.execute = AsyncMock(return_value=_result_with_jobs([job]))

    result = await service.update_order(order.id, requester_id=uuid4(), is_admin=True, dropoff_lat=1.0, dropoff_lng=2.0)

    assert result is order
    # Both the order and its live job pick up the new destination.
    assert (order.dropoff_lat, order.dropoff_lng) == (1.0, 2.0)
    assert (job.dropoff_lat, job.dropoff_lng) == (1.0, 2.0)
    # The origin is left untouched when only the destination changes.
    assert (order.pickup_lat, order.pickup_lng) == (_RIYADH["lat"], _RIYADH["lng"])
    db.commit.assert_awaited_once()


async def test_update_order_changes_origin_while_pending() -> None:
    service, db = _svc()
    order = _order_mock(OrderStatus.PENDING)
    job = _job_with_coords(JobStatus.ASSIGNED)
    service._get_visible_order = AsyncMock(return_value=order)
    db.execute = AsyncMock(return_value=_result_with_jobs([job]))

    await service.update_order(order.id, requester_id=uuid4(), pickup_lat=10.0, pickup_lng=20.0)

    assert (order.pickup_lat, order.pickup_lng) == (10.0, 20.0)
    assert (job.pickup_lat, job.pickup_lng) == (10.0, 20.0)
    db.commit.assert_awaited_once()


async def test_update_order_rejects_origin_change_after_pickup() -> None:
    service, db = _svc()
    order = _order_mock(OrderStatus.PICKED_UP)
    service._get_visible_order = AsyncMock(return_value=order)

    with pytest.raises(OrderNotEditableError):
        await service.update_order(order.id, requester_id=uuid4(), pickup_lat=10.0, pickup_lng=20.0)

    db.commit.assert_not_awaited()


@pytest.mark.parametrize("status", [OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.FAILED])
async def test_update_order_rejects_terminal_orders(status: OrderStatus) -> None:
    service, db = _svc()
    order = _order_mock(status)
    service._get_visible_order = AsyncMock(return_value=order)

    with pytest.raises(OrderNotEditableError):
        await service.update_order(order.id, requester_id=uuid4(), dropoff_lat=1.0, dropoff_lng=2.0)

    db.commit.assert_not_awaited()


@patch("app.modules.orders.service.DroneLocationCache")
@patch("app.modules.orders.service.redis.Redis")
@patch("app.modules.orders.service.SessionLocal")
async def test_iter_order_tracking_overlays_cache_then_stops_when_terminal(
    session_local: MagicMock, redis_cls: MagicMock, cache_cls: MagicMock
) -> None:
    # Each tick opens its own session; the generator never uses the request session.
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=AsyncMock())
    session_cm.__aexit__ = AsyncMock(return_value=False)
    session_local.return_value = session_cm
    # The generator owns its Redis client and the cache it reads positions through.
    fake_client = AsyncMock()
    redis_cls.return_value = fake_client
    cache_cls.return_value.get = AsyncMock(return_value=(11.0, 22.0))

    # A terminal order yields a single snapshot then ends the stream (no sleep).
    order = _order_mock(OrderStatus.DELIVERED)
    drone = _drone_mock(lat=1.0, lng=2.0)
    service, _db = _svc()

    snapshots = []
    with (
        patch.object(OrderService, "_get_visible_order", AsyncMock(return_value=order)),
        patch.object(OrderService, "_active_drone_for_order", AsyncMock(return_value=drone)),
    ):
        async for snapshot in service.iter_order_tracking(order.id, requester_id=order.user_id):
            snapshots.append(snapshot)

    assert len(snapshots) == 1
    snap_order, snap_drone, _eta = snapshots[0]
    assert snap_order is order
    # The live position from Redis is overlaid on the drone for the snapshot.
    assert (snap_drone.lat, snap_drone.lng) == (11.0, 22.0)
    # The Redis client the stream owns is closed when it ends.
    fake_client.aclose.assert_awaited_once()
