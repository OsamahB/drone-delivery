from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError

from app.core.security import create_access_token, decode_access_token
from app.dependencies import get_current_user, require_admin, require_drone
from app.main import app
from app.modules.users.models import User, UserType
from app.modules.users.schemas import CurrentUser
from app.modules.users.service import (
    AuthenticationError,
    DroneAlreadyExistsError,
    UserAlreadyExistsError,
    UserService,
    get_user_service,
)


class _FakeUserService:
    """Stand-in for UserService that avoids a real database.

    ``known_type`` is the type the named user was provisioned with; ``None`` simulates a name that no admin has provisioned
    yet. ``existing_names`` are names that ``create_user`` should treat as already taken.
    """

    def __init__(
        self,
        *,
        known_type: UserType | None = UserType.ADMIN,
        existing_names: set[str] | None = None,
    ) -> None:
        self.known_type = known_type
        self.existing_names = set(existing_names or ())
        self.calls: list[dict[str, object]] = []
        self.created: list[User] = []

    async def authenticate(self, *, name: str, type: UserType, ip_address: str, serial_number: str | None = None) -> User:
        self.calls.append({"name": name, "type": type, "ip_address": ip_address, "serial_number": serial_number})
        if self.known_type is None or self.known_type != type:
            raise AuthenticationError("Unknown user or incorrect user type")
        return User(id=uuid4(), name=name, type=type, ip_address=ip_address)

    async def create_user(self, *, name: str, ip_address: str, type: UserType, serial_number: str | None = None) -> User:
        if name in self.existing_names:
            raise UserAlreadyExistsError(f"A user named {name!r} already exists")
        user = User(
            id=uuid4(),
            name=name,
            ip_address=ip_address,
            type=type,
            created_at=datetime.now(UTC),
        )
        self.created.append(user)
        return user


def _use_service(service: object) -> None:
    app.dependency_overrides[get_user_service] = lambda: service


def _admin_headers() -> dict[str, str]:
    token = create_access_token(str(uuid4()), claims={"name": "root", "type": "ADMIN"})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _clear_overrides() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# /auth/login
# --------------------------------------------------------------------------- #


async def test_login_returns_bearer_token_with_identity_claims(client: AsyncClient) -> None:
    _use_service(_FakeUserService())

    response = await client.post("/api/v1/auth/login", json={"name": "alice", "type": "ADMIN"})

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 3600

    claims = decode_access_token(body["access_token"])
    assert claims["name"] == "alice"
    assert claims["type"] == "ADMIN"


async def test_login_rejects_unknown_type(client: AsyncClient) -> None:
    _use_service(_FakeUserService())

    response = await client.post("/api/v1/auth/login", json={"name": "bob", "type": "wizard"})

    assert response.status_code == 422


async def test_login_rejects_unknown_user(client: AsyncClient) -> None:
    # No admin has provisioned this name yet.
    _use_service(_FakeUserService(known_type=None))

    response = await client.post("/api/v1/auth/login", json={"name": "ghost", "type": "ADMIN"})

    assert response.status_code == 401


async def test_login_rejects_mismatched_type(client: AsyncClient) -> None:
    _use_service(_FakeUserService(known_type=UserType.ADMIN))

    response = await client.post("/api/v1/auth/login", json={"name": "alice", "type": "DRONE", "serial_number": "DRN-0001"})

    assert response.status_code == 401


async def test_login_drone_authenticates_with_serial_number(client: AsyncClient) -> None:
    service = _FakeUserService(known_type=UserType.DRONE)
    _use_service(service)

    response = await client.post("/api/v1/auth/login", json={"name": "dronebot", "type": "DRONE", "serial_number": "DRN-0001"})

    assert response.status_code == 200
    claims = decode_access_token(response.json()["access_token"])
    assert claims["type"] == "DRONE"
    # The serial number is forwarded to the service as the drone's whitelist credential.
    assert service.calls[-1]["serial_number"] == "DRN-0001"


async def test_login_drone_requires_serial_number(client: AsyncClient) -> None:
    service = _FakeUserService(known_type=UserType.DRONE)
    _use_service(service)

    response = await client.post("/api/v1/auth/login", json={"name": "dronebot", "type": "DRONE"})

    assert response.status_code == 422
    assert service.calls == []


async def test_login_rejects_serial_number_for_non_drone(client: AsyncClient) -> None:
    service = _FakeUserService()
    _use_service(service)

    response = await client.post("/api/v1/auth/login", json={"name": "alice", "type": "ADMIN", "serial_number": "DRN-0001"})

    assert response.status_code == 422
    assert service.calls == []


# --------------------------------------------------------------------------- #
# /auth/me + bearer validation
# --------------------------------------------------------------------------- #


async def test_me_requires_a_token(client: AsyncClient) -> None:
    response = await client.get("/api/v1/auth/me")

    assert response.status_code == 401


async def test_me_rejects_a_garbage_token(client: AsyncClient) -> None:
    response = await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer not-a-jwt"})

    assert response.status_code == 401


async def test_me_returns_identity_for_valid_token(client: AsyncClient) -> None:
    user_id = uuid4()
    token = create_access_token(str(user_id), claims={"name": "alice", "type": "ADMIN"})

    response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.json()
    assert body == {"id": str(user_id), "name": "alice", "type": "ADMIN", "drone": None}


# --------------------------------------------------------------------------- #
# dependency-level checks
# --------------------------------------------------------------------------- #


async def test_get_current_user_rejects_missing_credentials() -> None:
    with pytest.raises(HTTPException) as exc:
        await get_current_user(credentials=None)
    assert exc.value.status_code == 401


async def test_get_current_user_parses_claims() -> None:
    user_id = uuid4()
    token = create_access_token(str(user_id), claims={"name": "dronebot", "type": "DRONE"})
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    current = await get_current_user(credentials=creds)

    assert current.id == user_id
    assert current.type is UserType.DRONE


async def test_require_roles_allows_matching_type() -> None:
    user = CurrentUser(id=uuid4(), name="root", type=UserType.ADMIN)
    assert await require_admin(current_user=user) is user


async def test_require_roles_forbids_other_types() -> None:
    user = CurrentUser(id=uuid4(), name="alice", type=UserType.ADMIN)
    with pytest.raises(HTTPException) as exc:
        await require_drone(current_user=user)
    assert exc.value.status_code == 403


# --------------------------------------------------------------------------- #
# POST /users (admin-only provisioning)
# --------------------------------------------------------------------------- #


async def test_create_user_provisions_and_returns_the_record(client: AsyncClient) -> None:
    service = _FakeUserService()
    _use_service(service)

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "ip_address": "203.0.113.7", "type": "DRONE", "serial_number": "DRN-0001"},
        headers=_admin_headers(),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "carol"
    assert body["ip_address"] == "203.0.113.7"
    assert body["type"] == "DRONE"
    assert "id" in body and "created_at" in body
    assert [u.name for u in service.created] == ["carol"]


async def test_create_user_rejects_anonymous_callers(client: AsyncClient) -> None:
    _use_service(_FakeUserService())

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "ip_address": "203.0.113.7", "type": "DRONE", "serial_number": "DRN-0001"},
    )

    assert response.status_code == 401


async def test_create_user_forbids_non_admins(client: AsyncClient) -> None:
    _use_service(_FakeUserService())
    token = create_access_token(str(uuid4()), claims={"name": "alice", "type": "END_USER"})

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "ip_address": "203.0.113.7", "type": "DRONE", "serial_number": "DRN-0001"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 403


async def test_create_user_conflicts_on_duplicate_name(client: AsyncClient) -> None:
    _use_service(_FakeUserService(existing_names={"carol"}))

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "ip_address": "203.0.113.7", "type": "DRONE", "serial_number": "DRN-0001"},
        headers=_admin_headers(),
    )

    assert response.status_code == 409


async def test_create_user_requires_serial_number_for_drone(client: AsyncClient) -> None:
    service = _FakeUserService()
    _use_service(service)

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "ip_address": "203.0.113.7", "type": "DRONE"},
        headers=_admin_headers(),
    )

    assert response.status_code == 422
    assert service.created == []


async def test_create_user_rejects_serial_number_for_non_drone(client: AsyncClient) -> None:
    service = _FakeUserService()
    _use_service(service)

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "ip_address": "203.0.113.7", "type": "END_USER", "serial_number": "DRN-0001"},
        headers=_admin_headers(),
    )

    assert response.status_code == 422
    assert service.created == []


async def test_create_user_rejects_invalid_payload(client: AsyncClient) -> None:
    _use_service(_FakeUserService())

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "type": "wizard"},
        headers=_admin_headers(),
    )

    assert response.status_code == 422


async def test_create_user_rejects_malformed_ip(client: AsyncClient) -> None:
    service = _FakeUserService()
    _use_service(service)

    response = await client.post(
        "/api/v1/users",
        json={"name": "carol", "ip_address": "not-an-ip", "type": "DRONE", "serial_number": "DRN-0001"},
        headers=_admin_headers(),
    )

    assert response.status_code == 422
    assert service.created == []


async def test_create_user_canonicalises_ip(client: AsyncClient) -> None:
    service = _FakeUserService()
    _use_service(service)

    response = await client.post(
        "/api/v1/users",
        json={
            "name": "carol",
            "ip_address": "2001:0db8:0000:0000:0000:0000:0000:0001",
            "type": "DRONE",
            "serial_number": "DRN-0001",
        },
        headers=_admin_headers(),
    )

    assert response.status_code == 201
    assert response.json()["ip_address"] == "2001:db8::1"


# --- UserService.create_user against a fake session -----------------------


class _FakeSession:
    """Minimal AsyncSession stand-in that can raise IntegrityError on flush or commit."""

    def __init__(self, *, fail_on: str | None = None) -> None:
        self.fail_on = fail_on  # "flush", "commit", or None
        self.rolled_back = False
        self.committed = False

    def add(self, _obj: object) -> None:
        pass

    async def flush(self) -> None:
        if self.fail_on == "flush":
            raise IntegrityError("INSERT", {}, Exception('unique constraint "users_name_key"'))

    async def commit(self) -> None:
        if self.fail_on == "commit":
            raise IntegrityError("INSERT", {}, Exception('unique constraint "ix_drones_serial_number"'))
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True

    async def refresh(self, _obj: object) -> None:
        pass


async def test_create_user_duplicate_drone_name_maps_to_user_exists() -> None:
    # Regression: a DRONE whose name collides fails at flush(); it must surface as
    # UserAlreadyExistsError (409), not an uncaught IntegrityError (500).
    session = _FakeSession(fail_on="flush")
    service = UserService(session)

    with pytest.raises(UserAlreadyExistsError):
        await service.create_user(name="carol", ip_address="203.0.113.7", type=UserType.DRONE, serial_number="DRN-0001")
    assert session.rolled_back is True


async def test_create_user_duplicate_end_user_name_maps_to_user_exists() -> None:
    session = _FakeSession(fail_on="flush")
    service = UserService(session)

    with pytest.raises(UserAlreadyExistsError):
        await service.create_user(name="carol", ip_address="203.0.113.7", type=UserType.END_USER)
    assert session.rolled_back is True


async def test_create_user_duplicate_serial_maps_to_drone_exists() -> None:
    # The drone INSERT fails at commit(); a serial clash maps to DroneAlreadyExistsError.
    session = _FakeSession(fail_on="commit")
    service = UserService(session)

    with pytest.raises(DroneAlreadyExistsError):
        await service.create_user(name="carol", ip_address="203.0.113.7", type=UserType.DRONE, serial_number="DRN-0001")
    assert session.rolled_back is True


async def test_create_user_drone_success_commits() -> None:
    session = _FakeSession()
    service = UserService(session)

    user = await service.create_user(name="carol", ip_address="203.0.113.7", type=UserType.DRONE, serial_number="DRN-0001")

    assert user.name == "carol"
    assert session.committed is True
    assert session.rolled_back is False


# --- UserService.authenticate against a statement-capturing session --------


class _FakeResult:
    """Stand-in for an SQLAlchemy ``Result`` returning a preset row."""

    def __init__(self, value: User | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> User | None:
        return self._value


class _CapturingSession:
    """AsyncSession stand-in that records the statement and returns a canned row."""

    def __init__(self, *, result: User | None) -> None:
        self.result = result
        self.statements: list[object] = []

    async def execute(self, statement: object) -> _FakeResult:
        self.statements.append(statement)
        return _FakeResult(self.result)


async def test_authenticate_drone_whitelists_on_serial_not_ip() -> None:
    user = User(id=uuid4(), name="dronebot", type=UserType.DRONE, ip_address="203.0.113.7")
    session = _CapturingSession(result=user)
    service = UserService(session)

    result = await service.authenticate(
        name="dronebot", type=UserType.DRONE, ip_address="198.51.100.9", serial_number="DRN-0001"
    )

    assert result is user
    compiled = session.statements[-1].compile()
    # Drone auth joins the drones table and whitelists by serial number...
    assert "drones" in str(compiled).lower()
    assert "DRN-0001" in compiled.params.values()
    # ...and the caller's IP is *not* part of the match.
    assert "198.51.100.9" not in compiled.params.values()


async def test_authenticate_drone_rejects_unknown_serial() -> None:
    session = _CapturingSession(result=None)
    service = UserService(session)

    with pytest.raises(AuthenticationError):
        await service.authenticate(name="dronebot", type=UserType.DRONE, ip_address="203.0.113.7", serial_number="DRN-9999")


async def test_authenticate_non_drone_whitelists_on_ip() -> None:
    user = User(id=uuid4(), name="alice", type=UserType.ADMIN, ip_address="203.0.113.7")
    session = _CapturingSession(result=user)
    service = UserService(session)

    result = await service.authenticate(name="alice", type=UserType.ADMIN, ip_address="203.0.113.7")

    assert result is user
    compiled = session.statements[-1].compile()
    assert "drones" not in str(compiled).lower()
    assert "203.0.113.7" in compiled.params.values()
