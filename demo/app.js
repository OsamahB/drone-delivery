/* Drone Delivery — fleet simulator UI.
 *
 * Talks to the FastAPI backend through the same-origin proxy (demo/serve.py),
 * which stamps the X-Forwarded-For the login IP-check expects. Each logged-in
 * drone is an independent client with its own token; a single tick loop flies
 * the auto-mode drones to their assigned pickup, then dropoff, advancing the
 * order's state along the way. An "operator" admin creates orders and polls the
 * full order list for the map + sidebar.
 */

const CFG = window.DEMO;
const API = CFG.apiBase;

const TICK_MS = 600; // simulation cadence
const TICK_S = TICK_MS / 1000;
const ARRIVE_KM = 0.12; // close enough to "arrive" at pickup/dropoff
const DEFAULT_SPEED_KMPH = 2000; // demo cruising speed (snappy, not realistic)

// ---------------------------------------------------------------------------
// API helpers
// ---------------------------------------------------------------------------
async function api(path, { method = "GET", token = null, body = null } = {}) {
  const headers = {};
  if (body !== null) headers["Content-Type"] = "application/json";
  if (token) headers["Authorization"] = `Bearer ${token}`;
  let res;
  try {
    res = await fetch(API + path, {
      method,
      headers,
      body: body !== null ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    return { ok: false, status: 0, data: { detail: String(e) } };
  }
  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch { data = { detail: text }; }
  }
  return { ok: res.ok, status: res.status, data };
}

async function login(name, type, serialNumber = null) {
  const body = { name, type };
  if (serialNumber !== null) body.serial_number = serialNumber;
  const res = await api("/auth/login", { method: "POST", body });
  if (!res.ok) throw new Error(res.data?.detail || `login failed (${res.status})`);
  return res.data.access_token;
}

// ---------------------------------------------------------------------------
// Geo helpers
// ---------------------------------------------------------------------------
function haversineKm(aLat, aLng, bLat, bLng) {
  const R = 6371;
  const toRad = (d) => (d * Math.PI) / 180;
  const dLat = toRad(bLat - aLat);
  const dLng = toRad(bLng - aLng);
  const s =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(aLat)) * Math.cos(toRad(bLat)) * Math.sin(dLng / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(s));
}

function randomNear(lat, lng, spreadDeg = 0.08) {
  return {
    lat: +(lat + (Math.random() - 0.5) * 2 * spreadDeg).toFixed(5),
    lng: +(lng + (Math.random() - 0.5) * 2 * spreadDeg).toFixed(5),
  };
}

// ---------------------------------------------------------------------------
// Activity log
// ---------------------------------------------------------------------------
const logEl = document.getElementById("log");
function logMsg(msg, cls = "") {
  const line = document.createElement("div");
  const t = new Date().toLocaleTimeString();
  line.innerHTML = `<span class="t">${t}</span><span class="${cls}">${msg}</span>`;
  logEl.prepend(line);
  while (logEl.childElementCount > 200) logEl.lastChild.remove();
}

function banner(msg, kind = "error") {
  const el = document.getElementById("banner");
  el.textContent = msg;
  el.className = `banner ${kind === "info" ? "info" : ""}`;
}
function hideBanner() {
  document.getElementById("banner").className = "banner hidden";
}

// ---------------------------------------------------------------------------
// Map
// ---------------------------------------------------------------------------
const map = L.map("map", { zoomControl: true }).setView([CFG.home.lat, CFG.home.lng], 12);
L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", {
  attribution: "&copy; OpenStreetMap &copy; CARTO",
  maxZoom: 19,
}).addTo(map);

const orderLayer = L.layerGroup().addTo(map);

function droneIcon(emoji, label, statusClass) {
  return L.divIcon({
    className: "",
    html: `<div class="drone-marker"><div class="dot">${emoji}</div><div class="tag">${label}</div></div>`,
    iconSize: [80, 40],
    iconAnchor: [40, 20],
  });
}

function pinIcon(emoji) {
  return L.divIcon({
    className: "",
    html: `<div class="pin">${emoji}</div>`,
    iconSize: [24, 24],
    iconAnchor: [12, 22],
  });
}

// ---------------------------------------------------------------------------
// Operator (admin): creates orders, polls the full order list
// ---------------------------------------------------------------------------
const operator = { token: null };
let deliveredCount = 0;
const seenTerminal = new Set();

// Resolve once the operator (admin) token is available; drones need it to activate.
async function ensureOperator(timeoutMs = 4000) {
  const start = Date.now();
  while (!operator.token && Date.now() - start < timeoutMs) {
    await new Promise((r) => setTimeout(r, 150));
  }
  return operator.token;
}

async function initOperator() {
  try {
    operator.token = await login(CFG.operatorName, "ADMIN");
    document.getElementById("op-badge").className = "badge b-AVAILABLE";
    document.getElementById("op-badge").textContent = "online";
    hideBanner();
    logMsg(`Operator <b>${CFG.operatorName}</b> online`, "ok");
    pollOrders();
    setInterval(pollOrders, 10000);
  } catch (e) {
    banner(`Operator login failed: ${e.message}. Did you run the seed?  →  python -m demo.seed`);
    logMsg(`Operator login failed: ${e.message}`, "err");
  }
}

let orders = [];
async function pollOrders() {
  if (!operator.token) return;
  const res = await api("/orders?limit=200", { token: operator.token });
  if (!res.ok) return;
  orders = res.data;
  renderOrders();
  drawOrders();
  for (const o of orders) {
    if (["DELIVERED", "CANCELLED", "FAILED"].includes(o.status) && !seenTerminal.has(o.id)) {
      seenTerminal.add(o.id);
      if (o.status === "DELIVERED") deliveredCount++;
      logMsg(`Order <code>${o.id.slice(0, 8)}</code> → <b>${o.status}</b>`,
        o.status === "DELIVERED" ? "ok" : "warn");
    }
  }
  updateStats();
}

function renderOrders() {
  const box = document.getElementById("orders");
  const active = orders.filter((o) => !["DELIVERED", "CANCELLED", "FAILED"].includes(o.status));
  const recent = orders.slice(0, 12);
  box.innerHTML = "";
  if (recent.length === 0) {
    box.innerHTML = `<p class="hint">No orders yet — create one above.</p>`;
  }
  for (const o of recent) {
    const item = document.createElement("div");
    item.className = "order-item";
    item.innerHTML =
      `<code>${o.id.slice(0, 8)}</code>` +
      `<span class="badge b-${o.status}">${o.status}</span>`;
    box.appendChild(item);
  }
  document.getElementById("order-hint").textContent =
    `${active.length} active · ${orders.length} total`;
}

function drawOrders() {
  orderLayer.clearLayers();
  for (const o of orders) {
    if (["DELIVERED", "CANCELLED", "FAILED"].includes(o.status)) continue;
    const pu = [o.origin.lat, o.origin.lng];
    const drop = [o.destination.lat, o.destination.lng];
    L.polyline([pu, drop], { color: "#4da3ff", weight: 1.5, dashArray: "5,7", opacity: 0.6 }).addTo(orderLayer);
    L.marker(pu, { icon: pinIcon("📦") }).addTo(orderLayer)
      .bindTooltip(`pickup · ${o.status}`, { direction: "top" });
    L.marker(drop, { icon: pinIcon("🏁") }).addTo(orderLayer)
      .bindTooltip(`dropoff · ${o.id.slice(0, 8)}`, { direction: "top" });
  }
}

function updateStats() {
  document.getElementById("stat-drones").textContent = fleet.size;
  document.getElementById("stat-active").textContent =
    orders.filter((o) => !["DELIVERED", "CANCELLED", "FAILED"].includes(o.status)).length;
  document.getElementById("stat-delivered").textContent = deliveredCount;
}

async function createOrder(origin, destination) {
  if (!operator.token) return banner("Operator offline — cannot create orders.");
  const res = await api("/orders", {
    method: "POST",
    token: operator.token,
    body: { origin, destination },
  });
  if (res.ok) {
    logMsg(`New order <code>${res.data.id.slice(0, 8)}</code> created`, "ok");
    pollOrders();
  } else {
    logMsg(`Create order failed: ${res.data?.detail}`, "err");
  }
}

// ---------------------------------------------------------------------------
// Drone client
// ---------------------------------------------------------------------------
const fleet = new Map(); // name -> Drone

class Drone {
  constructor(name) {
    this.name = name;
    this.token = null;
    this.id = null;
    this.serial = CFG.droneSerials[name] || name;
    this.status = "AVAILABLE";
    this.lat = CFG.home.lat;
    this.lng = CFG.home.lng;
    this.assigned = null; // last assigned-order payload
    this.returningTo = null; // {name, lat, lng} center to fly home to after a delivery
    this.auto = true;
    this.speed = DEFAULT_SPEED_KMPH;
    this.busy = false;
    this.marker = null;
    this.note = "";
  }

  async connect() {
    this.token = await login(this.name, "DRONE", this.serial);
    const me = await api("/auth/me", { token: this.token });
    const d = me.data?.drone;
    if (d) {
      this.id = d.id;
      this.serial = d.serial_number;
      this.status = d.status;
      if (d.location) { this.lat = d.location.lat; this.lng = d.location.lng; }
    }
  }

  // Drones are seeded PARKED (MAINTENANCE) so only ones the UI controls can win
  // an assignment. Logging in activates this drone (admin fix → AVAILABLE) at its
  // seeded position, making it immediately assignable.
  async activate() {
    await ensureOperator();
    if (!operator.token) { this.note = "operator offline — not activated"; return; }
    const res = await api(`/drones/${this.id}`, {
      method: "PATCH",
      token: operator.token,
      body: { status: "AVAILABLE" },
    });
    if (res.ok) {
      this.status = res.data.status;
      if (res.data.location) { this.lat = res.data.location.lat; this.lng = res.data.location.lng; }
    } else if (res.status === 409) {
      this.status = "AVAILABLE"; // already in service
    } else {
      this.note = `activation failed: ${res.data?.detail || res.status}`;
    }
  }

  emoji() {
    if (this.status === "MAINTENANCE") return "🛠️";
    if (this.status === "DELIVERING") return "📦";
    return "🚁";
  }

  ensureMarker() {
    const label = `${this.serial}`;
    if (!this.marker) {
      this.marker = L.marker([this.lat, this.lng], { icon: droneIcon(this.emoji(), label) }).addTo(map);
    } else {
      this.marker.setLatLng([this.lat, this.lng]);
      this.marker.setIcon(droneIcon(this.emoji(), label));
    }
    this.marker.bindTooltip(`${this.serial} · ${this.status}`, { direction: "top" });
  }

  // Heartbeat doubles as our state sync: the snapshot carries the drone's status
  // and its assigned order (if any), so we never need to poll the assigned-order
  // endpoint (whose "no assignment" answer is a 404 the browser would log as noise).
  async pulse() {
    const res = await api("/drones/me/heartbeat", {
      method: "POST",
      token: this.token,
      body: { lat: +this.lat.toFixed(6), lng: +this.lng.toFixed(6) },
    });
    if (res.ok) {
      this.status = res.data.status;
      this.assigned = res.data.assigned_order || null;
    }
    return res;
  }

  async advance(status) {
    const res = await api("/drones/me/assigned-order", {
      method: "PATCH",
      token: this.token,
      body: { status },
    });
    return res;
  }

  // Ask the backend which active center is closest to where we are now. Drones use
  // this to choose where to fly back to once a delivery is done; returns the center
  // payload ({name, lat, lng, ...}) or null when none is available (404).
  async nearestCenter() {
    const res = await api(
      `/centers/nearest?lat=${this.lat.toFixed(6)}&lng=${this.lng.toFixed(6)}`,
      { token: this.token },
    );
    return res.ok ? res.data : null;
  }

  async breakDown() {
    this.busy = true; // hold off the tick loop so a stray heartbeat can't undo this
    try {
      const res = await api("/drones/me/break", { method: "POST", token: this.token });
      if (res.ok) { this.status = res.data.status; this.assigned = null; this.note = "broken — goods handed off"; }
      logMsg(`${this.serial} broke down 🛠️`, "warn");
    } finally {
      this.busy = false;
      renderCard(this);
    }
  }

  async fix() {
    // Marking a drone fixed is an admin action (PATCH /drones/{id}).
    if (!operator.token) return banner("Operator offline — cannot fix drones.");
    this.busy = true;
    try {
      const res = await api(`/drones/${this.id}`, {
        method: "PATCH",
        token: operator.token,
        body: { status: "AVAILABLE" },
      });
      if (res.ok) { this.status = "AVAILABLE"; this.note = ""; logMsg(`${this.serial} fixed ✅`, "ok"); }
      else logMsg(`Fix ${this.serial} failed: ${res.data?.detail}`, "err");
    } finally {
      this.busy = false;
      renderCard(this);
    }
  }

  // One simulation tick. Manual drones just sync state; auto drones fly toward the
  // current leg's target (pickup, then dropoff), advance the order on arrival, and
  // once delivered head home to their nearest center before going idle there.
  async step() {
    if (this.busy || this.status === "MAINTENANCE") return;
    this.busy = true;
    try {
      if (!this.auto) {
        await this.pulse(); // keep status + assignment fresh so manual buttons enable
        this.note = this.assigned ? "manual control" : "idle";
        return;
      }
      const a = this.assigned;
      // A fresh assignment always wins over a return-home leg: if we get re-tasked
      // mid-flight back to a center, drop the home trip and serve the order.
      if (a && (a.order_status === "PENDING" || a.order_status === "PICKED_UP")) this.returningTo = null;
      let target, leg, arriveAction = null, homeLeg = false;
      if (a && a.order_status === "PENDING") {
        target = a.origin; leg = "to pickup"; arriveAction = "PICKED_UP";
      } else if (a && a.order_status === "PICKED_UP") {
        target = a.destination; leg = "to dropoff"; arriveAction = "DELIVERED";
      } else if (this.returningTo) {
        target = this.returningTo; leg = `returning to ${this.returningTo.name}`; homeLeg = true;
      } else {
        this.note = "idle — awaiting assignment";
        await this.pulse(); // discover a new assignment / refresh status
        return;
      }
      const remaining = haversineKm(this.lat, this.lng, target.lat, target.lng);
      const stepKm = (this.speed / 3600) * TICK_S;
      this.note = `${leg} · ${remaining.toFixed(1)} km`;
      if (remaining <= ARRIVE_KM || stepKm >= remaining) {
        this.lat = target.lat; this.lng = target.lng;
        await this.pulse();
        if (homeLeg) {
          // Arrived back at a center; nothing to advance on the order side.
          logMsg(`${this.serial} parked at <b>${this.returningTo.name}</b> 🏠`, "ok");
          this.returningTo = null;
          this.note = "idle — awaiting assignment";
        } else {
          const res = await this.advance(arriveAction);
          if (res.ok) {
            if (arriveAction === "PICKED_UP") {
              logMsg(`${this.serial} picked up <code>${a.order_id.slice(0, 8)}</code>`, "ok");
            } else {
              logMsg(`${this.serial} delivered <code>${a.order_id.slice(0, 8)}</code> ✅`, "ok");
              // Delivery done: the drone now finds its nearest center and heads home.
              const center = await this.nearestCenter();
              if (center) {
                this.returningTo = center;
                logMsg(`${this.serial} heading home to <b>${center.name}</b>`);
              }
            }
          }
        }
        await this.pulse(); // re-sync to the next leg (or idle, if delivered)
      } else {
        const f = stepKm / remaining;
        this.lat += (target.lat - this.lat) * f;
        this.lng += (target.lng - this.lng) * f;
        await this.pulse();
      }
    } catch (e) {
      this.note = `error: ${e.message}`;
    } finally {
      this.busy = false;
      this.ensureMarker();
      renderCard(this);
    }
  }
}

// ---------------------------------------------------------------------------
// Drone cards (sidebar)
// ---------------------------------------------------------------------------
function render() {
  for (const d of fleet.values()) { d.ensureMarker(); renderCard(d); }
  updateStats();
}

function renderCard(d) {
  let card = document.getElementById(`card-${d.name}`);
  if (!card) {
    card = document.createElement("div");
    card.id = `card-${d.name}`;
    document.getElementById("drones").appendChild(card);
  }
  card.className = `drone-card s-${d.status}`;
  const a = d.assigned;
  const orderLine = a
    ? `order <code>${a.order_id.slice(0, 8)}</code> · ${a.order_status}`
    : "no assigned order";
  card.innerHTML = `
    <div class="drone-head">
      <div>
        <span class="drone-title">${d.emoji()} ${d.serial}</span>
        <span class="drone-sub">@ ${d.lat.toFixed(4)}, ${d.lng.toFixed(4)}</span>
      </div>
      <span class="badge b-${d.status}">${d.status.replace(/_/g, " ")}</span>
    </div>
    <div class="drone-meta">${orderLine}${d.note ? " · " + d.note : ""}</div>
    <label class="toggle"><input type="checkbox" ${d.auto ? "checked" : ""} data-auto="${d.name}"> auto-fly &amp; deliver</label>
    <div class="speed">🐢<input type="range" min="300" max="6000" step="100" value="${d.speed}" data-speed="${d.name}">🐇 <span>${d.speed} km/h</span></div>
    <div class="drone-actions">
      <button class="btn small" data-act="pickup" data-name="${d.name}" ${a && a.order_status === "PENDING" ? "" : "disabled"}>Pick up</button>
      <button class="btn small" data-act="deliver" data-name="${d.name}" ${a && a.order_status === "PICKED_UP" ? "" : "disabled"}>Deliver</button>
      <button class="btn small" data-act="fail" data-name="${d.name}" ${a ? "" : "disabled"}>Fail</button>
      <button class="btn small danger" data-act="break" data-name="${d.name}" ${d.status === "MAINTENANCE" ? "disabled" : ""}>Break</button>
      <button class="btn small" data-act="fix" data-name="${d.name}" ${d.status === "MAINTENANCE" ? "" : "disabled"}>Fix</button>
    </div>`;
}

// Delegated controls for the drone cards.
document.getElementById("drones").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const d = fleet.get(btn.dataset.name);
  if (!d) return;
  const act = btn.dataset.act;
  if (act === "break") return d.breakDown();
  if (act === "fix") return d.fix();
  const map = { pickup: "PICKED_UP", deliver: "DELIVERED", fail: "FAILED" };
  d.busy = true; // serialise against the tick loop
  try {
    const res = await d.advance(map[act]);
    if (res.ok) {
      logMsg(`${d.serial} → ${map[act]} (manual)`, "ok");
      await d.pulse();
    } else {
      logMsg(`${d.serial} ${act} failed: ${res.data?.detail}`, "err");
    }
  } finally {
    d.busy = false;
    renderCard(d);
  }
});

document.getElementById("drones").addEventListener("change", (e) => {
  if (e.target.dataset.auto) {
    const d = fleet.get(e.target.dataset.auto);
    d.auto = e.target.checked;
    logMsg(`${d.serial} auto-fly ${d.auto ? "on" : "off"}`);
  }
});
document.getElementById("drones").addEventListener("input", (e) => {
  if (e.target.dataset.speed) {
    const d = fleet.get(e.target.dataset.speed);
    d.speed = +e.target.value;
    e.target.nextElementSibling.textContent = `${d.speed} km/h`;
  }
});

// ---------------------------------------------------------------------------
// Add-drone control
// ---------------------------------------------------------------------------
function refreshPicker() {
  const sel = document.getElementById("drone-picker");
  sel.innerHTML = "";
  const available = CFG.drones.filter((n) => !fleet.has(n));
  for (const n of available) {
    const opt = document.createElement("option");
    opt.value = n; opt.textContent = n;
    sel.appendChild(opt);
  }
  document.getElementById("add-drone").disabled = available.length === 0;
  if (available.length === 0) sel.innerHTML = `<option>all drones logged in</option>`;
}

async function addDrone(name) {
  if (!name || fleet.has(name)) return;
  const d = new Drone(name);
  try {
    await d.connect();
  } catch (e) {
    banner(`Drone ${name} login failed: ${e.message}. Run the seed: python -m demo.seed`);
    logMsg(`Drone ${name} login failed: ${e.message}`, "err");
    return;
  }
  fleet.set(name, d);
  logMsg(`Drone <b>${d.serial}</b> logged in`, "ok");
  d.ensureMarker();
  renderCard(d);
  refreshPicker();
  updateStats();
  await d.activate();
  logMsg(`Drone <b>${d.serial}</b> in service (${d.status})`, d.status === "AVAILABLE" ? "ok" : "warn");
  d.ensureMarker();
  renderCard(d);
}

document.getElementById("add-drone").addEventListener("click", () => {
  addDrone(document.getElementById("drone-picker").value);
});

// ---------------------------------------------------------------------------
// Order creation: random or pick-two-points-on-map
// ---------------------------------------------------------------------------
document.getElementById("random-order").addEventListener("click", () => {
  createOrder(randomNear(CFG.home.lat, CFG.home.lng), randomNear(CFG.home.lat, CFG.home.lng));
});

let picking = null; // null | {origin}
document.getElementById("new-order").addEventListener("click", () => {
  picking = {};
  banner("Click the map to set the PICKUP point…", "info");
});
map.on("click", (e) => {
  if (!picking) return;
  const pt = { lat: +e.latlng.lat.toFixed(5), lng: +e.latlng.lng.toFixed(5) };
  if (!picking.origin) {
    picking.origin = pt;
    banner("Now click the DROPOFF point…", "info");
  } else {
    createOrder(picking.origin, pt);
    picking = null;
    hideBanner();
  }
});

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------
refreshPicker();
initOperator();

// Single global tick drives every auto-mode drone.
setInterval(() => {
  for (const d of fleet.values()) d.step();
}, TICK_MS);
