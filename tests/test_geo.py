import pytest

from app.core.geo import haversine_km

_RIYADH = (24.7136, 46.6753)
_JEDDAH = (21.4858, 39.1925)


def test_haversine_zero_distance_for_same_point() -> None:
    assert haversine_km(*_RIYADH, *_RIYADH) == pytest.approx(0.0)


def test_haversine_is_symmetric() -> None:
    there = haversine_km(*_RIYADH, *_JEDDAH)
    back = haversine_km(*_JEDDAH, *_RIYADH)
    assert there == pytest.approx(back)


def test_haversine_matches_known_distance() -> None:
    # Riyadh→Jeddah is roughly 850 km great-circle.
    assert haversine_km(*_RIYADH, *_JEDDAH) == pytest.approx(850, abs=30)
