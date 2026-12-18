const $ = (selector) => document.querySelector(selector);
const storage = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); }
};
const auth = () => ({ Authorization: `Bearer ${sessionStorage.getItem("operatorKey") || ""}` });
const money = (value) => `₱${Number(value).toFixed(2)}`;
let scanner = null;
let scannerRunning = false;
let audioContext = null;
let roster = storage.get("tap-roster", []);
let queue = storage.get("tap-trip-queue", []);
let vehicles = storage.get("tap-vehicles", []);
let lastScans = storage.get("tap-last-scans", {});

function showNotice(target, message, type = "") {
  target.innerHTML = "";
  const node = document.createElement("div");
  node.className = `notice ${type}`;
  node.textContent = message;
  target.append(node);
}
async function request(url, options = {}, protectedRoute = false) {
  const headers = { ...(options.headers || {}) };
  if (options.body) headers["Content-Type"] = "application/json";
  if (protectedRoute) Object.assign(headers, auth());
  const response = await fetch(url, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data;
}
function setQueueCount() { $("#queue-count").textContent = `${queue.length} queued`; storage.set("tap-trip-queue", queue); }
function parsePass(text) {
  const parts = text.trim().split("|");
  if (parts.length !== 2) throw new Error("Invalid QR pass");
  return { card_code: parts[0], qr_signature: parts[1] };
}
function playBeep() {
  if (!audioContext || audioContext.state !== "running") return;
  const oscillator = audioContext.createOscillator();
  const gain = audioContext.createGain();
  oscillator.frequency.value = 880;
  gain.gain.value = 0.12;
  oscillator.connect(gain);
  gain.connect(audioContext.destination);
  oscillator.start();
  oscillator.stop(audioContext.currentTime + 0.18);
}
function recordScan(pass) {
  const rider = roster.find((item) => item.card_code === pass.card_code);
  const result = $("#driver-result");
  if (!rider || rider.qr_signature !== pass.qr_signature) {
    result.className = "scan-result bad";
    result.textContent = "PASS NOT IN DOWNLOADED RIDER LIST";
    return false;
  }
  const plate = $("#vehicle-select").value;
  const vehicle = vehicles.find((item) => item.plate_number === plate);
  if (!plate || !vehicle) {
    result.className = "scan-result bad";
    result.textContent = "Select a vehicle before scanning.";
    return false;
  }
  const now = Date.now();
  if (now - (lastScans[rider.card_code] || 0) < 30000) return false;
  const balance = Number(rider.balance);
  const fare = Number(vehicle.flat_fare);
  if (balance < fare) {
    result.className = "scan-result bad";
    result.textContent = `${rider.full_name} · INSUFFICIENT LOAD · Bal ${money(balance)}`;
    return false;
  }
  lastScans[rider.card_code] = now;
  storage.set("tap-last-scans", lastScans);
  rider.balance = (balance - fare).toFixed(2);
  queue.push({
    trip_uuid: crypto.randomUUID(),
    card_code: rider.card_code,
    qr_signature: rider.qr_signature,
    vehicle_plate: vehicle.plate_number,
    scanned_at: new Date().toISOString()
  });
  storage.set("tap-roster", roster);
  setQueueCount();
  result.className = "scan-result good";
  result.textContent = `${rider.full_name} · -${money(fare)} · Bal ${money(rider.balance)}`;
  playBeep();
  if (navigator.vibrate) navigator.vibrate(100);
  return true;
}
function renderPass(rider, target) {
  target.innerHTML = `<article class="pass-card"><img alt="QR pass for ${escapeHtml(rider.full_name)}" src="/api/rider/${encodeURIComponent(rider.card_code)}/qr"><div><strong>${escapeHtml(rider.full_name)}</strong><p>${escapeHtml(rider.card_code)}</p><p>Balance: <b>${money(rider.balance)}</b></p><button class="button" onclick="window.print()">Print pass</button></div></article>`;
}
function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
}
async function loadVehicles() {
  vehicles = await request("/api/vehicles", {}, true);
  storage.set("tap-vehicles", vehicles);
  renderVehicleOptions();
}
function renderVehicleOptions() {
  const select = $("#vehicle-select");
  const current = select.value;
  select.innerHTML = '<option value="">Choose a vehicle</option>';
  vehicles.forEach((vehicle) => {
    const option = document.createElement("option");
    option.value = vehicle.plate_number;
    option.textContent = `${vehicle.plate_number} · ${vehicle.route_name} · ${money(vehicle.flat_fare)}`;
    select.append(option);
  });
  if (vehicles.some((vehicle) => vehicle.plate_number === current)) select.value = current;
}
async function loadAdmin() {
  const summary = await request("/api/admin/summary", {}, true);
  $("#stat-topups").textContent = money(summary.topups_today);
  $("#stat-fares").textContent = money(summary.fares_today);
  $("#stat-rides").textContent = summary.rides_today;
  $("#stat-riders").textContent = summary.active_riders;
  $("#vehicle-earnings").innerHTML = table(["Plate", "Route", "Rides", "Fares"], summary.earnings_per_vehicle.map((row) => [row.plate_number, row.route_name, row.rides, money(row.fares)]));
  $("#recent-trips").innerHTML = table(["Rider", "Card", "Vehicle", "Fare", "Scanned"], summary.recent_trips.map((row) => [row.full_name, row.card_code, row.vehicle_plate, money(row.fare), new Date(row.scanned_at).toLocaleString()]));
}
function table(headers, rows) {
  if (!rows.length) return '<p class="muted">No records yet.</p>';
  return `<table><thead><tr>${headers.map((value) => `<th>${escapeHtml(value)}</th>`).join("")}</tr></thead><tbody>${rows.map((row) => `<tr>${row.map((value) => `<td>${escapeHtml(value)}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

$("#save-key").addEventListener("click", async () => {
  const button = $("#save-key");
  const status = $("#operator-status");
  const key = $("#operator-key").value.trim();
  if (!key) {
    status.hidden = false;
    status.className = "notice error";
    status.textContent = "Enter your operator API key first.";
    return;
  }
  button.disabled = true;
  status.hidden = false;
  status.className = "notice";
  status.textContent = "Checking operator key…";
  sessionStorage.setItem("operatorKey", key);
  try {
    await loadVehicles();
    status.className = "notice success";
    status.textContent = "Operator key verified. Cashier, driver, and operator tools are ready.";
    $("#offline-info").textContent = "Operator access ready.";
  } catch (error) {
    status.className = "notice error";
    status.textContent = `Could not verify key: ${error.message}`;
  } finally {
    button.disabled = false;
  }
});
$("#operator-key").value = sessionStorage.getItem("operatorKey") || "";
$("#register-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const form = Object.fromEntries(new FormData(formElement));
  try {
    const rider = await request("/api/cashier/register", { method: "POST", body: JSON.stringify({ ...form, initial_load: form.initial_load || "0" }) }, true);
    renderPass(rider, $("#cashier-result"));
    formElement.reset();
  } catch (error) { showNotice($("#cashier-result"), error.message, "error"); }
});
$("#topup-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const form = Object.fromEntries(new FormData(formElement));
  try {
    const rider = await request("/api/cashier/topup", { method: "POST", body: JSON.stringify(form) }, true);
    renderPass(rider, $("#cashier-result"));
    formElement.reset();
  } catch (error) { showNotice($("#cashier-result"), error.message, "error"); }
});
$("#download-roster").addEventListener("click", async () => {
  try {
    if (!$("#vehicle-select").value) throw new Error("Choose a vehicle first.");
    const data = await request("/api/offline-sync/riders", {}, true);
    roster = data.riders;
    storage.set("tap-roster", roster);
    $("#offline-info").textContent = `Downloaded ${roster.length} riders at ${new Date(data.downloaded_at).toLocaleTimeString()}. Roster is saved on this device.`;
  } catch (error) { $("#offline-info").textContent = error.message; }
});
$("#sync-trips").addEventListener("click", async () => {
  if (!queue.length) { $("#offline-info").textContent = "There are no queued trips to sync."; return; }
  try {
    const batch = queue.slice(0, 500);
    const sentIds = new Set(batch.map((trip) => trip.trip_uuid));
    const result = await request("/api/offline-sync/trips", { method: "POST", body: JSON.stringify({ trips: batch }) }, true);
    queue = queue.filter((trip) => !sentIds.has(trip.trip_uuid));
    setQueueCount();
    const accepted = result.results.filter((item) => ["accepted", "duplicate"].includes(item.status)).length;
    const failed = result.results.filter((item) => !["accepted", "duplicate"].includes(item.status));
    $("#offline-info").textContent = `${accepted} trip(s) accepted or already synced; ${failed.length} rejected. ${failed.map((item) => item.status).join(", ")}`;
    if (failed.length) console.warn("Rejected trip sync results", failed);
    await loadAdmin();
  } catch (error) { $("#offline-info").textContent = `Sync failed; trips remain queued. ${error.message}`; }
});
$("#manual-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const code = new FormData(event.currentTarget).get("card_code").trim();
  const rider = roster.find((item) => item.card_code === code);
  if (!rider) {
    $("#driver-result").className = "scan-result bad";
    $("#driver-result").textContent = "Card code not in downloaded roster.";
    return;
  }
  recordScan({ card_code: rider.card_code, qr_signature: rider.qr_signature });
  event.currentTarget.reset();
});
$("#start-camera").addEventListener("click", async () => {
  if (!window.Html5Qrcode) { $("#offline-info").textContent = "QR scanner library did not load. Use manual fallback."; return; }
  if (!$("#vehicle-select").value) { $("#offline-info").textContent = "Choose a vehicle first."; return; }
  if (window.AudioContext) {
    audioContext = audioContext || new AudioContext();
    audioContext.resume().catch((error) => console.warn("Audio feedback unavailable", error));
  }
  if (!scanner) scanner = new Html5Qrcode("reader");
  try {
    await scanner.start({ facingMode: "environment" }, { fps: 12, qrbox: { width: 240, height: 240 } }, (text) => {
      try { recordScan(parsePass(text)); } catch (error) {
        $("#driver-result").className = "scan-result bad";
        $("#driver-result").textContent = error.message;
      }
    }, () => {});
    scannerRunning = true;
    $("#start-camera").hidden = true;
    $("#stop-camera").hidden = false;
  } catch (error) { $("#offline-info").textContent = `Camera unavailable: ${error.message}`; }
});
$("#stop-camera").addEventListener("click", async () => {
  if (scanner && scannerRunning) await scanner.stop();
  scannerRunning = false;
  $("#start-camera").hidden = false;
  $("#stop-camera").hidden = true;
});
$("#refresh-admin").addEventListener("click", async () => {
  try { await loadAdmin(); await loadVehicles(); } catch (error) { showNotice($("#vehicle-earnings"), error.message, "error"); }
});
$("#vehicle-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const form = Object.fromEntries(new FormData(formElement));
  try {
    await request("/api/admin/vehicles", { method: "POST", body: JSON.stringify(form) }, true);
    formElement.reset();
    await loadVehicles();
    await loadAdmin();
  } catch (error) { showNotice($("#vehicle-earnings"), error.message, "error"); }
});
$("#rider-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const code = new FormData(event.currentTarget).get("card_code").trim();
  try { renderPass(await request(`/api/rider/${encodeURIComponent(code)}`), $("#rider-result")); }
  catch (error) { showNotice($("#rider-result"), error.message, "error"); }
});
window.addEventListener("online", () => { $("#network-status").textContent = "Online"; $("#network-status").classList.remove("offline"); });
window.addEventListener("offline", () => { $("#network-status").textContent = "Offline"; $("#network-status").classList.add("offline"); });
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/static/sw.js").catch((error) => console.warn("Offline shell unavailable", error));
setQueueCount();
renderVehicleOptions();
if (navigator.onLine && sessionStorage.getItem("operatorKey")) loadVehicles().catch(() => {});
