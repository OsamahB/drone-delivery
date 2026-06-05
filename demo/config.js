// Browser-side demo config. Keep the names in sync with demo/config.py — these
// are the login names the seed provisions, which the UI needs to authenticate.
window.DEMO = {
  apiBase: "/api/v1",
  home: { lat: 24.7600, lng: 46.6400 },
  operatorName: "operator", // an ADMIN: can create + see every order
  endUserName: "alice",
  drones: ["skyhawk-1", "skyhawk-2", "skyhawk-3", "skyhawk-4", "skyhawk-5"],
  // Login name -> hardware serial. A DRONE login is whitelisted by serial number
  // (not IP), so the UI must send it in the login body. Keep in sync with DRONES
  // in demo/config.py.
  droneSerials: {
    "skyhawk-1": "DRN-0001",
    "skyhawk-2": "DRN-0002",
    "skyhawk-3": "DRN-0003",
    "skyhawk-4": "DRN-0004",
    "skyhawk-5": "DRN-0005",
  },
};
