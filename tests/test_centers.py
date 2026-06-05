from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from app.core.geo import haversine_km
from app.core.security import create_access_token
from app.main import app
from app.modules.centers.models import Center
from app.modules.centers.service import (
    CenterAlreadyExistsError,
    CenterNotFoundError,
    get_center_service,
)

_RIYADH = {"lat": 24.7136, "lng": 46.6753}


def _make_center(**overrides: Any) -> Center:
    """Build a fully-populated Center without a DB (server defaults aren't applied in Python)."""
    now = datetime.now(UTC)
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "name": "Riyadh Hub",
        "lat": _RIYADH["lat"],
        "lng": _RIYADH["lng"],
        "is_active": True,
        "created_at": now,
        "updated_at": now,
    }
    defaults.update(overrides)
    return Center(**defaults)


class _FakeCenterService:
    """Stand-in for CenterService that keeps centers in memory instead of hitting a DB."""

    def __init__(
        self, centers: list[Center] | None = None, *, taken_names: set[str] | None = None
    ) -> None:
        self.centers: dict[UUID, Center] = {c.id: c for c in (centers or [])}
        self.taken_names = taken_names or set()

    async def create_center(
        self, *, name: str, lat: float, lng: float, is_active: bool = True
    ) -> Center:
        if name in self.taken_names:
            raise CenterAlreadyExistsError(f"A center named {name!r} already exists")
        center = _make_center(name=name, lat=lat, lng=lng, is_active=is_active)
        self.centers[center.id] = center
        return center

    async def list_centers(
        self, *, is_active: bool | None = None, limit: int = 50, offset: int = 0
    ) -> list[Center]:
        centers = [
            c for c in self.centers.values() if is_active is None or c.is_active == is_active
        ]
        centers.sort(key=lambda c: c.name)
        return centers[offset : offset + limit]

    async def get_center(self, center_id: UUID) -> Center:
        center = self.centers.get(center_id)
        if center is None:
            raise CenterNotFoundError(f"Center {center_id} not found")
        return center

    async def get_nearest_center(self, *, lat: float, lng: float) -> Center:
        active = [c for c in self.centers.values() if c.is_active]
        if not active:
            raise CenterNotFoundError("No active center is available")
        return min(active, key=lambda c: (haversine_km(lat, lng, c.lat, c.lng), c.name))

    async def update_center(self, center_id: UUID, *, fields: dict[str, Any]) -> Center:
        center = await self.get_center(center_id)
        new_name = fields.get("name")
        if new_name is not None and new_name in self.taken_names:
            raise CenterAlreadyExistsError(f"A center named {new_name!r} already exists")
        for key, value in fields.items():
            setattr(center, key, value)
        return center


def _use_service(service: object) -> None:
    app.dependency_overrides[get_center_service] = lambda: service


def _headers(*, user_type: str = "ADMIN", user_id: UUID | None = None) -> dict[str, str]:
    token = create_access_token(
        str(user_id or uuid4()),
        claims={"name": "alice", "type": user_type},
    )
    return {"Authorization": f"Bearer {token}"}


def _payload(**overrides: Any) -> dict:
    body = {"name": "Riyadh Hub", **_RIYADH}
    body.update(overrides)
    return body


@pytest.fixture(autouse=True)
def _clear_overrides() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()


# --- create ---------------------------------------------------------------


async def test_create_center_as_admin_returns_the_record(client: AsyncClient) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.post("/api/v1/centers", json=_payload(), headers=_headers())

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Riyadh Hub"
    assert body["lat"] == _RIYADH["lat"]
    assert body["lng"] == _RIYADH["lng"]
    assert body["is_active"] is True
    assert "id" in body and "created_at" in body and "updated_at" in body
    assert [c.name for c in service.centers.values()] == ["Riyadh Hub"]


async def test_create_center_rejects_anonymous_callers(client: AsyncClient) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.post("/api/v1/centers", json=_payload())

    assert response.status_code == 401
    assert service.centers == {}


@pytest.mark.parametrize("user_type", ["END_USER", "DRONE"])
async def test_create_center_forbids_non_admins(client: AsyncClient, user_type: str) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.post(
        "/api/v1/centers", json=_payload(), headers=_headers(user_type=user_type)
    )

    assert response.status_code == 403
    assert service.centers == {}


async def test_create_center_rejects_duplicate_name(client: AsyncClient) -> None:
    service = _FakeCenterService(taken_names={"Riyadh Hub"})
    _use_service(service)

    response = await client.post("/api/v1/centers", json=_payload(), headers=_headers())

    assert response.status_code == 409


@pytest.mark.parametrize(
    "overrides",
    [
        {"lat": 91},  # latitude out of range
        {"lng": 181},  # longitude out of range
        {"lat": "north"},  # non-numeric
        {"name": ""},  # empty name
    ],
)
async def test_create_center_rejects_invalid_payloads(client: AsyncClient, overrides: dict) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.post("/api/v1/centers", json=_payload(**overrides), headers=_headers())

    assert response.status_code == 422
    assert service.centers == {}


# --- list -----------------------------------------------------------------


async def test_list_centers_returns_all(client: AsyncClient) -> None:
    centers = [_make_center(name="Riyadh Hub"), _make_center(name="Jeddah Hub")]
    service = _FakeCenterService(centers)
    _use_service(service)

    response = await client.get("/api/v1/centers", headers=_headers(user_type="END_USER"))

    assert response.status_code == 200
    assert {c["name"] for c in response.json()} == {"Riyadh Hub", "Jeddah Hub"}


async def test_list_centers_filters_by_active_state(client: AsyncClient) -> None:
    centers = [
        _make_center(name="Active", is_active=True),
        _make_center(name="Retired", is_active=False),
    ]
    service = _FakeCenterService(centers)
    _use_service(service)

    response = await client.get("/api/v1/centers", params={"is_active": "true"}, headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert [c["name"] for c in body] == ["Active"]


async def test_list_centers_respects_limit(client: AsyncClient) -> None:
    centers = [_make_center(name=f"Hub {i}") for i in range(5)]
    service = _FakeCenterService(centers)
    _use_service(service)

    response = await client.get("/api/v1/centers", params={"limit": 2}, headers=_headers())

    assert response.status_code == 200
    assert len(response.json()) == 2


async def test_list_centers_rejects_invalid_limit(client: AsyncClient) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.get("/api/v1/centers", params={"limit": 0}, headers=_headers())

    assert response.status_code == 422


async def test_list_centers_rejects_anonymous_callers(client: AsyncClient) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.get("/api/v1/centers")

    assert response.status_code == 401


# --- get ------------------------------------------------------------------


async def test_get_center_returns_the_record(client: AsyncClient) -> None:
    center = _make_center()
    service = _FakeCenterService([center])
    _use_service(service)

    response = await client.get(f"/api/v1/centers/{center.id}", headers=_headers(user_type="DRONE"))

    assert response.status_code == 200
    assert response.json()["id"] == str(center.id)


async def test_get_center_unknown_id_returns_404(client: AsyncClient) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.get(f"/api/v1/centers/{uuid4()}", headers=_headers())

    assert response.status_code == 404


async def test_get_center_rejects_anonymous_callers(client: AsyncClient) -> None:
    center = _make_center()
    service = _FakeCenterService([center])
    _use_service(service)

    response = await client.get(f"/api/v1/centers/{center.id}")

    assert response.status_code == 401


# --- nearest --------------------------------------------------------------

_JEDDAH = {"lat": 21.4858, "lng": 39.1925}


async def test_nearest_center_returns_closest_active_with_distance(client: AsyncClient) -> None:
    riyadh = _make_center(name="Riyadh Hub", **_RIYADH)
    jeddah = _make_center(name="Jeddah Hub", **_JEDDAH)
    service = _FakeCenterService([riyadh, jeddah])
    _use_service(service)

    # A point right by Jeddah should resolve to the Jeddah hub, not Riyadh.
    response = await client.get(
        "/api/v1/centers/nearest",
        params={"lat": 21.5, "lng": 39.2},
        headers=_headers(user_type="DRONE"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(jeddah.id)
    assert body["distance_km"] == pytest.approx(
        haversine_km(21.5, 39.2, jeddah.lat, jeddah.lng)
    )


async def test_nearest_center_ignores_inactive_centers(client: AsyncClient) -> None:
    retired_but_near = _make_center(name="Retired", lat=24.7, lng=46.7, is_active=False)
    active_but_far = _make_center(name="Active", is_active=True, **_JEDDAH)
    service = _FakeCenterService([retired_but_near, active_but_far])
    _use_service(service)

    response = await client.get(
        "/api/v1/centers/nearest", params={"lat": 24.71, "lng": 46.67}, headers=_headers()
    )

    assert response.status_code == 200
    assert response.json()["id"] == str(active_but_far.id)


async def test_nearest_center_returns_404_when_no_active_center(client: AsyncClient) -> None:
    service = _FakeCenterService([_make_center(is_active=False)])
    _use_service(service)

    response = await client.get(
        "/api/v1/centers/nearest", params=_RIYADH, headers=_headers(user_type="DRONE")
    )

    assert response.status_code == 404


async def test_nearest_center_rejects_anonymous_callers(client: AsyncClient) -> None:
    service = _FakeCenterService([_make_center()])
    _use_service(service)

    response = await client.get("/api/v1/centers/nearest", params=_RIYADH)

    assert response.status_code == 401


async def test_nearest_center_requires_coordinates(client: AsyncClient) -> None:
    service = _FakeCenterService([_make_center()])
    _use_service(service)

    response = await client.get("/api/v1/centers/nearest", headers=_headers())

    assert response.status_code == 422


async def test_nearest_center_rejects_invalid_coordinates(client: AsyncClient) -> None:
    service = _FakeCenterService([_make_center()])
    _use_service(service)

    response = await client.get(
        "/api/v1/centers/nearest", params={"lat": 91, "lng": 46.7}, headers=_headers()
    )

    assert response.status_code == 422


# --- update ---------------------------------------------------------------


async def test_update_center_as_admin_applies_changes(client: AsyncClient) -> None:
    center = _make_center(name="Old", is_active=True)
    service = _FakeCenterService([center])
    _use_service(service)

    response = await client.patch(
        f"/api/v1/centers/{center.id}",
        json={"name": "New", "is_active": False},
        headers=_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "New"
    assert body["is_active"] is False
    # Unspecified fields are left untouched.
    assert body["lat"] == _RIYADH["lat"]


@pytest.mark.parametrize("user_type", ["END_USER", "DRONE"])
async def test_update_center_forbids_non_admins(client: AsyncClient, user_type: str) -> None:
    center = _make_center()
    service = _FakeCenterService([center])
    _use_service(service)

    response = await client.patch(
        f"/api/v1/centers/{center.id}",
        json={"name": "New"},
        headers=_headers(user_type=user_type),
    )

    assert response.status_code == 403
    assert service.centers[center.id].name == center.name


async def test_update_center_unknown_id_returns_404(client: AsyncClient) -> None:
    service = _FakeCenterService()
    _use_service(service)

    response = await client.patch(
        f"/api/v1/centers/{uuid4()}", json={"name": "New"}, headers=_headers()
    )

    assert response.status_code == 404


async def test_update_center_rejects_empty_body(client: AsyncClient) -> None:
    center = _make_center()
    service = _FakeCenterService([center])
    _use_service(service)

    response = await client.patch(f"/api/v1/centers/{center.id}", json={}, headers=_headers())

    assert response.status_code == 422


async def test_update_center_rejects_all_null_body(client: AsyncClient) -> None:
    # A body that only sets fields to null carries no change and must not be a silent no-op.
    center = _make_center(name="Old")
    service = _FakeCenterService([center])
    _use_service(service)

    response = await client.patch(
        f"/api/v1/centers/{center.id}", json={"name": None}, headers=_headers()
    )

    assert response.status_code == 422
    assert service.centers[center.id].name == "Old"


async def test_update_center_rejects_duplicate_name(client: AsyncClient) -> None:
    center = _make_center(name="Riyadh Hub")
    service = _FakeCenterService([center], taken_names={"Jeddah Hub"})
    _use_service(service)

    response = await client.patch(
        f"/api/v1/centers/{center.id}", json={"name": "Jeddah Hub"}, headers=_headers()
    )

    assert response.status_code == 409


async def test_update_center_rejects_invalid_coordinates(client: AsyncClient) -> None:
    center = _make_center()
    service = _FakeCenterService([center])
    _use_service(service)

    response = await client.patch(
        f"/api/v1/centers/{center.id}", json={"lat": 91}, headers=_headers()
    )

    assert response.status_code == 422
