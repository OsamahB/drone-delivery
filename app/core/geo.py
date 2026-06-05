from math import asin, cos, radians, sin, sqrt

from sqlalchemy import ColumnElement, func
from sqlalchemy.orm import InstrumentedAttribute

# Mean radius of the Earth in kilometres, used for great-circle distances.
EARTH_RADIUS_KM = 6371.0

# A mapped numeric coordinate column usable in a SQL distance expression. Center
# coordinates are non-null (``InstrumentedAttribute[float]``) while drone coordinates
# are nullable (``InstrumentedAttribute[float | None]``); accept either.
LatLngColumn = InstrumentedAttribute[float] | InstrumentedAttribute[float | None]


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance, in kilometres, between two WGS-84 points.

    The pure-Python counterpart to :func:`haversine_km_expr`: that one builds a column expression for ranking rows in the
    database, whereas this computes the distance between two already-known coordinates (e.g. a drone's live position and an
    order's dropoff) for ETA estimation.
    """
    d_lat = radians(lat2 - lat1)
    d_lng = radians(lng2 - lng1)
    a = sin(d_lat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(d_lng / 2) ** 2
    return 2 * EARTH_RADIUS_KM * asin(sqrt(a))


def haversine_km_expr(
    lat: float,
    lng: float,
    lat_col: LatLngColumn,
    lng_col: LatLngColumn,
) -> ColumnElement[float]:
    """Build a SQL expression for the great-circle distance, in kilometres, between the fixed point ``(lat, lng)`` and a row's
    ``(lat_col, lng_col)`` coordinates.

    The in-database twin of :func:`haversine_km`: used to rank rows (nearest drone, nearest center) by distance directly in the
    query, so ranking never materialises every row in Python.
    """
    origin_lat = func.radians(lat)
    row_lat = func.radians(lat_col)
    d_lat = func.radians(lat_col - lat)
    d_lng = func.radians(lng_col - lng)
    a = func.power(func.sin(d_lat / 2), 2) + func.cos(origin_lat) * func.cos(row_lat) * func.power(func.sin(d_lng / 2), 2)
    return 2 * EARTH_RADIUS_KM * func.asin(func.sqrt(a))
