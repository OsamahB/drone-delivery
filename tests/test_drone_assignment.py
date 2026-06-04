from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.modules.drones.service import DroneService
from app.modules.jobs.models import JobStatus
from app.modules.orders.models import OrderStatus


def _make_job() -> MagicMock:
    job = MagicMock()
    job.id = uuid4()
    job.order_id = uuid4()
    job.status = JobStatus.PENDING
    job.pickup_lat = 24.7136
    job.pickup_lng = 46.6753
    job.dropoff_lat = 21.4858
    job.dropoff_lng = 39.1925
    return job


def _make_service(job: MagicMock) -> tuple[DroneService, AsyncMock]:
    db = AsyncMock()
    db.get = AsyncMock(return_value=job)
    service = DroneService(db)
    service._send_drone_command = AsyncMock()
    return service, db


async def test_assigns_immediately_when_a_drone_is_available() -> None:
    job = _make_job()
    service, db = _make_service(job)
    drone = MagicMock(id=uuid4())
    service._get_nearest_available_drone = AsyncMock(return_value=drone)

    await service.assign_drone_to_job(job.id)

    # Drone status + job status updates, then a single commit.
    assert db.execute.await_count == 2
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()
    service._send_drone_command.assert_awaited_once()


async def test_waits_and_assigns_when_a_drone_frees_up() -> None:
    job = _make_job()
    service, db = _make_service(job)
    drone = MagicMock(id=uuid4())
    # None on the first poll, a free drone on the second.
    service._get_nearest_available_drone = AsyncMock(side_effect=[None, drone])

    # Zero poll interval keeps the tenacity retry instant.
    with patch("app.modules.drones.service.ASSIGN_WAIT_POLL_SECONDS", 0):
        await service.assign_drone_to_job(job.id)

    # Rolled back once between the two polls, then assigned.
    db.rollback.assert_awaited_once()
    assert service._get_nearest_available_drone.await_count == 2
    service._send_drone_command.assert_awaited_once()


async def test_fails_job_and_order_when_no_drone_appears_before_timeout() -> None:
    job = _make_job()
    service, db = _make_service(job)
    service._get_nearest_available_drone = AsyncMock(return_value=None)

    # Timeout of 0 makes the wait give up after the first failed poll.
    with patch("app.modules.drones.service.ASSIGN_WAIT_TIMEOUT_SECONDS", 0):
        await service.assign_drone_to_job(job.id)

    service._send_drone_command.assert_not_awaited()
    # _fail_job issues the Job + Order FAILED updates, then commits.
    statements = [str(call.args[0]) for call in db.execute.await_args_list]
    assert any("jobs" in s.lower() for s in statements)
    assert any("orders" in s.lower() for s in statements)
    db.commit.assert_awaited_once()


async def test_fail_job_sets_both_statuses_to_failed() -> None:
    job = _make_job()
    service, db = _make_service(job)
    captured = []
    db.execute = AsyncMock(side_effect=lambda stmt: captured.append(stmt))

    await service._fail_job(job.id, job.order_id)

    # Compile to inspect bound parameters; literal_binds can't render the JSONB
    # status_logs concatenation, so check the parameter values instead.
    compiled = [stmt.compile() for stmt in captured]
    sql = [str(c) for c in compiled]
    assert any("jobs" in s for s in sql)
    assert any("orders" in s for s in sql)
    assert all(c.params["status"].value == OrderStatus.FAILED.value for c in compiled)
    db.commit.assert_awaited_once()


async def test_skips_when_job_is_no_longer_pending() -> None:
    job = _make_job()
    job.status = JobStatus.ASSIGNED
    service, db = _make_service(job)
    service._get_nearest_available_drone = AsyncMock()

    await service.assign_drone_to_job(job.id)

    service._get_nearest_available_drone.assert_not_awaited()
    db.commit.assert_not_awaited()


async def test_raises_when_job_is_missing() -> None:
    service, db = _make_service(_make_job())
    db.get = AsyncMock(return_value=None)

    with pytest.raises(ValueError):
        await service.assign_drone_to_job(uuid4())
