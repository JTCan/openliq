const state = {
  events: [],
  health: [],
  summary: null,
  activity: [],
  ws: null,
  reconnectTimer: null,
  seenIds: new Set(),
};

const $ = (id) => document.getElementById(id);
const fmtInt = (n) => Number(n || 0).toLocaleString("en-US", { maximumFractionDigits: 0 });
const fmtPrice = (n) => n == null ? "—" : Number(n).toLocaleString("en-US", { maximumFractionDigits: 8 });
const fmtSize = (n) => n == null ? "—" : Number(n).toLocaleString("en-US", { maximumFractionDigits: 8 });
const safe = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function timeText(ms) {
  if (!ms) return "—";
  return new Date(ms).toLocaleTimeString("en-GB", { timeZone: "UTC", hour12: false });
}
function dateText(ms) {
  if (!ms) return "—";
  return new Date(ms).toLocaleString("en-GB", { timeZone: "UTC", hour12: false, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
function compactMoney(n) {
  const x = Number(n || 0);
  if (x >= 1e9) return "$" + (x / 1e9).toFixed(2) + "B";
  if (x >= 1e6) return "$" + (x / 1e6).toFixed(2) + "M";
  if (x >= 1e3) return "$" + (x / 1e3).toFixed(1) + "K";
  return "$" + x.toFixed(0);
}
function exchangeName(name) {
  return ({ bybit: "BYBIT", binance: "BINANCE USD-M", okx: "OKX", hyperliquid: "HYPERLIQUID · IRONFLOW" })[name] || String(name).toUpperCase();
}
function setSocketStatus(label, mode) {
  const el = $("websocketStatus");
  el.className = "connection-pill " + (mode || "");
  el.innerHTML = `<span class="status-dot"></span><span>${safe(label)}</span>`;
}

async function getJSON(url) {
  const response = await fetch(url, { cache: "no-store" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

async function refreshHealth() {
  try {
    const [health, summary] = await Promise.all([getJSON("/api/health"), getJSON("/api/summary")]);
    state.health = health.exchanges || [];
    state.summary = summary;
    renderMetrics();
    renderSources();
    const last = Math.max(0, ...state.health.map(x => Number(x.last_frame_ms || 0)));
    $("lastSeen").textContent = last ? `Last raw frame · ${dateText(last)} UTC` : "Waiting for first liquidation messages";
    $("dbPathLabel").textContent = `BTC-only archive · ${fmtInt(health.total_events)} stored reports`;
  } catch (error) {
    setSocketStatus("API UNAVAILABLE", "error");
  }
}

function renderMetrics() {
  const s = state.summary;
  if (!s) return;
  $("totalEvents").textContent = fmtInt(s.total_stored_reports);
  $("hourEvents").textContent = fmtInt(s.reported_events_1h);
  $("dayEvents").textContent = fmtInt(s.reported_events_24h);
  const notionals = s.binance_usdm_reported_notional_24h || {};
  const parts = Object.entries(notionals).filter(([, value]) => Number(value) > 0).sort(([a], [b]) => a.localeCompare(b));
  const hlNotional = Number(s.hyperliquid_reported_usd_notional_24h || 0);
  const displayed = parts.map(([ccy, value]) => `${compactMoney(value)} ${ccy}`);
  if (hlNotional > 0) displayed.push(`${compactMoney(hlNotional)} USD (HL)`);
  $("reportedNotional").textContent = displayed.length ? displayed.join(" / ") : "—";
  $("reportedNotionalFoot").textContent = `${fmtInt(s.binance_usdm_priced_reports_24h)} Binance priced rows · ${fmtInt(s.hyperliquid_priced_reports_24h)} Hyperliquid fills · not combined`;
}

function renderSources() {
  const stats = Object.fromEntries((state.summary?.source_stats_1h || []).map(x => [x.exchange, x]));
  const names = ["bybit", "binance", "okx", "hyperliquid"];
  const descriptions = {
    bybit: "Native BTCUSDT all-liquidation topic",
    binance: "Native BTCUSDT USD-M stream · largest event per second",
    okx: "Native BTC-USDT-SWAP channel · incomplete venue coverage",
    hyperliquid: "Ironflow indexed BTC-PERP · keyless feed approximately 60 seconds delayed",
  };
  $("sourceGrid").innerHTML = names.map(name => {
    const health = state.health.find(x => x.exchange === name) || { state: "starting", detail: "Waiting for collector" };
    const stat = stats[name] || { reports_1h: 0, long_reports_1h: 0, short_reports_1h: 0 };
    const stateLabel = ({ connected: "CONNECTED", quiet: "QUIET", disconnected: "DISCONNECTED", warning: "WARNING", starting: "STARTING" })[health.state] || "UNKNOWN";
    const stateClass = "state-" + (health.state || "starting");
    let detail = health.detail || descriptions[name];
    const age = health.frame_age_seconds != null ? ` · ${Math.round(health.frame_age_seconds)}s since raw frame` : "";
    return `<article class="source-card"><div class="source-top"><span class="source-name">${exchangeName(name)}</span><span class="source-state ${stateClass}">${stateLabel}</span></div><div class="source-detail">${safe(detail)}${age}</div><div class="source-stats">${fmtInt(stat.reports_1h)} fills/reports · ${fmtInt(stat.long_reports_1h)} long / ${fmtInt(stat.short_reports_1h)} short · 1H</div></article>`;
  }).join("");
}

function filteredEvents() {
  const exchange = $("exchangeFilter").value;
  const side = $("sideFilter").value;
  return state.events.filter(e => {
    const matchesExchange = exchange === "all" || e.exchange === exchange;
    const matchesSide = side === "all" || e.liquidated_position_side === side;
    return e.symbol === "BTCUSDT" && matchesExchange && matchesSide;
  });
}

function priceInfo(event) {
  if (event.bankruptcy_price != null) return ["BANKRUPTCY", event.bankruptcy_price];
  if (event.liquidation_mark_price != null) return ["MARK PRICE", event.liquidation_mark_price];
  if (event.avg_execution_price != null) return [event.exchange === "hyperliquid" ? "EXECUTION" : "AVG EXEC", event.avg_execution_price];
  return ["—", null];
}
function sizeInfo(event) {
  let unit = event.size_unit || "reported units";
  if (unit === "base_asset_units_usdm") unit = "BTC base units";
  if (unit === "exchange_reported_size_unit") unit = "reported units";
  return `${fmtSize(event.size_value)} <span class="muted-cell">${safe(unit)}</span>`;
}
function renderEvents() {
  const events = filteredEvents();
  $("visibleCount").textContent = `${fmtInt(events.length)} visible BTC reports · ${fmtInt(state.events.length)} loaded`;
  if (!events.length) {
    $("eventRows").innerHTML = `<tr><td colspan="7" class="empty-row">Waiting for BTC liquidation reports from the connected sources…</td></tr>`;
    return;
  }
  $("eventRows").innerHTML = events.slice(0, 300).map(event => {
    const side = event.liquidated_position_side || "UNKNOWN";
    const [priceLabel, price] = priceInfo(event);
    const notional = event.quote_notional == null ? "—" : `${compactMoney(event.quote_notional)} <span class="muted-cell">${safe(event.quote_currency || "")}</span>`;
    const classification = event.classification_method?.includes("inferred") ? "title=\"Side inferred from forced-order direction\"" : "";
    const contract = event.native_symbol || "BTC-PERP";
    return `<tr>
      <td class="time-cell">${timeText(event.event_ts_ms)}</td>
      <td class="symbol-cell">${safe(contract)}</td>
      <td><span class="exchange-badge">${exchangeName(event.exchange)}</span></td>
      <td><span class="side-badge ${side === "LONG" ? "side-long" : side === "SHORT" ? "side-short" : ""}" ${classification}>${side === "LONG" ? "LONG LIQ." : side === "SHORT" ? "SHORT LIQ." : "UNKNOWN"}</span></td>
      <td>${sizeInfo(event)}</td>
      <td>${price == null ? "—" : `<span class="muted-cell">${priceLabel}</span> ${fmtPrice(price)}`}</td>
      <td class="notional-cell">${notional}</td>
    </tr>`;
  }).join("");
}

async function loadInitialEvents() {
  try {
    const data = await getJSON("/api/events?limit=250&symbol=BTCUSDT");
    state.events = (data.events || []).filter(e => e.symbol === "BTCUSDT");
    state.seenIds = new Set(state.events.map(e => e.id));
    renderEvents();
  } catch (error) {
    console.warn("Initial event load failed", error);
  }
}

async function refreshActivity() {
  try {
    const data = await getJSON("/api/activity?minutes=60");
    state.activity = data.series || [];
    drawActivityChart();
  } catch (error) {
    console.warn("Activity refresh failed", error);
  }
}

function drawActivityChart() {
  const canvas = $("activityChart");
  const empty = $("chartEmpty");
  const rect = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  const width = Math.max(320, rect.width);
  const height = 180;
  canvas.width = Math.floor(width * ratio);
  canvas.height = Math.floor(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, width, height);
  const now = Date.now();
  const start = now - 60 * 60 * 1000;
  const venues = ["bybit", "binance", "okx", "hyperliquid"];
  const colors = { bybit: "#45d5a2", binance: "#709eff", okx: "#e9b96b", hyperliquid: "#c29bff" };
  const buckets = Object.fromEntries(venues.map(v => [v, new Map()]));
  let maxValue = 0;
  for (const row of state.activity) {
    if (!buckets[row.exchange]) continue;
    buckets[row.exchange].set(Number(row.minute_ms), Number(row.reports));
    maxValue = Math.max(maxValue, Number(row.reports));
  }
  empty.style.display = maxValue ? "none" : "grid";
  const left = 35, right = width - 8, top = 8, bottom = height - 23;
  const plotW = right - left, plotH = bottom - top;
  const ceiling = Math.max(4, Math.ceil(maxValue / 4) * 4);
  ctx.font = "9px DM Mono, monospace";
  ctx.textAlign = "right";
  ctx.fillStyle = "#607286";
  for (let i = 0; i <= 4; i++) {
    const y = top + plotH * i / 4;
    ctx.strokeStyle = "rgba(120,145,165,.13)";
    ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
    ctx.fillText(String(Math.round(ceiling * (4 - i) / 4)), left - 8, y + 3);
  }
  for (let i = 0; i <= 4; i++) {
    const x = left + plotW * i / 4;
    const t = new Date(start + i * 15 * 60 * 1000);
    ctx.textAlign = i === 0 ? "left" : i === 4 ? "right" : "center";
    ctx.fillText(t.toLocaleTimeString("en-GB", { timeZone: "UTC", hour: "2-digit", minute: "2-digit" }), x, height - 5);
  }
  for (const venue of venues) {
    ctx.strokeStyle = colors[venue];
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    for (let i = 0; i < 60; i++) {
      const bucketTime = Math.floor((start + i * 60_000) / 60_000) * 60_000;
      const value = buckets[venue].get(bucketTime) || 0;
      const x = left + (i / 59) * plotW;
      const y = bottom - (value / ceiling) * plotH;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.stroke();
  }
}

function connectWebSocket() {
  if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) return;
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  state.ws = new WebSocket(`${scheme}//${location.host}/ws/live`);
  state.ws.onopen = () => setSocketStatus("WEB APP CONNECTED", "connected");
  state.ws.heartbeat = setInterval(() => { if (state.ws && state.ws.readyState === WebSocket.OPEN) state.ws.send("ping"); }, 20000);
  state.ws.onmessage = (message) => {
    let packet;
    try { packet = JSON.parse(message.data); } catch { return; }
    if (packet.type === "event") {
      const event = packet.data;
      if (event.symbol === "BTCUSDT" && !state.seenIds.has(event.id)) {
        state.seenIds.add(event.id);
        state.events.unshift(event);
        state.events.sort((a, b) => (Number(b.event_ts_ms || 0) - Number(a.event_ts_ms || 0)) || (Number(b.id) - Number(a.id)));
        if (state.events.length > 500) {
          const removed = state.events.splice(400);
          removed.forEach(x => state.seenIds.delete(x.id));
        }
        renderEvents();
      }
    } else if (packet.type === "health") {
      state.health = packet.data || [];
      renderSources();
    }
  };
  state.ws.onclose = () => {
    clearInterval(state.ws?.heartbeat);
    setSocketStatus("RECONNECTING", "error");
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = setTimeout(connectWebSocket, 2500);
  };
  state.ws.onerror = () => setSocketStatus("CONNECTION ISSUE", "error");
}

function tickClock() {
  $("utcClock").textContent = new Date().toLocaleTimeString("en-GB", { timeZone: "UTC", hour12: false }) + " UTC";
}

$("exchangeFilter").addEventListener("change", renderEvents);
$("sideFilter").addEventListener("change", renderEvents);
$("exportCsv").addEventListener("click", () => {
  const params = new URLSearchParams();
  const exchange = $("exchangeFilter").value;
  const side = $("sideFilter").value;
  params.set("symbol", "BTCUSDT");
  if (exchange !== "all") params.set("exchange", exchange);
  if (side !== "all") params.set("side", side);
  location.href = "/api/export.csv?" + params.toString();
});
window.addEventListener("resize", drawActivityChart);
tickClock();
setInterval(tickClock, 1000);
loadInitialEvents();
refreshHealth();
refreshActivity();
connectWebSocket();
setInterval(refreshHealth, 10000);
setInterval(refreshActivity, 15000);
