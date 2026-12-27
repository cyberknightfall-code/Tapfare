const $ = (selector) => document.querySelector(selector);
const staffPortal = window.location.pathname === "/staff";
document.body.classList.toggle("staff-mode", staffPortal);
document.body.classList.toggle("rider-mode", !staffPortal);
const storage = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); }
};
const COOKIE_CONSENT_KEY = "tap-cookie-consent";
localStorage.removeItem("operatorKey");
const operatorKey = () => sessionStorage.getItem("operatorKey") || "";
const auth = () => ({ "X-Operator-Key": operatorKey() });
const money = (value) => `₱${Number(value).toFixed(2)}`;
// Route checkpoints for the Golden Valley northbound corridor (Davao City ->
// Panabo City -> Carmen -> Tagum City -> Mawab -> Nabunturan -> Montevista ->
// Compostela -> New Bataan). Labels taps with City / Barangay / Purok instead
// of raw coordinates. Mirrors PLACE_POINTS in app/main.py; the server
// re-resolves from lat/lng, so this only needs to be close enough when offline.
const PLACE_POINTS = [
  { city: "Davao City", barangay: "Barangay 76-A Bucana", purok: "Purok 1", lat: 7.0562, lng: 125.6014 },
  { city: "Panabo City", barangay: "Barangay Santo Nino", purok: "Purok 1", lat: 7.3087, lng: 125.6841 },
  { city: "Carmen", barangay: "Barangay Ising", purok: "Purok 4", lat: 7.3596, lng: 125.7069 },
  { city: "Tagum City", barangay: "Barangay Magugpo Poblacion", purok: "Purok 2", lat: 7.4475, lng: 125.8046 },
  { city: "Mawab", barangay: "Barangay Poblacion", purok: "Purok 1", lat: 7.5090, lng: 125.9226 },
  { city: "Nabunturan", barangay: "Barangay Poblacion", purok: "Purok 1", lat: 7.6078, lng: 125.9664 },
  { city: "Montevista", barangay: "Barangay San Jose", purok: "Purok 3", lat: 7.7019, lng: 125.9844 },
  { city: "Compostela", barangay: "Barangay Poblacion", purok: "Purok 2", lat: 7.6746, lng: 126.0853 },
  { city: "New Bataan", barangay: "Barangay Cabinuangan", purok: "Purok 1", lat: 7.5483, lng: 126.1379 }
];
const UNKNOWN_LOCATION = "Unknown City, Unknown Barangay, Unknown Purok";

function distanceKm(lat1, lng1, lat2, lng2) {
  const toRad = (value) => (value * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLng = toRad(lng2 - lng1);
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLng / 2) ** 2;
  return 6371.0088 * 2 * Math.asin(Math.min(1, Math.sqrt(a)));
}

function resolvePlace(lat, lng) {
  if (lat == null || lng == null || !PLACE_POINTS.length) {
    return { city: "Unknown City", barangay: "Unknown Barangay", purok: "Unknown Purok", location_name: UNKNOWN_LOCATION };
  }
  const nearest = PLACE_POINTS.reduce((best, point) =>
    distanceKm(lat, lng, point.lat, point.lng) < distanceKm(lat, lng, best.lat, best.lng) ? point : best
  );
  return { ...nearest, location_name: `${nearest.city}, ${nearest.barangay}, ${nearest.purok}` };
}

function locationArrow(origin, dest) {
  if (!origin && !dest) return "—";
  return `${origin || UNKNOWN_LOCATION} -> ${dest || UNKNOWN_LOCATION}`;
}
let audioContext = null;
let roster = storage.get("tap-roster", []);
let baseFare = storage.get("tap-base-fare", "");
let queue = storage.get("tap-trip-queue", []);
let tapQueue = storage.get("tap-event-queue", []);
let openTapRides = storage.get("tap-open-rides", {});
let vehicles = storage.get("tap-vehicles", []);
let lastScans = storage.get("tap-last-scans", {});
let activeBusId = localStorage.getItem("tap-bus-id") || "";
let activeBusTripId = localStorage.getItem("tap-active-trip-id") || "";
let latestGps = null;
let gpsWatchId = null;
let tapSyncRunning = false;
let legacySyncRunning = false;
let tripTransitioning = false;
let lastInvalidFeedback = 0;
let topupFingerprint = "";
let topupIdempotencyKey = "";
let inventoryOffset = 0;
let agents = [];
let operatorBranding = { operator_name: "Bus Operator", support_contact: "", app_mode: "sandbox" };
const INVENTORY_PAGE_SIZE = 20;
const RIDER_VIEWS = ["home", "card", "activity", "map", "profile"];
const RIDER_ACTIVITY_PAGE = 20;
let activeRiderView = new URLSearchParams(window.location.search).get("manage") === "delete-account" ? "profile" : "home";
let riderAccount = null;
let riderActivityEntries = [];
let riderActivityTotal = 0;

function showRiderView(name, options = {}) {
  const view = RIDER_VIEWS.includes(name) ? name : "home";
  activeRiderView = view;
  document.querySelectorAll("[data-rider-view]").forEach((section) => {
    section.hidden = section.dataset.riderView !== view;
  });
  document.querySelectorAll("#rider-bottom-nav [data-rider-tab]").forEach((tab) => {
    if (tab.dataset.riderTab === view) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  });
  document.querySelectorAll("[data-rider-view-link]").forEach((link) => {
    link.classList.toggle(
      "is-active",
      link.dataset.riderViewLink === view && !link.hasAttribute("data-open-claim")
    );
  });
  closeNotifications();
  if (options.openClaim) $("#claim-card-disclosure").open = true;
  if (view === "activity") void loadRiderActivity();
  if (view === "profile") renderRiderProfile();
  window.TapTransit?.setVisible(view === "map");
  if (!options.silent) window.scrollTo({ top: 0, behavior: "smooth" });
}

function activityLabel(kind) {
  return {
    load: "Top-up",
    fare: "Fare",
    refund: "Refund",
    transfer_out: "Transfer out",
    transfer_in: "Transfer in"
  }[kind] || kind;
}

function formatActivityTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function renderActivityList(target, entries, emptyMessage = "No activity yet.") {
  if (!entries.length) {
    target.innerHTML = `<p class="muted">${escapeHtml(emptyMessage)}</p>`;
    return;
  }
  target.innerHTML = `<ul class="activity-list">${entries.map((entry) => {
    const positive = Number(entry.amount) > 0;
    const note = entry.note ? ` · ${escapeHtml(entry.note)}` : "";
    const ref = entry.kind === "load" && entry.reference_id ? ` · Ref ${escapeHtml(entry.reference_id)}` : "";
    return `<li><span class="activity-icon ${positive ? "credit" : "debit"}" aria-hidden="true">${positive ? "+" : "−"}</span><div class="activity-copy"><b>${escapeHtml(activityLabel(entry.kind))}</b><small>${escapeHtml(formatCardNumber(entry.card_id))}${note}${ref}</small></div><div class="activity-meta"><b class="${positive ? "credit" : "debit"}">${positive ? "+" : ""}${money(entry.amount)}</b><small>${escapeHtml(formatActivityTime(entry.created_at))}</small></div></li>`;
  }).join("")}</ul>`;
}

function riderActivityPreview(cards) {
  return cards
    .flatMap((card) => card.recent_activity.map((entry) => ({ ...entry, card_id: card.card_number || card.card_id })))
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))
    .slice(0, 4);
}

function updateActivityMore() {
  $("#rider-activity-more").hidden = riderActivityEntries.length >= riderActivityTotal;
}

async function loadRiderActivity({ append = false } = {}) {
  const target = $("#rider-activity");
  const button = $("#rider-activity-more");
  const offset = append ? riderActivityEntries.length : 0;
  if (!append) target.innerHTML = '<p class="muted">Loading activity…</p>';
  button.disabled = true;
  try {
    const data = await request(`/api/cards/activity?limit=${RIDER_ACTIVITY_PAGE}&offset=${offset}`);
    riderActivityEntries = append ? riderActivityEntries.concat(data.entries) : data.entries;
    riderActivityTotal = data.total;
    renderActivityList(target, riderActivityEntries, "No activity yet. Top-ups and fares will appear here.");
    updateActivityMore();
  } catch (error) {
    target.innerHTML = `<p class="muted">Could not load activity: ${escapeHtml(error.message)}</p>`;
  } finally {
    button.disabled = false;
  }
}

function notificationsFor(cards) {
  const items = [];
  cards
    .filter((card) => card.status === "frozen")
    .forEach((card) => items.push({ title: `Card frozen · ${formatCardNumber(card.card_number || card.card_id)}`, note: "Scanning is paused until you unfreeze it.", at: null }));
  riderActivityPreview(cards).forEach((entry) => {
    const note = entry.note ? ` · ${entry.note}` : "";
    items.push({ title: activityLabel(entry.kind), note: `${entry.card_id} · ${money(entry.amount)}${note}`, at: entry.created_at });
  });
  return items;
}

function renderRiderNotifications() {
  const panel = $("#rider-notifications-panel");
  if (!riderAccount) {
    panel.innerHTML = '<p class="muted">Nothing to show yet.</p>';
    return;
  }
  const items = notificationsFor(riderAccount.cards).slice(0, 6);
  panel.innerHTML = items.length
    ? items.map((item) => `<div class="notification-item"><b>${escapeHtml(item.title)}</b><small>${escapeHtml(item.note)}</small>${item.at ? `<time>${escapeHtml(formatActivityTime(item.at))}</time>` : ""}</div>`).join("")
    : '<p class="muted">No notifications yet.</p>';
}

function notificationsNewest(cards) {
  return riderActivityPreview(cards).reduce((max, entry) => Math.max(max, new Date(entry.created_at).getTime() || 0), 0);
}

function updateNotificationsDot(cards) {
  const seen = Number(localStorage.getItem("tap-rider-notif-seen") || 0);
  const hasUnread = notificationsNewest(cards) > seen;
  const hasAlert = cards.some((card) => card.status === "frozen");
  $("#rider-notifications-dot").hidden = !(hasUnread || hasAlert);
}

function closeNotifications() {
  $("#rider-notifications-panel").hidden = true;
  $("#rider-notifications").setAttribute("aria-expanded", "false");
}

function renderRiderProfile() {
  if (!riderAccount) return;
  const { user, cards } = riderAccount;
  const activeCards = cards.filter((card) => card.status === "active");
  const totalBalance = activeCards.reduce((total, card) => total + Math.round(Number(card.balance) * 100), 0) / 100;
  const name = user.full_name || "";
  $("#rider-profile-name").textContent = name;
  $("#rider-profile-email").textContent = user.email;
  $("#rider-profile-initial").textContent = (name.trim().charAt(0) || "?").toUpperCase();
  $("#rider-profile-balance").textContent = money(totalBalance);
  $("#rider-profile-cards").textContent = activeCards.length;
  const hasPassword = user.has_password !== false;
  $("#rider-password-hint").textContent = hasPassword
    ? "Update the password you use to sign in."
    : "You signed in with Google. Set a password so you can also sign in with your email.";
  const currentField = $("#rider-current-password").closest(".rider-field");
  currentField.hidden = !hasPassword;
  $("#rider-current-password").required = hasPassword;
  $("#rider-delete-password-field").hidden = !hasPassword;
  $("#rider-delete-password").required = hasPassword;
  $("#rider-delete-code-fields").hidden = hasPassword;
  $("#rider-delete-code").required = !hasPassword;
}


function setRiderAuthMode(mode) {
  const registering = mode === "register";
  $("#rider-register-form").hidden = !registering;
  $("#rider-login-form").hidden = registering;
  $("#rider-register-tab").setAttribute("aria-selected", String(registering));
  $("#rider-login-tab").setAttribute("aria-selected", String(!registering));
  $("#rider-auth-footer-prompt").textContent = registering ? "Already have a wallet?" : "New to TAP Fare?";
  $("#rider-auth-footer-switch").textContent = registering ? "Sign in" : "Create an account";
  document.querySelectorAll("[data-password-toggle]").forEach((button) => {
    document.getElementById(button.dataset.passwordToggle).type = "password";
    button.setAttribute("aria-label", "Show password");
    button.setAttribute("aria-pressed", "false");
  });
}

function showNotice(target, message, type = "") {
  target.innerHTML = "";
  const node = document.createElement("div");
  node.className = `notice ${type}`;
  node.textContent = message;
  target.append(node);
}

const operatorName = () => operatorBranding.operator_name || "Bus Operator";
const sandboxBadgeMarkup = () => (operatorBranding.app_mode === "sandbox" ? '<span class="operator-sandbox-badge">SANDBOX DEMO</span>' : "");

// Receipt-style confirmation slip, branded with the operator as card/fund issuer.
function showReceipt(target, title, rows) {
  target.innerHTML = `<div class="receipt-slip"><div class="receipt-head"><b>${escapeHtml(title)}</b><span class="receipt-issuer">Issued by ${escapeHtml(operatorName())}${sandboxBadgeMarkup()}</span></div><dl class="receipt-rows">${rows.map(([label, value]) => `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`).join("")}</dl></div>`;
}

async function loadOperatorBranding() {
  try {
    const data = await request("/api/operator");
    if (data && data.operator_name) {
      operatorBranding = data;
      const farePolicy = $("#fare-policy-copy");
      if (farePolicy) {
        farePolicy.textContent = `Base fare ${money(data.base_fare)} covers up to ${Number(data.base_distance_km).toFixed(2)} km. Longer rides add ${money(data.per_km_rate)} per km, capped at ${money(data.max_fare)} per trip. If a tap location is unavailable, the base fare applies. The app does not show taxes or extra charges because none are configured here.`;
      }
    }
  } catch (error) {
    console.warn("Operator branding unavailable", error);
  }
  const sample = document.querySelector("#rider-cards .rider-sample-card");
  if (sample) {
    const host = document.createElement("div");
    host.innerHTML = sampleCardMarkup();
    sample.replaceWith(host.firstElementChild);
  }
}

async function request(url, options = {}, protectedRoute = false) {
  const headers = { ...(options.headers || {}) };
  if (options.body) headers["Content-Type"] = "application/json";
  if (protectedRoute) Object.assign(headers, auth());
  const response = await fetch(url, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function setQueueCount() {
  const pending = queue.length + tapQueue.length;
  const chip = $("#queue-count");
  chip.textContent = `${pending} pending sync`;
  chip.classList.toggle("has-pending", pending > 0);
  storage.set("tap-trip-queue", queue);
  storage.set("tap-event-queue", tapQueue);
}

function cleanCardUid(value) {
  return value.trim().replace(/[\s:.\-]/g, "").toUpperCase();
}

function cleanCardNumber(value) {
  const compact = String(value || "").replace(/[^0-9A-Za-z]/g, "").toUpperCase();
  return /^SC[0-9A-F]{8}$/.test(compact) ? `${compact.slice(0, 2)}-${compact.slice(2, 6)}-${compact.slice(6)}` : compact;
}

function formatCardNumber(value) {
  const id = cleanCardNumber(value);
  return /^SC-[0-9A-F]{4}-[0-9A-F]{4}$/.test(id) ? id : String(value == null ? "" : value).trim();
}

function formatClaimCode(value) {
  const digits = String(value || "").replace(/\D/g, "");
  return /^\d{6}$/.test(digits) ? `${digits.slice(0, 3)} ${digits.slice(3)}` : String(value || "").trim();
}

const CARD_CHIP_LABEL = "MF3D43 (DESFire EV3)";
const ICON_BUS = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 17V6.5A2.5 2.5 0 0 1 6.5 4h11A2.5 2.5 0 0 1 20 6.5V17"></path><path d="M3 17h18"></path><path d="M7.5 8h9"></path><path d="M7.5 17v2.5M16.5 17v2.5"></path><circle cx="8" cy="13" r="1"></circle><circle cx="16" cy="13" r="1"></circle></svg>';
const ICON_NFC = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 1.42a16 16 0 0 1 0 21.16"></path><path d="M11.45 5a11 11 0 0 1 0 14.08"></path><path d="M7.89 8.53a6 6 0 0 1 0 6.95"></path></svg>';

function cardFrontMarkup(cardNumber) {
  return `<div class="tapcard-front"><span class="tapcard-trace" aria-hidden="true"></span><div class="tapcard-face"><div class="tapcard-head"><span class="tapcard-brand">${ICON_BUS}<b>TAP FARE</b></span><span class="tapcard-nfc">${ICON_NFC}</span></div><p class="tapcard-sub">MIFARE DESFire EV3 · 13.56 MHz · AES-128</p><div class="tapcard-foot"><span class="tapcard-id">${escapeHtml(formatCardNumber(cardNumber))}</span><span class="tapcard-country">PHILIPPINES</span></div></div></div>`;
}

function cardBackMarkup(cardNumber, claimCode) {
  const claim = claimCode ? `<div class="tapcard-field"><span>CLAIM CODE:</span><b>${escapeHtml(formatClaimCode(claimCode))}</b></div>` : "";
  return `<div class="tapcard-back"><span class="tapcard-backstripe" aria-hidden="true"></span><div class="tapcard-backbody"><p class="tapcard-backtitle">Tap on boarding and tap off when leaving the bus.<br>Link in the TAP FARE app using Card ID and Claim Code.</p><div class="tapcard-issuer"><span>Issued by</span> <b>${escapeHtml(operatorName())}</b>${sandboxBadgeMarkup()}</div><div class="tapcard-fields"><div class="tapcard-field"><span>CARD ID:</span><b>${escapeHtml(formatCardNumber(cardNumber))}</b></div><div class="tapcard-field"><span>CHIP:</span><b>${CARD_CHIP_LABEL}</b></div>${claim}</div><p class="tapcard-backfoot">Contactless NFC smartcard only · Account-based transit pass</p></div></div>`;
}

function playTones(frequencies) {
  if (!audioContext || audioContext.state !== "running") return;
  frequencies.forEach((frequency, index) => {
    const oscillator = audioContext.createOscillator();
    const gain = audioContext.createGain();
    const startAt = audioContext.currentTime + index * 0.16;
    oscillator.frequency.value = frequency;
    gain.gain.value = 0.12;
    oscillator.connect(gain);
    gain.connect(audioContext.destination);
    oscillator.start(startAt);
    oscillator.stop(startAt + 0.12);
  });
}

function showScanFeedback(type, title, meta = "", note = "") {
  const result = $("#driver-result");
  result.className = `driver-tap ${type}`;
  const icon = type === "tap-on" || type === "tap-off" ? "✓" : type === "tap-invalid" ? "!" : "•";
  result.innerHTML = `
    <span class="driver-tap-icon" aria-hidden="true">${icon}</span>
    <div class="driver-tap-copy">
      <b>${escapeHtml(title)}</b>
      ${meta ? `<small>${escapeHtml(meta)}</small>` : ""}
      ${note ? `<small>${escapeHtml(note)}</small>` : ""}
    </div>`;
}

function invalidateScan(message) {
  showScanFeedback("tap-invalid", message);
  const now = Date.now();
  if (now - lastInvalidFeedback > 800) {
    playTones([220]);
    if (navigator.vibrate) navigator.vibrate([120, 60, 120]);
    lastInvalidFeedback = now;
  }
}

function rideKey(busId, tripId, cardId) {
  return `${busId}|${tripId}|${cardId}`;
}

function updateLocalRide(event, isOpen) {
  const key = rideKey(event.bus_id, event.trip_id, event.card_id);
  if (isOpen) openTapRides[key] = true;
  else delete openTapRides[key];
  storage.set("tap-open-rides", openTapRides);
}

function updateActiveTripLabel() {
  const vehicle = vehicles.find((item) => item.plate_number === activeBusId);
  $("#driver-route-title").textContent = activeBusId
    ? `${activeBusId}${vehicle ? ` · ${vehicle.route_name}` : ""}`
    : "Select a bus to start";
  $("#end-trip").disabled = !activeBusId || tripTransitioning;
}

function recordScan(pass) {
  if (tripTransitioning) return false;
  const cardUid = cleanCardUid(pass.card_uid || "");
  const secureToken = (pass.secure_token || "").trim();
  const card = roster.find((item) => cleanCardUid(item.card_uid || "") === cardUid);
  if (!cardUid || !secureToken || !card) {
    invalidateScan("INVALID CARD · not in the downloaded active-card list.");
    return false;
  }
  if (!activeBusId || !activeBusTripId) {
    invalidateScan("Select a bus before scanning.");
    return false;
  }
  const now = Date.now();
  if (now - (lastScans[cardUid] || 0) < 10000) {
    showScanFeedback("tap-invalid", "Please wait 10 seconds before scanning this card again.");
    return false;
  }
  lastScans[cardUid] = now;
  storage.set("tap-last-scans", lastScans);
  const place = resolvePlace(latestGps ? latestGps.lat : null, latestGps ? latestGps.lng : null);
  const event = {
    event_id: crypto.randomUUID(),
    card_uid: cardUid,
    secure_token: secureToken,
    bus_id: activeBusId,
    trip_id: activeBusTripId,
    lat: latestGps ? latestGps.lat : null,
    lng: latestGps ? latestGps.lng : null,
    city: place.city,
    barangay: place.barangay,
    purok: place.purok,
    scanned_at: new Date().toISOString()
  };
  const isTapOn = !openTapRides[rideKey(activeBusId, activeBusTripId, cardUid)];
  event.previous_open = !isTapOn;
  event.client_action = isTapOn ? "tap_on" : "tap_off";
  updateLocalRide(event, isTapOn);
  tapQueue.push(event);
  setQueueCount();
  showScanFeedback(
    isTapOn ? "tap-on" : "tap-off",
    isTapOn ? `TAP ON${baseFare ? ` · ${money(baseFare)} Base` : ""}` : "TAP OFF · syncing…",
    `Card: ${cardUid} · ${place.location_name}`,
    isTapOn ? "Beep · Boarded" : "Beep · Alighting"
  );
  playTones(isTapOn ? [880] : [660, 990]);
  if (navigator.vibrate) navigator.vibrate(isTapOn ? 70 : [70, 60, 70]);
  void flushTapEvents();
  return true;
}

// The door reader keeps no manual-entry form, so the external DESFire reader /
// native bridge feeds verified taps in through this entry point.
window.recordScan = recordScan;

async function flushTapEvents() {
  if (!tapQueue.length) return true;
  if (tapSyncRunning || !navigator.onLine || !operatorKey()) return false;
  tapSyncRunning = true;
  try {
    const batch = tapQueue.slice(0, 500);
    const events = batch.map(({ client_action, previous_open, ...event }) => event);
    const response = await request("/taps/sync", {
      method: "POST",
      body: JSON.stringify({ events })
    }, true);
    const originalById = new Map(batch.map((event) => [event.event_id, event]));
    const resolved = new Set();
    const resultingStates = new Map();
    for (const result of response.results) {
      const event = originalById.get(result.event_id);
      if (!event) continue;
      const key = rideKey(event.bus_id, event.trip_id, event.card_uid);
      if (!resultingStates.has(key)) resultingStates.set(key, event.previous_open);
      if (["accepted", "duplicate", "invalid_pass", "inactive_card", "event_id_conflict"].includes(result.status)) {
        resolved.add(result.event_id);
      }
      if (result.status === "accepted" && result.action) {
        resultingStates.set(key, result.action === "tap_on");
      } else if (result.status === "duplicate") {
        resultingStates.set(key, event.client_action === "tap_on");
      }
      if (result.status === "accepted" && result.action === "tap_off") {
        const warning = result.low_balance ? " · LOW BALANCE / CARD BLOCKED" : "";
        showScanFeedback(
          "tap-off",
          `TAP OFF · ${money(result.fare_amount)} fare`,
          `${locationArrow(result.origin_location, result.dest_location)} · Balance ${money(result.balance)}${warning}`,
          "Beep · Alighted"
        );
      } else if (["invalid_pass", "inactive_card", "event_id_conflict"].includes(result.status)) {
        invalidateScan(`Tap not accepted: ${result.status.replaceAll("_", " ")}.`);
      }
    }
    resultingStates.forEach((isOpen, key) => {
      if (isOpen) openTapRides[key] = true;
      else delete openTapRides[key];
    });
    storage.set("tap-open-rides", openTapRides);
    tapQueue = tapQueue.filter((event) => !resolved.has(event.event_id));
    setQueueCount();
    $("#offline-info").textContent = tapQueue.length
      ? `${tapQueue.length} tap event(s) still waiting to sync.`
      : "Tap events are synced.";
    return tapQueue.length === 0;
  } catch (error) {
    $("#offline-info").textContent = `Tap sync pending; events remain saved on this device. ${error.message}`;
    return false;
  } finally {
    tapSyncRunning = false;
  }
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
}

function renderIssuedCard(card, target, includeClaimCode = false) {
  const cardNumber = formatCardNumber(card.card_number) || card.card_id;
  const secureToken = card.secure_token
    ? `<div class="card-secret"><span class="card-secret-label">Secure token · write to the DESFire card</span><code>${escapeHtml(card.secure_token)}</code></div>`
    : "";
  const uidLine = card.card_uid
    ? `<p class="card-meta">DESFire UID <code>${escapeHtml(card.card_uid)}</code></p>`
    : "";
  const claimCode = includeClaimCode && card.claim_code
    ? `<div class="claim-code"><span class="claim-code-label">Separate 6-digit claim code</span><b class="claim-code-value">${escapeHtml(card.claim_code)}</b><button class="button secondary" type="button" data-print-claim-slip="${escapeHtml(cardNumber)}" data-claim-code="${escapeHtml(card.claim_code)}">Print claim slip</button><p>Give this one-time code to the rider separately from the card.</p></div>`
    : "";
  target.innerHTML = `<article class="pass-card"><div class="issued-card-visual tapcard-set">${cardFrontMarkup(cardNumber)}${cardBackMarkup(cardNumber, includeClaimCode ? card.claim_code : "")}</div><div class="pass-card-body"><span class="card-secret-label">Card ID</span><code class="card-uid">${escapeHtml(cardNumber)}</code>${uidLine}<p>Balance: <b>${money(card.balance)}</b></p>${secureToken}<button class="button" type="button" data-print-card>Print card details</button>${claimCode}</div></article>`;
  if (includeClaimCode) target.querySelector(".claim-code")?.scrollIntoView({ behavior: "smooth", block: "center" });
}

function claimSlipMarkup(cardNumber, claimCode) {
  return `<article class="batch-card claim-batch-slip"><span class="claim-batch-stripe" aria-hidden="true"></span><div class="claim-batch-body"><span class="claim-batch-tag">TAP FARE · CLAIM CODE</span><div class="claim-batch-issuer">Issued by <b>${escapeHtml(operatorName())}</b>${sandboxBadgeMarkup()}</div><div class="claim-batch-id">CARD ID: <b>${escapeHtml(formatCardNumber(cardNumber))}</b></div><b class="claim-batch-code">${escapeHtml(formatClaimCode(claimCode))}</b><small>Give this code separately with the matching card.</small></div></article>`;
}

async function printClaimSlip(cardId, claimCode) {
  const sheet = document.createElement("section");
  sheet.className = "batch-print-sheet";
  sheet.innerHTML = claimSlipMarkup(cardId, claimCode);
  document.body.appendChild(sheet);
  try {
    await printBatchSheet(sheet);
  } finally {
    sheet.remove();
  }
}

function renderIssuedCardBatch(cards, target) {
  const cardSheets = cards.map((card) => {
    const number = formatCardNumber(card.card_number) || card.card_uid;
    return `<article class="batch-card"><div class="tapcard-set">${cardFrontMarkup(number)}${cardBackMarkup(number, card.claim_code)}</div><div class="batch-card-operator"><span>DESFire UID</span><code>${escapeHtml(card.card_uid)}</code><span>Secure token · write to the card</span><code>${escapeHtml(card.secure_token)}</code></div></article>`;
  }).join("");
  const claimSlips = cards.map((card) => claimSlipMarkup(card.card_number || card.card_uid, card.claim_code)).join("");
  target.innerHTML = `<div class="batch-result-heading"><div><h3>${cards.length} cards ready for store stock</h3><p class="muted">Print the card details and claim-code slips as separate sheets. Match them by card ID. Secure tokens and claim codes are shown once—print them now; reset a code if its slip is lost.</p></div><div class="batch-print-actions"><button class="button" type="button" data-batch-print="cards">Print card details</button><button class="button secondary" type="button" data-batch-print="codes">Print claim slips</button></div></div><div id="batch-print-status" class="result" aria-live="polite"></div><section id="batch-cards-sheet" class="batch-print-sheet"><h3>Card details · write each secure token to its card</h3>${cardSheets}</section><section id="batch-codes-sheet" class="batch-print-sheet"><h3>Claim codes · give each code separately</h3>${claimSlips}</section>`;
}

function printCard(card) {
  card.classList.add("print-target");
  document.body.classList.add("printing-card");
  window.addEventListener("afterprint", () => {
    card.classList.remove("print-target");
    document.body.classList.remove("printing-card");
  }, { once: true });
  window.print();
}

function printBatchSheet(sheet) {
  printCard(sheet);
}

function setStaffAccess(enabled) {
  const visible = staffPortal && enabled;
  $("#staff-tools").hidden = !visible;
  $("#staff-nav").hidden = true;
  $("#staff-access").hidden = !staffPortal || enabled;
  if (visible) {
    showStaffSection(window.location.hash.slice(1) || "admin");
    startGpsTracking();
    void loadAgents();
  }
}

function renderAgentOptions() {
  const floatSelect = $("#agent-float-agent");
  const pinSelect = $("#agent-pin-agent");
  const active = agents.filter((agent) => agent.is_active);
  const previousFloat = floatSelect.value;
  const previousPin = pinSelect.value;
  floatSelect.innerHTML = '<option value="">New store…</option>';
  pinSelect.innerHTML = active.length ? "" : '<option value="">No store agents yet</option>';
  active.forEach((agent) => {
    const label = `${agent.store_name} · ${agent.agent_id}`;
    const floatOption = document.createElement("option");
    floatOption.value = agent.agent_id;
    floatOption.textContent = label;
    floatSelect.append(floatOption);
    const pinOption = document.createElement("option");
    pinOption.value = agent.agent_id;
    pinOption.textContent = label;
    pinSelect.append(pinOption);
  });
  if (active.some((agent) => agent.agent_id === previousFloat)) floatSelect.value = previousFloat;
  if (active.some((agent) => agent.agent_id === previousPin)) pinSelect.value = previousPin;
}

function renderFloatEstimate() {
  const form = $("#agent-float-form");
  const estimate = $("#agent-float-estimate");
  if (!form || !estimate) return;
  const amount = Number(form.elements.face_value.value);
  if (!Number.isFinite(amount) || amount <= 0) {
    estimate.textContent = "Enter a float amount to see the amount due before recording the purchase.";
    return;
  }
  const selectedAgent = agents.find((agent) => agent.agent_id === form.elements.agent_id.value);
  const discountRate = selectedAgent ? Number(selectedAgent.discount_rate) : Number(form.elements.discount_rate.value || 0);
  if (!Number.isFinite(discountRate) || discountRate < 0 || discountRate > 1) {
    estimate.textContent = "Choose a valid discount rate to calculate the amount due.";
    return;
  }
  const discount = Math.round(amount * 100 * discountRate) / 100;
  estimate.textContent = `Store float: ${money(amount)} · discount: ${money(discount)} · amount due: ${money(amount - discount)}. No taxes or extra fees are added by this app.`;
}

async function loadAgents() {
  try {
    agents = await request("/agents", {}, true);
  } catch {
    agents = [];
  }
  renderAgentOptions();
  renderFloatEstimate();
}

async function submitAgentFloat(formElement) {
  const result = $("#agent-float-result");
  const fields = Object.fromEntries(new FormData(formElement));
  const button = formElement.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    let agentId = (fields.agent_id || "").trim();
    if (!agentId) {
      if (!fields.store_name.trim() || !fields.location_name.trim()) {
        throw new Error("Enter a store name and location to register a new store.");
      }
      if ((fields.pin || "").length < 4) {
        throw new Error("Set a PIN of at least 4 characters for the new store.");
      }
      const created = await request("/agents", {
        method: "POST",
        body: JSON.stringify({
          agent_id: `STORE-${crypto.randomUUID().slice(0, 8).toUpperCase()}`,
          store_name: fields.store_name.trim(),
          location_name: fields.location_name.trim(),
          discount_rate: fields.discount_rate || "0.0200",
          pin: fields.pin
        })
      }, true);
      agentId = created.agent_id;
    }
    const data = await request("/agents/float", {
      method: "POST",
      body: JSON.stringify({ reference_id: `FLOAT-${crypto.randomUUID().slice(0, 8).toUpperCase()}`, agent_id: agentId, face_value: fields.face_value })
    }, true);
    showNotice(result, `Float ${money(data.face_value)} added · paid ${money(data.amount_paid)} · store profit ${money(data.store_profit)} · quota now ${money(data.load_quota)}.`);
    formElement.reset();
    await loadAgents();
  } catch (error) {
    showNotice(result, error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function submitAgentPin(formElement) {
  const result = $("#agent-pin-result");
  const fields = Object.fromEntries(new FormData(formElement));
  const button = formElement.querySelector("button[type=submit]");
  if (!fields.agent_id) {
    showNotice(result, "Choose a store agent first.", "error");
    return;
  }
  button.disabled = true;
  try {
    await request(`/agents/${encodeURIComponent(fields.agent_id)}/pin`, {
      method: "POST",
      body: JSON.stringify({ pin: fields.pin })
    }, true);
    showNotice(result, "PIN updated. The store can sign in with the new PIN.");
    formElement.reset();
  } catch (error) {
    showNotice(result, error.message, "error");
  } finally {
    button.disabled = false;
  }
}


function showStaffSection(sectionId) {
  const validSections = ["cashier", "driver", "admin"];
  const activeSection = validSections.includes(sectionId) ? sectionId : "admin";
  if (activeSection !== "driver") void window.TapTransit?.stopSharing();
  validSections.forEach((id) => {
    const section = document.getElementById(id);
    if (section) section.classList.toggle("staff-section-hidden", id !== activeSection);
  });
  document.querySelectorAll("[data-staff-section]").forEach((button) => {
    button.classList.toggle("active", button.dataset.staffSection === activeSection);
  });
}

document.querySelectorAll("[data-staff-section]").forEach((button) => {
  button.addEventListener("click", () => {
    const sectionId = button.dataset.staffSection;
    showStaffSection(sectionId);
    window.history.replaceState(null, "", `#${sectionId}`);
  });
});

window.addEventListener("hashchange", () => {
  if (!$("#staff-tools").hidden) showStaffSection(window.location.hash.slice(1));
});

async function loadVehicles() {
  vehicles = await request("/api/vehicles", {}, true);
  storage.set("tap-vehicles", vehicles);
  renderVehicleOptions();
  window.TapTransit?.refreshRoutes();
}

function renderVehicleOptions() {
  const select = $("#vehicle-select");
  const current = localStorage.getItem("tap-bus-id") || select.value;
  select.innerHTML = '<option value="">Choose a vehicle</option>';
  vehicles.forEach((vehicle) => {
    const option = document.createElement("option");
    option.value = vehicle.plate_number;
    option.textContent = `${vehicle.plate_number} · ${vehicle.route_name}`;
    select.append(option);
  });
  if (vehicles.some((vehicle) => vehicle.plate_number === current)) {
    select.value = current;
    activeBusId = current;
    localStorage.setItem("tap-bus-id", current);
    if (!activeBusTripId) {
      activeBusTripId = crypto.randomUUID();
      localStorage.setItem("tap-active-trip-id", activeBusTripId);
    }
  } else if (vehicles.length || !current) {
    select.value = "";
    activeBusId = "";
    localStorage.removeItem("tap-bus-id");
  } else {
    select.value = "";
    activeBusId = current;
  }
  if (activeBusId && !activeBusTripId) {
    activeBusTripId = crypto.randomUUID();
    localStorage.setItem("tap-active-trip-id", activeBusTripId);
  }
  updateActiveTripLabel();
}

function startGpsTracking() {
  const status = $("#gps-status");
  status.classList.remove("is-locked");
  if (!navigator.geolocation) {
    status.textContent = "GPS not available";
    return;
  }
  if (gpsWatchId !== null) return;
  status.textContent = "Locating…";
  gpsWatchId = navigator.geolocation.watchPosition(
    (position) => {
      latestGps = { lat: position.coords.latitude, lng: position.coords.longitude };
      status.classList.add("is-locked");
      status.textContent = `GPS Locked · ${Math.round(position.coords.accuracy)} m`;
    },
    () => {
      status.classList.remove("is-locked");
      status.textContent = "GPS unavailable";
      latestGps = null;
    },
    { enableHighAccuracy: true, maximumAge: 10000 }
  );
}

async function finishActiveTrip(nextBusId = activeBusId) {
  if (tripTransitioning) return;
  if (!activeBusId) {
    if (nextBusId) {
      activeBusId = nextBusId;
      activeBusTripId = crypto.randomUUID();
      localStorage.setItem("tap-bus-id", activeBusId);
      localStorage.setItem("tap-active-trip-id", activeBusTripId);
      updateActiveTripLabel();
    }
    return;
  }
  if (!activeBusTripId) throw new Error("The active bus trip is not initialized.");
  tripTransitioning = true;
  const endButton = $("#end-trip");
  endButton.disabled = true;
  try {
    await flushTapEvents();
    if (tapQueue.some((event) => event.bus_id === activeBusId && event.trip_id === activeBusTripId)) {
      throw new Error("Pending tap events must sync before ending this trip.");
    }
    const endedBusId = activeBusId;
    const endedTripId = activeBusTripId;
    const result = await request("/trips/close", {
      method: "POST",
      body: JSON.stringify({ bus_id: endedBusId, trip_id: endedTripId })
    }, true);
    await window.TapTransit?.stopSharing();
    const prefix = `${endedBusId}|${endedTripId}|`;
    Object.keys(openTapRides).forEach((key) => {
      if (key.startsWith(prefix)) delete openTapRides[key];
    });
    storage.set("tap-open-rides", openTapRides);
    activeBusId = nextBusId || endedBusId;
    activeBusTripId = crypto.randomUUID();
    localStorage.setItem("tap-bus-id", activeBusId);
    localStorage.setItem("tap-active-trip-id", activeBusTripId);
    updateActiveTripLabel();
    $("#offline-info").textContent = `Trip ended. ${result.missed_tap_off_count} missed tap-off(s) charged ${money(result.fare_amount)} each. A new trip is ready.`;
  } finally {
    tripTransitioning = false;
    endButton.disabled = false;
  }
}

async function loadAdmin() {
  const summary = await request("/api/admin/summary", {}, true);
  $("#stat-topups").textContent = money(summary.topups_today);
  $("#stat-fares").textContent = money(summary.fares_today);
  $("#stat-rides").textContent = summary.rides_today;
  $("#stat-cards").textContent = summary.active_cards;
  const reportDate = new Date(`${summary.date_utc}T00:00:00Z`);
  $("#admin-date").textContent = `Today · ${reportDate.toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" })} UTC`;
  const routeEarnings = summary.earnings_per_vehicle;
  const maxFare = Math.max(0, ...routeEarnings.map((row) => Number(row.fares)));
  $("#vehicle-earnings-chart").innerHTML = routeEarnings.length
    ? routeEarnings.map((row) => {
      const fare = Number(row.fares);
      const width = maxFare > 0 ? Math.round((fare / maxFare) * 100) : 0;
      const rides = Number(row.rides);
      return `<div class="route-performance-row">
        <div class="route-performance-name"><strong>${escapeHtml(row.plate_number)}</strong><span>${escapeHtml(row.route_name)} · ${rides} ride${rides === 1 ? "" : "s"}</span></div>
        <div class="route-performance-bar" role="img" aria-label="${escapeHtml(row.plate_number)} fares: ${money(fare)}"><span style="width:${width}%"></span></div>
        <strong class="route-performance-total">${money(fare)}</strong>
      </div>`;
    }).join("")
    : '<p class="muted">Add a vehicle to see route performance here.</p>';
  $("#vehicle-earnings").innerHTML = table(["Plate", "Route", "Rides", "Fares"], summary.earnings_per_vehicle.map((row) => [row.plate_number, row.route_name, row.rides, money(row.fares)]));
  $("#recent-trips").innerHTML = table(["Rider", "Card", "Vehicle", "Trip", "Fare", "Scanned"], summary.recent_trips.map((row) => [row.full_name, formatCardNumber(row.card_id), row.vehicle_plate, locationArrow(row.origin_location, row.dest_location), money(row.fare), new Date(row.scanned_at).toLocaleString()]));
}

function table(headers, rows) {
  if (!rows.length) return '<p class="muted">No records yet.</p>';
  return `<table><thead><tr>${headers.map((value) => `<th>${escapeHtml(value)}</th>`).join("")}</tr></thead><tbody>${rows.map((row) => `<tr>${row.map((value) => `<td>${escapeHtml(value)}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

function renderCardInventory(data) {
  const target = $("#inventory-results");
  if (!data.cards.length) {
    target.innerHTML = '<p class="muted">No cards match this inventory filter.</p>';
  } else {
    const rows = data.cards.map((card) => {
      const inStock = card.status === "active" && !card.owner_name;
      const status = inStock ? "In stock" : card.status;
      const numberLabel = formatCardNumber(card.card_number) || card.card_id;
      const codeAction = inStock
        ? `<button class="button secondary" type="button" data-inventory-reset="${escapeHtml(card.card_id)}" data-code-ready="${card.claim_code_ready}">${card.claim_code_ready ? "Reset code" : "Issue code"}</button>`
        : "";
      const printAction = card.status === "active"
        ? `<button class="button secondary" type="button" data-inventory-print="${escapeHtml(card.card_id)}" data-card-number="${escapeHtml(card.card_number || "")}" data-balance="${escapeHtml(card.balance)}">View card</button>`
        : "";
      return `<tr><td><strong>${escapeHtml(numberLabel)}</strong><br><small class="muted">${escapeHtml(card.card_id)}</small></td><td><span class="pill inventory-state">${escapeHtml(status)}</span></td><td>${escapeHtml(card.owner_name || "—")}</td><td>${money(card.balance)}</td><td>${escapeHtml(new Date(card.created_at).toLocaleDateString())}</td><td><div class="inventory-row-actions">${printAction}${codeAction}</div></td></tr>`;
    });
    target.innerHTML = `<table><thead><tr><th>Card ID</th><th>Status</th><th>Rider</th><th>Balance</th><th>Created</th><th>Actions</th></tr></thead><tbody>${rows.join("")}</tbody></table>`;
  }
  const first = data.total === 0 ? 0 : data.offset + 1;
  const last = Math.min(data.offset + data.cards.length, data.total);
  $("#inventory-page").textContent = `Showing ${first}–${last} of ${data.total} cards`;
  $("#inventory-previous").disabled = data.offset === 0;
  $("#inventory-next").disabled = data.offset + data.cards.length >= data.total;
}

async function loadCardInventory(offset = inventoryOffset) {
  const params = new URLSearchParams({
    status: $("#inventory-filter-form [name=status]").value,
    search: $("#inventory-filter-form [name=search]").value.trim(),
    limit: String(INVENTORY_PAGE_SIZE),
    offset: String(offset),
  });
  const data = await request(`/api/operator/cards?${params}`, {}, true);
  inventoryOffset = data.offset;
  renderCardInventory(data);
  $("#inventory-status").innerHTML = "";
}

async function restoreStaffAccess() {
  const key = operatorKey();
  if (!key) return;
  $("#staff-key").value = key;
  try {
    await loadVehicles();
    await loadAdmin();
    setStaffAccess(true);
    try {
      await loadCardInventory(0);
    } catch (error) {
      showNotice($("#inventory-status"), `Could not load card inventory: ${error.message}`, "error");
    }
  } catch (error) {
    if (!navigator.onLine && vehicles.length && roster.length) {
      renderVehicleOptions();
      setStaffAccess(true);
      $("#offline-info").textContent = "Offline mode: using the saved bus list and active-card roster. Taps will sync when connection returns.";
      return;
    }
    localStorage.removeItem("operatorKey");
    sessionStorage.removeItem("operatorKey");
    const status = $("#operator-status");
    status.hidden = false;
    status.className = "notice error";
    status.textContent = `Could not restore staff access: ${error.message}`;
  }
}

const ICON_FREEZE = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v18M4.5 7.5l15 9M19.5 7.5l-15 9"></path></svg>';
const ICON_REISSUE = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-1 4"></path><path d="M20 5v6h-6"></path></svg>';

function sampleCardMarkup() {
  const sampleId = "SC-2C5B-GDC4";
  return `<div class="rider-sample-card">
    <div class="rider-flip" role="button" tabindex="0" aria-pressed="false" aria-label="Sample TAP FARE card. Activate to see the back." data-flip-card>
      <div class="rider-flip-inner">
        <div class="rider-flip-face rider-flip-front">${cardFrontMarkup(sampleId)}</div>
        <div class="rider-flip-face rider-flip-back">${cardBackMarkup(sampleId, "482910")}</div>
      </div>
    </div>
    <div class="rider-sample-copy">
      <b>Sample TAP FARE card</b>
      <small>Get your own card at the TAP FARE store or cashier booth. Then enter the <b>Card ID</b> printed on it and the separate <b>6-digit claim code</b> below to link it to your wallet. Tap the sample card to see the back.</small>
    </div>
  </div>`;
}

function renderRiderCards(cards) {
  const target = $("#rider-cards");
  if (!cards.length) {
    target.innerHTML = sampleCardMarkup();
    return;
  }
  target.innerHTML = cards.map((card) => {
    const numberLabel = formatCardNumber(card.card_number) || card.card_id;
    const numberMarkup = numberLabel.split("-").map(escapeHtml).join("<wbr>-");
    const visual = card.status === "active"
      ? `<div class="rider-card-visual">${cardFrontMarkup(numberLabel)}</div>`
      : `<div class="rider-card-visual is-inactive"><div class="card-state">${escapeHtml(card.status)}</div></div>`;
    const activity = card.recent_activity.length
      ? `<ul>${card.recent_activity.map((entry) => `<li><span>${escapeHtml(entry.kind)} · ${escapeHtml(entry.note || "")}</span><b>${Number(entry.amount) > 0 ? "+" : ""}${money(entry.amount)}</b></li>`).join("")}</ul>`
      : '<p class="muted">No activity yet.</p>';
    const cardActions = card.status === "replaced"
      ? ""
      : `<button class="button secondary" type="button" data-card-action="freeze" data-card-id="${escapeHtml(card.card_id)}">${ICON_FREEZE}${card.status === "frozen" ? "Unfreeze" : "Freeze"}</button><button class="button secondary" type="button" data-card-action="reissue" data-card-id="${escapeHtml(card.card_id)}">${ICON_REISSUE}Reissue</button>`;
    return `<article class="rider-card">${visual}<div class="rider-card-info"><div class="rider-card-title"><div><span class="card-label">TAP FARE CARD</span><h3>${numberMarkup}</h3></div><span class="pill">${escapeHtml(card.status)}</span></div><div class="card-balance"><span>Balance</span><strong>${money(card.balance)}</strong></div><div class="card-actions">${cardActions}</div><h4>Recent activity</h4>${activity}</div></article>`;
  }).join("");
}

async function refreshRiderAccount() {
  const data = await request("/api/cards/mine");
  const activeCards = data.cards.filter((card) => card.status === "active");
  const totalBalance = activeCards.reduce((total, card) => total + Math.round(Number(card.balance) * 100), 0) / 100;
  riderAccount = data;
  $("#public-hero").hidden = true;
  $("#rider-auth").hidden = true;
  $("#rider-account").hidden = false;
  $("#rider-account-name").textContent = data.user.full_name;
  $("#rider-account-email").textContent = data.user.email;
  $("#rider-total-balance").textContent = money(totalBalance);
  $("#rider-card-count").textContent = `Across ${activeCards.length} active card${activeCards.length === 1 ? "" : "s"}`;
  $("#claim-card-disclosure").open = data.cards.length === 0;
  $("#rider-home-empty").hidden = data.cards.length > 0;
  renderRiderCards(data.cards);
  renderActivityList($("#rider-recent-activity"), riderActivityPreview(data.cards));
  renderRiderNotifications();
  updateNotificationsDot(data.cards);
  showRiderView(activeRiderView, { silent: true });
  return data;
}

async function restoreRiderAccount() {
  try {
    const session = await request("/api/auth/session");
    $("#rider-session-loading").hidden = true;
    if (!session.authenticated) {
      $("#rider-auth").hidden = false;
      return;
    }
    await refreshRiderAccount();
  } catch (error) {
    $("#rider-session-loading").hidden = true;
    $("#rider-auth").hidden = false;
    showNotice($("#rider-auth-status"), error.message, "error");
  }
}

async function loadGoogleIdentityLibrary() {
  if (window.google && window.google.accounts && window.google.accounts.id) return;
  await new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = "https://accounts.google.com/gsi/client";
    script.async = true;
    script.defer = true;
    script.onload = resolve;
    script.onerror = () => reject(new Error("Google sign-in could not load."));
    document.head.append(script);
  });
}

async function renderGoogleSignIn(clientId) {
  const { nonce } = await request("/api/auth/google/nonce");
  const target = $("#google-signin-button");
  target.innerHTML = "";
  window.google.accounts.id.initialize({
    client_id: clientId,
    nonce,
    callback: async (credentialResponse) => {
      if (!credentialResponse.credential) {
        $("#google-auth-message").textContent = "Google did not return a sign-in credential.";
        return;
      }
      $("#google-auth-message").textContent = "Verifying your Google account…";
      try {
        await request("/api/auth/google", {
          method: "POST",
          body: JSON.stringify({
            credential: credentialResponse.credential,
            terms_accepted: $("#google-terms-accepted").checked,
            privacy_acknowledged: $("#google-privacy-acknowledged").checked,
            age_confirmed: $("#google-age-confirmed").checked
          })
        });
        await refreshRiderAccount();
        showNotice($("#rider-auth-status"), "Signed in with Google.");
      } catch (error) {
        showNotice($("#rider-auth-status"), error.message, "error");
      } finally {
        if (!$("#rider-auth").hidden) {
          try {
            await renderGoogleSignIn(clientId);
          } catch (error) {
            $("#google-auth-message").textContent = error.message;
          }
        }
      }
    }
  });
  window.google.accounts.id.renderButton(target, {
    theme: "outline",
    size: "large",
    shape: "rect",
    text: "continue_with",
    width: 280
  });
  $("#google-auth-message").textContent = "";
}

async function initializeGoogleSignIn() {
  if (staffPortal || localStorage.getItem(COOKIE_CONSENT_KEY) !== "google") return;
  try {
    const config = await request("/api/auth/google/config");
    if (!config.enabled || !config.client_id) return;
    $("#google-auth-panel").hidden = false;
    $(".google-auth-note").textContent = "Google sign-in shares the account details described in the Privacy Policy with Google for authentication.";
    $("#google-auth-message").textContent = "Loading Google sign-in…";
    await loadGoogleIdentityLibrary();
    await renderGoogleSignIn(config.client_id);
  } catch (error) {
    $("#google-auth-panel").hidden = false;
    $("#google-auth-message").textContent = error.message;
  }
}

function disableGoogleSignIn() {
  const panel = $("#google-auth-panel");
  if (!panel) return;
  panel.hidden = true;
  $("#google-signin-button").replaceChildren();
  $("#google-auth-message").textContent = "";
  $("#google-terms-accepted").checked = false;
  $("#google-privacy-acknowledged").checked = false;
  $("#google-age-confirmed").checked = false;
  $("#google-review-consents").textContent = "Review signup consent for Google";
}

async function restoreStaffOnLogin(key, status, button) {
  sessionStorage.setItem("operatorKey", key);
  try {
    await loadVehicles();
    await loadAdmin();
    setStaffAccess(true);
    status.className = "notice success";
    status.textContent = "Staff access verified.";
    $("#offline-info").textContent = "Operator access ready.";
    try {
      await loadCardInventory(0);
    } catch (error) {
      showNotice($("#inventory-status"), `Could not load card inventory: ${error.message}`, "error");
    }
  } catch (error) {
    if (!navigator.onLine && vehicles.length && roster.length) {
      renderVehicleOptions();
      setStaffAccess(true);
      status.className = "notice";
      status.textContent = "Offline scanning is available using the saved bus list and card roster. The key will be verified when online.";
      $("#offline-info").textContent = "Offline mode: taps are saved on this device and will sync when connection returns.";
      button.disabled = false;
      return;
    }
    sessionStorage.removeItem("operatorKey");
    status.className = "notice error";
    status.textContent = `Could not verify key: ${error.message}`;
  } finally {
    button.disabled = false;
  }
}

$("#staff-login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const status = $("#operator-status");
  const button = $("#staff-sign-in");
  const key = $("#staff-key").value.trim();
  if (!key) {
    status.hidden = false;
    status.className = "notice error";
    status.textContent = "Enter the staff API key first.";
    return;
  }
  button.disabled = true;
  status.hidden = false;
  status.className = "notice";
  status.textContent = "Verifying staff key…";
  await restoreStaffOnLogin(key, status, button);
});

$("#staff-sign-out").addEventListener("click", async () => {
  await window.TapTransit?.stopSharing();
  if (gpsWatchId !== null && navigator.geolocation) navigator.geolocation.clearWatch(gpsWatchId);
  gpsWatchId = null;
  latestGps = null;
  $("#gps-status").textContent = "GPS not started";
  $("#gps-status").classList.remove("is-locked");
  localStorage.removeItem("operatorKey");
  sessionStorage.removeItem("operatorKey");
  $("#staff-key").value = "";
  $("#operator-status").hidden = true;
  $("#batch-result").innerHTML = "";
  $("#cashier-result").innerHTML = "";
  $("#inventory-results").innerHTML = "";
  $("#inventory-status").innerHTML = "";
  $("#inventory-page").textContent = "No cards loaded";
  inventoryOffset = 0;
  setStaffAccess(false);
  window.location.hash = "rider-portal";
});

const riderConsentDialog = $("#rider-consent-dialog");
const googleConsentDialog = $("#google-consent-dialog");
let googleConsentPrevious = [];

for (const dialog of [riderConsentDialog, googleConsentDialog]) {
  dialog.querySelectorAll("[data-consent-close]").forEach((button) => {
    button.addEventListener("click", () => dialog.close());
  });
}

riderConsentDialog.addEventListener("close", () => {
  riderConsentDialog.querySelectorAll('input[type="checkbox"]').forEach((input) => {
    input.checked = false;
    input.disabled = true;
  });
});

$("#google-review-consents").addEventListener("click", () => {
  googleConsentPrevious = Array.from(googleConsentDialog.querySelectorAll('input[type="checkbox"]'), (input) => input.checked);
  googleConsentDialog.returnValue = "";
  googleConsentDialog.showModal();
});

googleConsentDialog.addEventListener("close", () => {
  const choices = googleConsentDialog.querySelectorAll('input[type="checkbox"]');
  if (googleConsentDialog.returnValue !== "accept") {
    choices.forEach((input, index) => { input.checked = Boolean(googleConsentPrevious[index]); });
  }
  $("#google-review-consents").textContent = Array.from(choices).every((input) => input.checked)
    ? "Signup consent confirmed · Review"
    : "Review signup consent for Google";
});

$("#rider-register-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  if (!riderConsentDialog.open) {
    riderConsentDialog.querySelectorAll('input[type="checkbox"]').forEach((input) => {
      input.checked = false;
      input.disabled = false;
    });
    riderConsentDialog.showModal();
    return;
  }
  const formData = new FormData(formElement);
  const payload = {
    email: String(formData.get("email") || "").trim(),
    full_name: String(formData.get("full_name") || "").trim(),
    password: String(formData.get("password") || ""),
    terms_accepted: formElement.elements.terms_accepted.checked,
    privacy_acknowledged: formElement.elements.privacy_acknowledged.checked,
    age_confirmed: formElement.elements.age_confirmed.checked
  };
  riderConsentDialog.close();
  try {
    await request("/api/auth/register", { method: "POST", body: JSON.stringify(payload) });
    formElement.reset();
    $("#rider-verify-form").elements.email.value = payload.email;
    $("#rider-verify-email").textContent = payload.email;
    $("#rider-auth-tabs").hidden = true;
    $(".auth-panels").hidden = true;
    $(".auth-divider").hidden = true;
    $(".rider-auth-footer").hidden = true;
    $("#google-auth-panel").hidden = true;
    $("#rider-forgot-panel").hidden = true;
    $("#rider-verify-panel").hidden = false;
    $("#rider-verify-form").elements.code.focus();
    showNotice($("#rider-auth-status"), "We sent a six-digit verification code to your email.");
  } catch (error) {
    showNotice($("#rider-auth-status"), error.message, "error");
  }
});

$("#rider-verify-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const data = Object.fromEntries(new FormData(formElement));
  const button = formElement.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await request("/api/auth/verify-email", { method: "POST", body: JSON.stringify(data) });
    await refreshRiderAccount();
    showNotice($("#rider-account-status"), "Email verified. Your account is ready.");
  } catch (error) {
    showNotice($("#rider-auth-status"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#rider-resend-verification").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const email = $("#rider-verify-form").elements.email.value;
    const result = await request("/api/auth/resend-verification", {
      method: "POST",
      body: JSON.stringify({ email })
    });
    showNotice($("#rider-auth-status"), result.message);
  } catch (error) {
    showNotice($("#rider-auth-status"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#rider-cancel-verification").addEventListener("click", () => {
  $("#rider-verify-panel").hidden = true;
  $("#rider-auth-tabs").hidden = false;
  $(".auth-panels").hidden = false;
  $(".auth-divider").hidden = false;
  $(".rider-auth-footer").hidden = false;
  setRiderAuthMode("login");
});

$("#rider-auth-tabs").addEventListener("click", (event) => {
  const tab = event.target.closest("[data-auth-mode]");
  if (!tab) return;
  setRiderAuthMode(tab.dataset.authMode);
});

$("#rider-auth-footer-switch").addEventListener("click", () => {
  setRiderAuthMode($("#rider-login-form").hidden ? "login" : "register");
});

document.querySelectorAll("[data-password-toggle]").forEach((button) => {
  button.addEventListener("click", () => {
    const input = document.getElementById(button.dataset.passwordToggle);
    const visible = input.type === "password";
    input.type = visible ? "text" : "password";
    button.setAttribute("aria-label", visible ? "Hide password" : "Show password");
    button.setAttribute("aria-pressed", String(visible));
  });
});

document.querySelectorAll('a[href="#claim-card-disclosure"]').forEach((link) => {
  link.addEventListener("click", () => {
    $("#claim-card-disclosure").open = true;
  });
});

$("#rider-login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const payload = Object.fromEntries(new FormData(formElement));
  try {
    await request("/api/auth/login", { method: "POST", body: JSON.stringify(payload) });
    formElement.reset();
    await refreshRiderAccount();
    showNotice($("#rider-auth-status"), "Signed in.");
  } catch (error) {
    if (error.status === 403) {
      $("#rider-verify-form").elements.email.value = String(payload.email || "").trim();
      $("#rider-verify-email").textContent = String(payload.email || "").trim();
      $("#rider-auth-tabs").hidden = true;
      $(".auth-panels").hidden = true;
      $(".auth-divider").hidden = true;
      $(".rider-auth-footer").hidden = true;
      $("#google-auth-panel").hidden = true;
      $("#rider-verify-panel").hidden = false;
    }
    showNotice($("#rider-auth-status"), error.message, "error");
  }
});

$("#rider-sign-out").addEventListener("click", async () => {
  try {
    await request("/api/auth/logout", { method: "POST" });
    $("#rider-account").hidden = true;
    $("#public-hero").hidden = false;
    $("#rider-auth").hidden = false;
    $("#rider-cards").innerHTML = "";
    $("#rider-account-email").textContent = "";
    riderAccount = null;
    riderActivityEntries = [];
    riderActivityTotal = 0;
    showRiderView("home", { silent: true });
    setRiderAuthMode("login");
    showNotice($("#rider-auth-status"), "Signed out.");
  } catch (error) {
    showNotice($("#rider-auth-status"), `Could not sign out: ${error.message}`, "error");
  }
});

$("#claim-card-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const formData = new FormData(formElement);
  const cardNumber = cleanCardNumber(formData.get("card_number") || "");
  if (!/^SC-[0-9A-F]{4}-[0-9A-F]{4}$/.test(cardNumber)) {
    showNotice($("#rider-account-status"), "Enter the card ID printed on the card, like SC-2C5B-GDC4.", "error");
    return;
  }
  const payload = { card_number: cardNumber, claim_code: String(formData.get("claim_code") || "").trim() };
  try {
    await request("/api/cards/claim", { method: "POST", body: JSON.stringify(payload) });
    formElement.reset();
    await refreshRiderAccount();
    showNotice($("#rider-account-status"), "Card linked to your account.");
  } catch (error) {
    showNotice($("#rider-account-status"), error.message, "error");
  }
});

document.querySelectorAll("#rider-bottom-nav [data-rider-tab]").forEach((tab) => {
  tab.addEventListener("click", (event) => {
    event.preventDefault();
    showRiderView(tab.dataset.riderTab);
  });
});

document.querySelectorAll("[data-rider-view-link]").forEach((link) => {
  link.addEventListener("click", (event) => {
    event.preventDefault();
    showRiderView(link.dataset.riderViewLink, { openClaim: link.hasAttribute("data-open-claim") });
  });
});

$("#rider-notifications").addEventListener("click", () => {
  const panel = $("#rider-notifications-panel");
  if (panel.hidden) {
    renderRiderNotifications();
    panel.hidden = false;
    $("#rider-notifications").setAttribute("aria-expanded", "true");
    localStorage.setItem("tap-rider-notif-seen", String(Date.now()));
    $("#rider-notifications-dot").hidden = true;
  } else {
    closeNotifications();
  }
});

document.addEventListener("click", (event) => {
  if ($("#rider-notifications-panel").hidden) return;
  if (event.target.closest("#rider-notifications-panel") || event.target.closest("#rider-notifications")) return;
  closeNotifications();
});

let forgotGooglePanelHidden = null;
$("#rider-forgot-password").addEventListener("click", () => {
  const googlePanel = $("#google-auth-panel");
  forgotGooglePanelHidden = googlePanel.hidden;
  $("#rider-auth-tabs").hidden = true;
  $(".auth-panels").hidden = true;
  $(".auth-divider").hidden = true;
  $(".rider-auth-footer").hidden = true;
  googlePanel.hidden = true;
  $("#rider-forgot-panel").hidden = false;
});

$("#rider-forgot-close").addEventListener("click", () => {
  setRiderAuthMode("login");
  $("#rider-auth-tabs").hidden = false;
  $(".auth-panels").hidden = false;
  $(".auth-divider").hidden = false;
  $(".rider-auth-footer").hidden = false;
  if (forgotGooglePanelHidden === false) $("#google-auth-panel").hidden = false;
  $("#rider-forgot-panel").hidden = true;
});

$("#rider-password-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const payload = Object.fromEntries(new FormData(formElement));
  if (!payload.new_password) {
    showNotice($("#rider-profile-status"), "Enter a new password.", "error");
    return;
  }
  if (!payload.current_password) delete payload.current_password;
  const button = formElement.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await request("/api/auth/password", { method: "POST", body: JSON.stringify(payload) });
    formElement.reset();
    await refreshRiderAccount();
    showNotice($("#rider-profile-status"), "Password updated.");
  } catch (error) {
    showNotice($("#rider-profile-status"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#rider-delete-send-code").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const result = await request("/api/account/deletion-code", { method: "POST" });
    showNotice($("#rider-profile-status"), result.message);
    $("#rider-delete-code").focus();
  } catch (error) {
    showNotice($("#rider-profile-status"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#rider-delete-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  if (!window.confirm("Delete your TAP Fare account and all linked card, balance, and trip data? This cannot be undone.")) return;
  const data = Object.fromEntries(new FormData(formElement));
  const button = formElement.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await request("/api/account", {
      method: "DELETE",
      body: JSON.stringify({
        confirmation: data.confirmation,
        current_password: data.current_password || null,
        email_code: data.email_code || null
      })
    });
    localStorage.removeItem("tap-rider-notif-seen");
    riderAccount = null;
    riderActivityEntries = [];
    riderActivityTotal = 0;
    formElement.reset();
    $("#rider-account").hidden = true;
    $("#public-hero").hidden = false;
    $("#rider-auth").hidden = false;
    $("#rider-verify-panel").hidden = true;
    $("#rider-auth-tabs").hidden = false;
    $(".auth-panels").hidden = false;
    $(".auth-divider").hidden = false;
    $(".rider-auth-footer").hidden = false;
    setRiderAuthMode("login");
    showNotice($("#rider-auth-status"), "Your account and linked data were deleted.");
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch (error) {
    showNotice($("#rider-profile-status"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#rider-activity-more").addEventListener("click", () => {
  void loadRiderActivity({ append: true });
});

$("#rider-cards").addEventListener("click", async (event) => {
  const flipCard = event.target.closest("[data-flip-card]");
  if (flipCard) {
    flipCard.classList.toggle("is-flipped");
    flipCard.setAttribute("aria-pressed", String(flipCard.classList.contains("is-flipped")));
    return;
  }
  const button = event.target.closest("button[data-card-action]");
  if (!button) return;
  const action = button.dataset.cardAction;
  const cardId = button.dataset.cardId;
  let body;
  if (action === "reissue") {
    const newUid = window.prompt("Enter the UID of the replacement DESFire card (the operator taps it on the reader). The old card will stop working.", "");
    if (!newUid) return;
    body = JSON.stringify({ card_uid: newUid.trim() });
  }
  button.disabled = true;
  try {
    const response = await request(`/api/cards/${encodeURIComponent(cardId)}/${action}`, { method: "POST", ...(body ? { body } : {}) });
    await refreshRiderAccount();
    if (action === "reissue") {
      showNotice($("#rider-account-status"), `Replacement card ${formatCardNumber(response.card_number) || response.card_id} created. Ask the operator to write its new secure token to the card.`);
    } else {
      showNotice($("#rider-account-status"), `Card is now ${response.status}.`);
    }
  } catch (error) {
    button.disabled = false;
    showNotice($("#rider-account-status"), error.message, "error");
  }
});

$("#rider-cards").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" && event.key !== " ") return;
  const flipCard = event.target.closest("[data-flip-card]");
  if (!flipCard) return;
  event.preventDefault();
  flipCard.classList.toggle("is-flipped");
  flipCard.setAttribute("aria-pressed", String(flipCard.classList.contains("is-flipped")));
});

$("#cashier").addEventListener("click", async (event) => {
  const batchButton = event.target.closest("button[data-batch-print]");
  if (batchButton) {
    const sheetId = batchButton.dataset.batchPrint === "cards" ? "batch-cards-sheet" : "batch-codes-sheet";
    batchButton.disabled = true;
    try {
      await printBatchSheet(document.getElementById(sheetId));
    } catch (error) {
      showNotice($("#batch-print-status"), error.message, "error");
    } finally {
      batchButton.disabled = false;
    }
    return;
  }
  const claimButton = event.target.closest("button[data-print-claim-slip]");
  if (claimButton) {
    claimButton.disabled = true;
    try {
      await printClaimSlip(claimButton.dataset.printClaimSlip, claimButton.dataset.claimCode);
    } catch (error) {
      showNotice($("#cashier-result"), error.message, "error");
    } finally {
      claimButton.disabled = false;
    }
    return;
  }
  const button = event.target.closest("button[data-print-card]");
  if (button) printCard(button.closest(".pass-card"));
});

$("#inventory-filter-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await loadCardInventory(0);
  } catch (error) {
    showNotice($("#inventory-status"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#refresh-inventory").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await loadCardInventory(inventoryOffset);
  } catch (error) {
    showNotice($("#inventory-status"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#inventory-previous").addEventListener("click", async () => {
  try {
    await loadCardInventory(Math.max(0, inventoryOffset - INVENTORY_PAGE_SIZE));
  } catch (error) {
    showNotice($("#inventory-status"), error.message, "error");
  }
});

$("#inventory-next").addEventListener("click", async () => {
  try {
    await loadCardInventory(inventoryOffset + INVENTORY_PAGE_SIZE);
  } catch (error) {
    showNotice($("#inventory-status"), error.message, "error");
  }
});

$("#inventory-results").addEventListener("click", async (event) => {
  const resetButton = event.target.closest("button[data-inventory-reset]");
  if (resetButton) {
    if (
      resetButton.dataset.codeReady === "true"
      && !window.confirm("This invalidates the previously issued code. Generate a replacement code?")
    ) return;
    resetButton.disabled = true;
    try {
      const card = await request(
        `/api/operator/cards/${encodeURIComponent(resetButton.dataset.inventoryReset)}/claim-code`,
        { method: "POST" },
        true
      );
      renderIssuedCard(card, $("#cashier-result"), true);
      try {
        await loadCardInventory(inventoryOffset);
      } catch (error) {
        showNotice($("#inventory-status"), `Claim code created, but inventory refresh failed: ${error.message}`, "error");
      }
    } catch (error) {
      showNotice($("#inventory-status"), error.message, "error");
    } finally {
      resetButton.disabled = false;
    }
    return;
  }
  const printButton = event.target.closest("button[data-inventory-print]");
  if (printButton) {
    renderIssuedCard(
      {
        card_id: printButton.dataset.inventoryPrint,
        card_uid: printButton.dataset.inventoryPrint,
        card_number: printButton.dataset.cardNumber || "",
        balance: printButton.dataset.balance
      },
      $("#cashier-result")
    );
  }
});

$("#issue-card-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const button = formElement.querySelector("button[type=submit]");
  const cardUid = cleanCardUid(new FormData(formElement).get("card_uid") || "");
  if (!cardUid) {
    showNotice($("#cashier-result"), "Enter the card UID from the DESFire reader.", "error");
    return;
  }
  button.disabled = true;
  try {
    const card = await request("/api/operator/cards", { method: "POST", body: JSON.stringify({ card_uid: cardUid }) }, true);
    formElement.reset();
    renderIssuedCard(card, $("#cashier-result"), true);
    try {
      await loadAdmin();
    } catch (error) {
      showNotice($("#vehicle-earnings"), `Card created, but dashboard refresh failed: ${error.message}`, "error");
    }
    try {
      await loadCardInventory(0);
    } catch (error) {
      showNotice($("#inventory-status"), `Card created, but inventory refresh failed: ${error.message}`, "error");
    }
  } catch (error) {
    showNotice($("#cashier-result"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#issue-card-batch-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const button = formElement.querySelector("button[type=submit]");
  const cardUids = (new FormData(formElement).get("card_uids") || "")
    .split(/\r?\n/)
    .map((value) => cleanCardUid(value))
    .filter(Boolean);
  if (!cardUids.length) {
    showNotice($("#cashier-result"), "Enter at least one card UID.", "error");
    return;
  }
  button.disabled = true;
  try {
    const batch = await request(
      "/api/operator/cards/batch",
      { method: "POST", body: JSON.stringify({ card_uids: cardUids }) },
      true
    );
    renderIssuedCardBatch(batch.cards, $("#batch-result"));
    try {
      await loadAdmin();
    } catch (error) {
      showNotice($("#vehicle-earnings"), `Batch created, but dashboard refresh failed: ${error.message}`, "error");
    }
    try {
      await loadCardInventory(0);
    } catch (error) {
      showNotice($("#inventory-status"), `Batch created, but inventory refresh failed: ${error.message}`, "error");
    }
  } catch (error) {
    showNotice($("#cashier-result"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#reset-claim-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const cardId = new FormData(event.currentTarget).get("card_id").trim();
  try {
    const result = await request(`/api/operator/cards/${encodeURIComponent(cardId)}/claim-code`, { method: "POST" }, true);
    renderIssuedCard(result, $("#cashier-result"), true);
    event.currentTarget.reset();
    try {
      await loadCardInventory(inventoryOffset);
    } catch (error) {
      showNotice($("#inventory-status"), `Claim code created, but inventory refresh failed: ${error.message}`, "error");
    }
  } catch (error) {
    showNotice($("#cashier-result"), error.message, "error");
  }
});

$("#topup-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const payload = Object.fromEntries(new FormData(formElement));
  const fingerprint = JSON.stringify(payload);
  if (fingerprint !== topupFingerprint) {
    topupFingerprint = fingerprint;
    topupIdempotencyKey = crypto.randomUUID();
  }
  payload.idempotency_key = topupIdempotencyKey;
  const button = formElement.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const card = await request("/api/cashier/topup", { method: "POST", body: JSON.stringify(payload) }, true);
    showReceipt($("#cashier-result"), "Load confirmed", [
      ["Card", formatCardNumber(card.card_number) || card.card_id],
      ["Amount", money(payload.amount)],
      ["New balance", money(card.balance)],
      ["Payment", payload.payment_method],
      ["Cashier", payload.cashier_name],
    ]);
    formElement.reset();
    topupFingerprint = "";
    topupIdempotencyKey = "";
    try {
      await loadAdmin();
    } catch (error) {
      showNotice($("#vehicle-earnings"), `Top-up completed, but dashboard refresh failed: ${error.message}`, "error");
    }
    try {
      await loadCardInventory(inventoryOffset);
    } catch (error) {
      showNotice($("#inventory-status"), `Top-up completed, but inventory refresh failed: ${error.message}`, "error");
    }
  } catch (error) {
    showNotice($("#cashier-result"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

function renderRefundEstimate() {
  const form = $("#refund-form");
  const estimate = $("#refund-estimate");
  const amount = Number(form.elements.amount.value);
  const fee = Number(form.elements.fee_amount.value || 0);
  if (!Number.isFinite(amount) || amount <= 0 || !Number.isFinite(fee) || fee < 0 || fee > amount) {
    estimate.textContent = "Enter a balance debit and a fee between ₱0 and the balance debit.";
    return;
  }
  estimate.textContent = `Card balance debit: ${money(amount)} · verified fee: ${money(fee)} · payout after fee: ${money(amount - fee)}.`;
}

$("#refund-form").addEventListener("input", renderRefundEstimate);
$("#refund-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const payload = Object.fromEntries(new FormData(formElement));
  const payout = Number(payload.amount) - Number(payload.fee_amount);
  if (!window.confirm(`Record that a verified ${money(payout)} refund/cash-out has already been paid? This debits ${money(payload.amount)} from the card balance. Account deletion remains blocked until every linked card balance is ₱0.`)) return;
  payload.idempotency_key = crypto.randomUUID();
  const button = formElement.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const result = await request("/api/cashier/refund", {
      method: "POST",
      body: JSON.stringify(payload)
    }, true);
    showReceipt($("#cashier-result"), "Verified refund recorded", [
      ["Card", formatCardNumber(result.card_number) || result.card_id],
      ["Balance debited", money(result.balance_debited)],
      ["Fee", money(result.fee_amount)],
      ["Payout", money(result.payout_amount)],
      ["Method", payload.payment_method],
      ["Remaining balance", money(result.balance)],
    ]);
    formElement.reset();
    renderRefundEstimate();
    await loadAdmin();
    await loadCardInventory(inventoryOffset);
  } catch (error) {
    showNotice($("#refund-result"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#agent-float-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void submitAgentFloat(event.currentTarget);
});

$("#agent-float-form").addEventListener("input", renderFloatEstimate);
$("#agent-float-agent").addEventListener("change", renderFloatEstimate);

$("#agent-pin-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void submitAgentPin(event.currentTarget);
});

$("#download-roster").addEventListener("click", async () => {
  try {
    if (!$("#vehicle-select").value) throw new Error("Choose a vehicle first.");
    const data = await request("/api/offline-sync/riders", {}, true);
    roster = data.riders;
    storage.set("tap-roster", roster);
    if (data.base_fare) {
      baseFare = data.base_fare;
      storage.set("tap-base-fare", baseFare);
    }
    $("#offline-info").textContent = `Downloaded ${roster.length} active cards at ${new Date(data.downloaded_at).toLocaleTimeString()}. Roster is saved on this device.`;
  } catch (error) {
    $("#offline-info").textContent = error.message;
  }
});

async function flushLegacyTrips() {
  if (legacySyncRunning || !queue.length || !navigator.onLine || !operatorKey()) return false;
  legacySyncRunning = true;
  try {
    const batch = queue.slice(0, 500);
    const sentIds = new Set(batch.map((trip) => trip.trip_uuid));
    const result = await request("/api/offline-sync/trips", {
      method: "POST",
      body: JSON.stringify({ trips: batch })
    }, true);
    queue = queue.filter((trip) => !sentIds.has(trip.trip_uuid));
    setQueueCount();
    const accepted = result.results.filter((item) => ["accepted", "duplicate"].includes(item.status)).length;
    const failed = result.results.filter((item) => !["accepted", "duplicate"].includes(item.status));
    $("#offline-info").textContent = `${accepted} legacy trip(s) accepted or already synced; ${failed.length} rejected.`;
    if (failed.length) console.warn("Rejected legacy trip sync results", failed);
    return queue.length === 0;
  } catch (error) {
    $("#offline-info").textContent = `Legacy sync failed; trips remain queued. ${error.message}`;
    return false;
  } finally {
    legacySyncRunning = false;
  }
}

async function syncAllQueues() {
  await flushTapEvents();
  await flushLegacyTrips();
}

$("#sync-trips").addEventListener("click", async () => {
  await syncAllQueues();
  try {
    await loadAdmin();
  } catch (error) {
    $("#offline-info").textContent += ` Dashboard refresh failed: ${error.message}`;
  }
});

$("#vehicle-select").addEventListener("change", async (event) => {
  const nextBusId = event.currentTarget.value;
  const previousBusId = activeBusId;
  if (nextBusId === previousBusId) return;
  if (!nextBusId) {
    event.currentTarget.value = previousBusId;
    return;
  }
  try {
    await finishActiveTrip(nextBusId);
    event.currentTarget.value = nextBusId;
  } catch (error) {
    event.currentTarget.value = previousBusId;
    $("#offline-info").textContent = `Could not switch buses. ${error.message}`;
  }
});

$("#end-trip").addEventListener("click", async () => {
  try {
    await finishActiveTrip(activeBusId);
  } catch (error) {
    $("#offline-info").textContent = `Trip was not ended. ${error.message}`;
  }
});

$("#refresh-admin").addEventListener("click", async () => {
  try {
    await loadAdmin();
    await loadVehicles();
  } catch (error) {
    showNotice($("#vehicle-earnings"), error.message, "error");
  }
});

async function downloadCsv(path) {
  const response = await fetch(path, { headers: auth() });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.detail || `Export failed (${response.status})`);
  }
  const blob = await response.blob();
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = path.split("/").pop();
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(link.href);
}

function wireExportButton(selector, path, label) {
  $(selector).addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await downloadCsv(path);
    } catch (error) {
      showNotice($("#vehicle-earnings"), `${label} export failed: ${error.message}`, "error");
    } finally {
      button.disabled = false;
    }
  });
}

wireExportButton("#export-ledger", "/reports/export/ledger.csv", "Ledger");
wireExportButton("#export-trips", "/reports/export/trips.csv", "Trips");

$("#vehicle-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const payload = Object.fromEntries(new FormData(formElement));
  try {
    await request("/api/admin/vehicles", { method: "POST", body: JSON.stringify(payload) }, true);
    formElement.reset();
    await loadVehicles();
    await loadAdmin();
  } catch (error) {
    showNotice($("#vehicle-earnings"), error.message, "error");
  }
});

function initializeCookiePreferences() {
  const banner = $("#cookie-consent-banner");
  const savedChoice = localStorage.getItem(COOKIE_CONSENT_KEY);
  banner.hidden = Boolean(savedChoice);
  if (savedChoice === "google") void initializeGoogleSignIn();
  $("#cookie-essential-only").addEventListener("click", () => {
    localStorage.setItem(COOKIE_CONSENT_KEY, "essential");
    banner.hidden = true;
    disableGoogleSignIn();
  });
  $("#cookie-enable-google").addEventListener("click", () => {
    localStorage.setItem(COOKIE_CONSENT_KEY, "google");
    banner.hidden = true;
    $("#google-auth-panel").hidden = false;
    void initializeGoogleSignIn();
  });
  $("#cookie-settings").addEventListener("click", () => {
    banner.hidden = false;
    $("#cookie-essential-only").focus();
  });
}

void loadOperatorBranding();
initializeCookiePreferences();

if (staffPortal) {
  $(".hero").hidden = true;
  $("#rider-portal").hidden = true;
  $("#staff-access").hidden = false;
  $("nav > a[href='#rider-portal']").hidden = true;
} else {
  setStaffAccess(false);
}

window.addEventListener("online", () => {
  $("#network-status").textContent = "Online";
  $("#network-status").classList.remove("offline");
  void syncAllQueues();
});
window.addEventListener("offline", () => {
  $("#network-status").textContent = "Offline";
  $("#network-status").classList.add("offline");
});
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/static/sw.js").catch((error) => console.warn("Offline shell unavailable", error));
}
if (staffPortal) {
  setQueueCount();
  renderVehicleOptions();
  restoreStaffAccess();
  window.setInterval(syncAllQueues, 15000);
} else {
  restoreRiderAccount();
}
