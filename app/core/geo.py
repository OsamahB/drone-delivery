from math import asin, cos, radians, sin, sqrt

# Mean radius of the Earth in kilometres, used for great-circle distances.
EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance, in kilometres, between two WGS-84 points.

    The pure-Python counterpart to the SQL ``_haversine_km`` in the drones service: that one builds a column expression for
    ranking rows in the database, whereas this computes the distance between two already-known coordinates (e.g. a drone's live
    position and an order's dropoff) for ETA estimation.
    """
    d_lat = radians(lat2 - lat1)
    d_lng = radians(lng2 - lng1)
    a = sin(d_lat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(d_lng / 2) ** 2
    return 2 * EARTH_RADIUS_KM * asin(sqrt(a))
