from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks
from httpx import AsyncClient

from app.core.security import create_access_token
from app.main import app
from app.modules.orders.models import Order, OrderStatus
from app.modules.orders.service import get_order_service

_RIYADH = {"lat": 24.7136, "lng": 46.6753}
_JEDDAH = {"lat": 21.4858, "lng": 39.1925}


class _FakeOrderService:
    """Stand-in for OrderService that records orders instead of hitting a DB."""

    def __init__(self) -> None:
        self.created: list[Order] = []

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


@pytest.mark.parametrize("user_type", ["ADMIN", "DRONE"])
async def test_create_order_forbids_non_end_users(client: AsyncClient, user_type: str) -> None:
    service = _FakeOrderService()
    _use_service(service)

    response = await client.post(
        "/api/v1/orders",
        json=_payload(),
        headers=_headers(user_type=user_type),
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
