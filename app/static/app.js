const $ = (selector) => document.querySelector(selector);
const staffPortal = window.location.pathname === "/staff";
document.body.classList.toggle("staff-mode", staffPortal);
const storage = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); }
};
const auth = () => ({ Authorization: `Bearer ${sessionStorage.getItem("operatorKey") || ""}` });
const money = (value) => `₱${Number(value).toFixed(2)}`;
let scanner = null;
let scannerRunning = false;
let claimScanner = null;
let claimScannerRunning = false;
let audioContext = null;
let roster = storage.get("tap-roster", []);
let queue = storage.get("tap-trip-queue", []);
let vehicles = storage.get("tap-vehicles", []);
let lastScans = storage.get("tap-last-scans", {});
let topupFingerprint = "";
let topupIdempotencyKey = "";
let inventoryOffset = 0;
const INVENTORY_PAGE_SIZE = 20;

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
  if (!response.ok) {
    const error = new Error(data.detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function setQueueCount() {
  $("#queue-count").textContent = `${queue.length} queued`;
  storage.set("tap-trip-queue", queue);
}

function parsePass(text) {
  const value = text.trim();
  const tokenParts = value.split(".");
  if (tokenParts.length === 4 && tokenParts[0] === "v1") {
    return { card_id: tokenParts[1], qr_token: value };
  }
  const legacyParts = value.split("|");
  if (legacyParts.length === 2) {
    return { card_id: legacyParts[0], card_code: legacyParts[0], qr_signature: legacyParts[1] };
  }
  throw new Error("Invalid QR pass");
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
  const cardId = pass.card_id || pass.card_code;
  const card = roster.find((item) => (item.card_id || item.card_code) === cardId);
  const validToken = card && (
    pass.qr_token
      ? card.qr_token === pass.qr_token
      : card.qr_signature === pass.qr_signature
  );
  const result = $("#driver-result");
  if (!validToken) {
    result.className = "scan-result bad";
    result.textContent = "CARD NOT IN DOWNLOADED ACTIVE-CARD LIST";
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
  if (now - (lastScans[cardId] || 0) < 30000) return false;
  const balance = Number(card.balance);
  const fare = Number(vehicle.flat_fare);
  if (balance < fare) {
    result.className = "scan-result bad";
    result.textContent = `${card.full_name} · INSUFFICIENT LOAD · Bal ${money(balance)}`;
    return false;
  }
  lastScans[cardId] = now;
  storage.set("tap-last-scans", lastScans);
  card.balance = (balance - fare).toFixed(2);
  const trip = {
    trip_uuid: crypto.randomUUID(),
    vehicle_plate: vehicle.plate_number,
    scanned_at: new Date().toISOString()
  };
  if (pass.qr_token) {
    trip.qr_token = pass.qr_token;
  } else {
    trip.card_code = cardId;
    trip.qr_signature = pass.qr_signature;
  }
  queue.push(trip);
  storage.set("tap-roster", roster);
  setQueueCount();
  result.className = "scan-result good";
  result.textContent = `${card.full_name} · -${money(fare)} · Bal ${money(card.balance)}`;
  playBeep();
  if (navigator.vibrate) navigator.vibrate(100);
  return true;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
}

function renderIssuedCard(card, target, includeClaimCode = false) {
  const claimCode = includeClaimCode
    ? `<div class="claim-code"><strong>Separate claim code: ${escapeHtml(card.claim_code)}</strong><p>Give this one-time code to the rider separately from the QR card.</p></div>`
    : "";
  target.innerHTML = `<article class="pass-card"><img alt="QR pass for card ${escapeHtml(card.card_id)}" src="/api/cards/${encodeURIComponent(card.card_id)}/qr"><div><strong>${escapeHtml(card.card_id)}</strong><p>Balance: <b>${money(card.balance)}</b></p><button class="button" type="button" data-print-card>Print QR card</button>${claimCode}</div></article>`;
}

function renderIssuedCardBatch(cards, target) {
  const qrCards = cards.map((card) => (
    `<article class="batch-card qr-batch-card"><img alt="QR pass for card ${escapeHtml(card.card_id)}" src="/api/cards/${encodeURIComponent(card.card_id)}/qr"><div><span>TAP FARE CARD</span><strong>${escapeHtml(card.card_id)}</strong><small>Scan to link this card</small></div></article>`
  )).join("");
  const claimSlips = cards.map((card) => (
    `<article class="batch-card claim-batch-slip"><span>TAP FARE · CARD CLAIM CODE</span><strong>${escapeHtml(card.card_id)}</strong><b>${escapeHtml(card.claim_code)}</b><small>Give this code separately with the matching card.</small></article>`
  )).join("");
  target.innerHTML = `<div class="batch-result-heading"><div><h3>${cards.length} cards ready for store stock</h3><p class="muted">Print the QR cards and claim-code slips as separate sheets. Match them by card ID. Claim codes are shown once—print the slips now; reset a code if its slip is lost.</p></div><div class="batch-print-actions"><button class="button" type="button" data-batch-print="qr">Print QR cards</button><button class="button secondary" type="button" data-batch-print="codes">Print claim slips</button></div></div><div id="batch-print-status" class="result" aria-live="polite"></div><section id="batch-qr-sheet" class="batch-print-sheet"><h3>QR cards · attach one to each physical card</h3>${qrCards}</section><section id="batch-codes-sheet" class="batch-print-sheet"><h3>Claim codes · give each code separately</h3>${claimSlips}</section>`;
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

async function printBatchSheet(sheet) {
  const images = Array.from(sheet.querySelectorAll("img"));
  await Promise.all(images.map((image) =>
    image.decode().catch(() => {
      throw new Error(`Could not load QR image for ${image.alt}`);
    })
  ));
  printCard(sheet);
}

function setStaffAccess(enabled) {
  const visible = staffPortal && enabled;
  $("#staff-tools").hidden = !visible;
  $("#staff-nav").hidden = true;
  $("#staff-access").hidden = !staffPortal || enabled;
  if (visible) showStaffSection(window.location.hash.slice(1) || "admin");
}

function showStaffSection(sectionId) {
  const validSections = ["cashier", "driver", "admin"];
  const activeSection = validSections.includes(sectionId) ? sectionId : "admin";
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
  $("#recent-trips").innerHTML = table(["Rider", "Card", "Vehicle", "Fare", "Scanned"], summary.recent_trips.map((row) => [row.full_name, row.card_id, row.vehicle_plate, money(row.fare), new Date(row.scanned_at).toLocaleString()]));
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
      const codeAction = inStock
        ? `<button class="button secondary" type="button" data-inventory-reset="${escapeHtml(card.card_id)}" data-code-ready="${card.claim_code_ready}">${card.claim_code_ready ? "Reset code" : "Issue code"}</button>`
        : "";
      const printAction = card.status === "active"
        ? `<button class="button secondary" type="button" data-inventory-print="${escapeHtml(card.card_id)}" data-balance="${escapeHtml(card.balance)}">Print QR</button>`
        : "";
      return `<tr><td><strong>${escapeHtml(card.card_id)}</strong></td><td><span class="pill inventory-state">${escapeHtml(status)}</span></td><td>${escapeHtml(card.owner_name || "—")}</td><td>${money(card.balance)}</td><td>${escapeHtml(new Date(card.created_at).toLocaleDateString())}</td><td><div class="inventory-row-actions">${printAction}${codeAction}</div></td></tr>`;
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
  const key = sessionStorage.getItem("operatorKey");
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
    sessionStorage.removeItem("operatorKey");
    const status = $("#operator-status");
    status.hidden = false;
    status.className = "notice error";
    status.textContent = `Could not restore staff access: ${error.message}`;
  }
}

function renderRiderCards(cards) {
  const target = $("#rider-cards");
  if (!cards.length) {
    target.innerHTML = '<p class="muted">You do not have a linked card yet. Use the claim form above.</p>';
    return;
  }
  target.innerHTML = cards.map((card) => {
    const cardIdSplit = card.card_id.indexOf("-");
    const cardIdPrefix = cardIdSplit < 0 ? "" : card.card_id.slice(0, cardIdSplit + 1);
    const cardIdSuffix = card.card_id.slice(cardIdPrefix.length);
    const cardIdMarkup = `${escapeHtml(cardIdPrefix)}${(cardIdSuffix.match(/.{1,4}/g) || []).map(escapeHtml).join("<wbr>")}`;
    const qr = card.status === "active"
      ? `<img alt="QR pass for card ${escapeHtml(card.card_id)}" src="/api/cards/${encodeURIComponent(card.card_id)}/qr">`
      : `<div class="card-state">${escapeHtml(card.status)}</div>`;
    const activity = card.recent_activity.length
      ? `<ul>${card.recent_activity.map((entry) => `<li><span>${escapeHtml(entry.kind)} · ${escapeHtml(entry.note || "")}</span><b>${Number(entry.amount) > 0 ? "+" : ""}${money(entry.amount)}</b></li>`).join("")}</ul>`
      : '<p class="muted">No activity yet.</p>';
    const printAction = card.status === "active"
      ? `<button class="button secondary" type="button" data-card-action="print" data-card-id="${escapeHtml(card.card_id)}">Print QR card</button>`
      : "";
    const cardActions = card.status === "replaced"
      ? ""
      : `${printAction}<button class="button secondary" type="button" data-card-action="freeze" data-card-id="${escapeHtml(card.card_id)}">${card.status === "frozen" ? "Unfreeze" : "Freeze"} card</button><button class="button secondary" type="button" data-card-action="reissue" data-card-id="${escapeHtml(card.card_id)}">Reissue card</button>`;
    return `<article class="rider-card">${qr}<div class="rider-card-info"><div class="rider-card-title"><div><span class="card-label">TAP FARE CARD</span><h3>${cardIdMarkup}</h3></div><span class="pill">${escapeHtml(card.status)}</span></div><div class="card-balance"><span>Available balance</span><strong>${money(card.balance)}</strong></div><div class="card-actions">${cardActions}</div><h4>Recent activity</h4>${activity}</div></article>`;
  }).join("");
}

async function refreshRiderAccount() {
  const data = await request("/api/cards/mine");
  const activeCards = data.cards.filter((card) => card.status === "active");
  const totalBalance = activeCards.reduce((total, card) => total + Math.round(Number(card.balance) * 100), 0) / 100;
  $("#public-hero").hidden = true;
  $("#rider-auth").hidden = true;
  $("#rider-account").hidden = false;
  $("#rider-account-name").textContent = `${data.user.full_name} · ${data.user.email}`;
  $("#rider-total-balance").textContent = money(totalBalance);
  $("#rider-card-count").textContent = `Across ${activeCards.length} active card${activeCards.length === 1 ? "" : "s"}`;
  $("#claim-card-disclosure").open = data.cards.length === 0;
  renderRiderCards(data.cards);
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
  try {
    if (scanner && scannerRunning) await scanner.stop();
  } catch (error) {
    showNotice($("#operator-status"), `Could not stop the camera: ${error.message}`, "error");
    return;
  }
  scannerRunning = false;
  $("#start-camera").hidden = false;
  $("#stop-camera").hidden = true;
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

$("#rider-register-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const payload = Object.fromEntries(new FormData(formElement));
  try {
    await request("/api/auth/register", { method: "POST", body: JSON.stringify(payload) });
    formElement.reset();
    await refreshRiderAccount();
    showNotice($("#rider-auth-status"), "Account created. You can now claim your card.");
  } catch (error) {
    showNotice($("#rider-auth-status"), error.message, "error");
  }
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
    showNotice($("#rider-auth-status"), error.message, "error");
  }
});

$("#rider-sign-out").addEventListener("click", async () => {
  try {
    if (claimScanner && claimScannerRunning) await claimScanner.stop();
    claimScannerRunning = false;
    $("#claim-reader").hidden = true;
    $("#start-claim-camera").hidden = false;
    $("#stop-claim-camera").hidden = true;
    await request("/api/auth/logout", { method: "POST" });
    $("#rider-account").hidden = true;
    $("#public-hero").hidden = false;
    $("#rider-auth").hidden = false;
    $("#rider-cards").innerHTML = "";
    showNotice($("#rider-auth-status"), "Signed out.");
  } catch (error) {
    showNotice($("#rider-auth-status"), `Could not sign out: ${error.message}`, "error");
  }
});

$("#claim-card-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const formElement = event.currentTarget;
  const payload = Object.fromEntries(new FormData(formElement));
  try {
    await request("/api/cards/claim", { method: "POST", body: JSON.stringify(payload) });
    formElement.reset();
    await refreshRiderAccount();
    showNotice($("#rider-auth-status"), "Card linked to your account.");
  } catch (error) {
    showNotice($("#rider-auth-status"), error.message, "error");
  }
});

$("#start-claim-camera").addEventListener("click", async () => {
  if (!window.Html5Qrcode) {
    showNotice($("#rider-auth-status"), "QR scanner library did not load. Enter the QR token manually.", "error");
    return;
  }
  if (!claimScanner) claimScanner = new Html5Qrcode("claim-reader");
  $("#claim-reader").hidden = false;
  try {
    await claimScanner.start({ facingMode: "environment" }, { fps: 12, qrbox: { width: 220, height: 220 } }, async (text) => {
      if (!claimScannerRunning) return;
      try {
        const pass = parsePass(text);
        if (!pass.qr_token) throw new Error("Ask the operator to print the updated QR for this card.");
        $("#claim-card-form [name=qr_token]").value = pass.qr_token;
        await claimScanner.stop();
        claimScannerRunning = false;
        $("#claim-reader").hidden = true;
        $("#start-claim-camera").hidden = false;
        $("#stop-claim-camera").hidden = true;
        showNotice($("#rider-auth-status"), "Card QR scanned. Enter the separate claim code to continue.");
      } catch (error) {
        showNotice($("#rider-auth-status"), error.message, "error");
      }
    }, () => {});
    claimScannerRunning = true;
    $("#start-claim-camera").hidden = true;
    $("#stop-claim-camera").hidden = false;
  } catch (error) {
    $("#claim-reader").hidden = true;
    showNotice($("#rider-auth-status"), `Camera unavailable: ${error.message}`, "error");
  }
});

$("#stop-claim-camera").addEventListener("click", async () => {
  if (claimScanner && claimScannerRunning) await claimScanner.stop();
  claimScannerRunning = false;
  $("#claim-reader").hidden = true;
  $("#start-claim-camera").hidden = false;
  $("#stop-claim-camera").hidden = true;
});

$("#rider-cards").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-card-action]");
  if (!button) return;
  const action = button.dataset.cardAction;
  const cardId = button.dataset.cardId;
  if (action === "print") {
    printCard(button.closest(".rider-card"));
    return;
  }
  if (action === "reissue" && !window.confirm("Reissue this card and move its full balance to the replacement? The old QR will stop working.")) return;
  button.disabled = true;
  try {
    const response = await request(`/api/cards/${encodeURIComponent(cardId)}/${action}`, { method: "POST" });
    await refreshRiderAccount();
    if (action === "reissue") {
      showNotice($("#rider-auth-status"), `Replacement card ${response.card_id} created. Print its new QR.`);
    } else {
      showNotice($("#rider-auth-status"), `Card is now ${response.status}.`);
    }
  } catch (error) {
    button.disabled = false;
    showNotice($("#rider-auth-status"), error.message, "error");
  }
});

$("#cashier").addEventListener("click", async (event) => {
  const batchButton = event.target.closest("button[data-batch-print]");
  if (batchButton) {
    const sheetId = batchButton.dataset.batchPrint === "qr" ? "batch-qr-sheet" : "batch-codes-sheet";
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
      { card_id: printButton.dataset.inventoryPrint, balance: printButton.dataset.balance },
      $("#cashier-result")
    );
  }
});

$("#issue-card-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const card = await request("/api/operator/cards", { method: "POST" }, true);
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
  const count = Number(new FormData(formElement).get("count"));
  button.disabled = true;
  try {
    const batch = await request(
      "/api/operator/cards/batch",
      { method: "POST", body: JSON.stringify({ count }) },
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
    showNotice($("#cashier-result"), `${card.card_id} loaded. Current balance: ${money(card.balance)}.`);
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

$("#download-roster").addEventListener("click", async () => {
  try {
    if (!$("#vehicle-select").value) throw new Error("Choose a vehicle first.");
    const data = await request("/api/offline-sync/riders", {}, true);
    roster = data.riders;
    storage.set("tap-roster", roster);
    $("#offline-info").textContent = `Downloaded ${roster.length} active cards at ${new Date(data.downloaded_at).toLocaleTimeString()}. Roster is saved on this device.`;
  } catch (error) {
    $("#offline-info").textContent = error.message;
  }
});

$("#sync-trips").addEventListener("click", async () => {
  if (!queue.length) {
    $("#offline-info").textContent = "There are no queued trips to sync.";
    return;
  }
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
  } catch (error) {
    $("#offline-info").textContent = `Sync failed; trips remain queued. ${error.message}`;
  }
});

$("#manual-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const cardId = new FormData(event.currentTarget).get("card_id").trim();
  const card = roster.find((item) => (item.card_id || item.card_code) === cardId);
  if (!card) {
    $("#driver-result").className = "scan-result bad";
    $("#driver-result").textContent = "Card ID not in downloaded roster.";
    return;
  }
  recordScan({
    card_id: cardId,
    card_code: card.card_code,
    qr_token: card.qr_token,
    qr_signature: card.qr_signature
  });
  event.currentTarget.reset();
});

$("#start-camera").addEventListener("click", async () => {
  if (!window.Html5Qrcode) {
    $("#offline-info").textContent = "QR scanner library did not load. Use manual fallback.";
    return;
  }
  if (!$("#vehicle-select").value) {
    $("#offline-info").textContent = "Choose a vehicle first.";
    return;
  }
  if (window.AudioContext) {
    audioContext = audioContext || new AudioContext();
    audioContext.resume().catch((error) => console.warn("Audio feedback unavailable", error));
  }
  if (!scanner) scanner = new Html5Qrcode("reader");
  try {
    await scanner.start({ facingMode: "environment" }, { fps: 12, qrbox: { width: 240, height: 240 } }, (text) => {
      try {
        recordScan(parsePass(text));
      } catch (error) {
        $("#driver-result").className = "scan-result bad";
        $("#driver-result").textContent = error.message;
      }
    }, () => {});
    scannerRunning = true;
    $("#start-camera").hidden = true;
    $("#stop-camera").hidden = false;
  } catch (error) {
    $("#offline-info").textContent = `Camera unavailable: ${error.message}`;
  }
});

$("#stop-camera").addEventListener("click", async () => {
  if (scanner && scannerRunning) await scanner.stop();
  scannerRunning = false;
  $("#start-camera").hidden = false;
  $("#stop-camera").hidden = true;
});

$("#refresh-admin").addEventListener("click", async () => {
  try {
    await loadAdmin();
    await loadVehicles();
  } catch (error) {
    showNotice($("#vehicle-earnings"), error.message, "error");
  }
});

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
} else {
  restoreRiderAccount();
}
