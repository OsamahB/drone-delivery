"""Shared configuration for the demo tooling (seed + proxy server).

Keeping these in one place guarantees the seeded users and the proxy that fronts the API agree on the one thing the login flow
checks: the caller's IP address.
"""

# Every demo user is provisioned with this source address, and the proxy stamps
# the same value onto the ``X-Forwarded-For`` header of every forwarded request,
# so ``POST /auth/login`` (which matches name + type + IP) always succeeds no
# matter what the browser's real address is. It's a TEST-NET-3 documentation IP.
DEMO_IP = "203.0.113.10"

# Where the real FastAPI service listens (host side). Override with API_TARGET.
API_TARGET = "http://127.0.0.1:8000"

# Riyadh, used as the demo's home region.
HOME_LAT = 24.7136
HOME_LNG = 46.6753

# The fleet provisioned by the seed: (login name, serial number).
DRONES = [
    ("skyhawk-1", "DRN-0001"),
    ("skyhawk-2", "DRN-0002"),
    ("skyhawk-3", "DRN-0003"),
    ("skyhawk-4", "DRN-0004"),
    ("skyhawk-5", "DRN-0005"),
]

# The control-tower operator (an admin: can create + see every order) and a
# plain end user, both usable from the UI.
OPERATOR_NAME = "operator"
END_USER_NAME = "alice"

CENTERS = [
    ("Riyadh North Hub", 24.7600, 46.6400),
    ("Riyadh South Hub", 24.6500, 46.7100),
]
