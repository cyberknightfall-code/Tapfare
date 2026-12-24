const $ = (selector) => document.querySelector(selector);
const money = (value) => `₱${Number(value).toFixed(2)}`;
const TOKEN_KEY = "tap-agent-token";
const AGENT_KEY = "tap-agent-id";
localStorage.removeItem(TOKEN_KEY);
localStorage.removeItem(AGENT_KEY);
let agentToken = sessionStorage.getItem(TOKEN_KEY) || "";
let agentId = sessionStorage.getItem(AGENT_KEY) || "";
let store = null;
let agentLoadRefId = "";

function newReferenceId() {
  const raw = (window.crypto && crypto.randomUUID && crypto.randomUUID())
    || `${Date.now().toString(16)}${Math.random().toString(16).slice(2)}`;
  return `LOAD-${raw.replace(/[^0-9a-f]/gi, "").slice(0, 8).toUpperCase()}`;
}

async function api(url, options = {}, useAuth = false) {
  const headers = { ...(options.headers || {}) };
  if (options.body) headers["Content-Type"] = "application/json";
  if (useAuth && agentToken) headers["Authorization"] = `Bearer ${agentToken}`;
  const response = await fetch(url, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function showNotice(target, message, type = "") {
  target.innerHTML = "";
  const node = document.createElement("div");
  node.className = `notice ${type}`;
  node.textContent = message;
  target.append(node);
}

function renderStore() {
  if (!store) return;
  $("#agent-store-name").textContent = store.store_name || agentId;
  $("#agent-store-location").textContent = store.location_name || "";
  $("#agent-quota-label").textContent = `Store quota: ${money(store.load_quota)}`;
}

function formatActivityTime(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Time unavailable" : date.toLocaleString();
}

function renderActivity(items) {
  const target = $("#agent-activity-list");
  target.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted agent-activity-empty";
    empty.textContent = "Your completed card loads will appear here.";
    target.append(empty);
    return;
  }
  items.forEach((item) => {
    const row = document.createElement("article");
    row.className = "agent-activity-item";
    const details = document.createElement("div");
    details.className = "agent-activity-details";
    const card = document.createElement("strong");
    card.textContent = item.card_number || "Card load";
    const reference = document.createElement("span");
    reference.textContent = `Ref ${item.reference_id}`;
    const date = document.createElement("time");
    date.dateTime = item.created_at || "";
    date.textContent = formatActivityTime(item.created_at);
    details.append(card, reference, date);
    const amount = document.createElement("b");
    amount.className = "agent-activity-amount";
    amount.textContent = `+${money(item.amount)}`;
    row.append(details, amount);
    target.append(row);
  });
}

async function refreshActivity() {
  const target = $("#agent-activity-list");
  target.textContent = "Loading recent loads…";
  try {
    renderActivity(await api("/agents/me/activity?limit=30", {}, true));
  } catch (error) {
    const message = document.createElement("p");
    message.className = "muted agent-activity-empty";
    message.textContent = `Could not load recent activity: ${error.message}`;
    target.replaceChildren(message);
  }
}

function showLogin() {
  $("#agent-login").hidden = false;
  $("#agent-console").hidden = true;
  $("#agent-signout").hidden = true;
}

function showConsole() {
  $("#agent-login").hidden = true;
  $("#agent-console").hidden = false;
  $("#agent-signout").hidden = false;
  renderStore();
  void refreshActivity();
}

async function refreshStore() {
  store = await api("/agents/me", {}, true);
  renderStore();
}

async function submitLoad(amount, button) {
  const form = $("#agent-load-form");
  const result = $("#agent-load-result");
  const cardId = form.card_id.value.trim();
  if (!cardId) {
    showNotice(result, "Tap or enter the rider's Card ID.", "error");
    return;
  }
  if (button) button.disabled = true;
  if (!agentLoadRefId) agentLoadRefId = newReferenceId();
  try {
    const data = await api("/cards/topup", {
      method: "POST",
      body: JSON.stringify({ reference_id: agentLoadRefId, card_id: cardId, amount: String(amount) }),
    }, true);
    agentLoadRefId = newReferenceId();
    form.card_id.value = "";
    store.load_quota = data.remaining_quota;
    renderStore();
    showNotice(result, `+${money(data.amount)} · New balance ${money(data.balance)} · Ref ${data.reference_id}`);
    void refreshActivity();
  } catch (error) {
    showNotice(result, error.message, "error");
  } finally {
    if (button) button.disabled = false;
  }
}

$("#agent-login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const result = $("#agent-login-result");
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const data = await api("/agents/login", {
      method: "POST",
      body: JSON.stringify({ agent_id: form.agent_id.value.trim(), pin: form.pin.value }),
    });
    agentToken = data.access_token;
    agentId = data.agent_id;
    sessionStorage.setItem(TOKEN_KEY, agentToken);
    sessionStorage.setItem(AGENT_KEY, agentId);
    store = {
      store_name: data.store_name,
      location_name: data.location_name,
      load_quota: data.load_quota,
    };
    form.reset();
    result.innerHTML = "";
    showConsole();
  } catch (error) {
    showNotice(result, error.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#agent-load-form").addEventListener("submit", (event) => event.preventDefault());
$("#agent-load-form").addEventListener("click", (event) => {
  const preset = event.target.closest("button.preset-load");
  if (preset) void submitLoad(preset.dataset.amount, preset);
});

$("#agent-activity-refresh").addEventListener("click", () => void refreshActivity());

$("#agent-signout").addEventListener("click", async () => {
  try {
    await api("/agents/logout", { method: "POST" }, true);
  } catch {
    /* the local session is cleared either way */
  }
  agentToken = "";
  agentId = "";
  store = null;
  sessionStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(AGENT_KEY);
  $("#agent-load-result").innerHTML = "";
  showLogin();
});

async function restoreSession() {
  if (!agentToken) {
    showLogin();
    return;
  }
  try {
    await refreshStore();
    showConsole();
  } catch {
    agentToken = "";
    sessionStorage.removeItem(TOKEN_KEY);
    showLogin();
  }
}

void restoreSession();
