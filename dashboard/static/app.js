"use strict";

// Read-only dashboard client. Receives one full "snapshot" and then batched "update"
// messages over a WebSocket. All server data is rendered with textContent only.

const STALE_NODE_SECONDS = 10;
const STALE_CARD_SECONDS = 10;
const MAX_EVENT_ROWS = 60;
const MAX_ORDER_ROWS = 50;
const WATCHDOG_MS = 6000;
const KEY_VARS = {
  demo: "BYBIT_DEMO_API_KEY / BYBIT_DEMO_API_SECRET",
  testnet: "BYBIT_TESTNET_API_KEY / BYBIT_TESTNET_API_SECRET",
  mainnet: "BYBIT_API_KEY / BYBIT_API_SECRET",
};
const CLOSED = new Set(["DENIED", "REJECTED", "CANCELED", "EXPIRED", "FILLED"]);

const store = {
  status: null,
  statusAt: 0, // performance.now() when `status` arrived
  instruments: new Map(),
  accounts: new Map(),
  positions: new Map(),
  orders: new Map(),
  events: [],
  wsOpen: false,
};
const cards = new Map(); // instrument_id -> { el, refs, chart, series, lastMid }
const tzShift = -new Date().getTimezoneOffset() * 60; // chart times are UTC; show local time

// ---------------------------------------------------------------- DOM helpers

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") el.className = v;
      else if (v !== null && v !== undefined) el.setAttribute(k, v);
    }
  }
  for (const c of children) {
    if (c === null || c === undefined) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function setText(el, text) {
  const value = text === null || text === undefined ? "-" : String(text);
  if (el.textContent !== value) el.textContent = value;
}

function setBadge(el, text, cls) {
  setText(el, text);
  el.className = "badge " + cls;
}

// ----------------------------------------------------------------- formatting

function group(intPart) {
  return intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function fmt(value) {
  if (value === null || value === undefined || value === "") return "-";
  const s = String(value);
  const m = /^(-?)(\d+)(\.\d+)?$/.exec(s);
  if (!m) return s;
  return m[1] + group(m[2]) + (m[3] || "");
}

function fmtMoney(money) {
  if (!money) return "-";
  return fmt(money.amount) + " " + money.currency;
}

function fmtPct(rate) {
  const n = Number(rate);
  if (!Number.isFinite(n)) return "-";
  return (n * 100).toFixed(4) + "%";
}

function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "-";
  const s = Math.max(0, Math.round(seconds));
  const hh = Math.floor(s / 3600);
  const mm = Math.floor((s % 3600) / 60);
  const ss = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return hh > 0 ? `${hh}:${pad(mm)}:${pad(ss)}` : `${mm}:${pad(ss)}`;
}

function fmtAge(seconds) {
  if (seconds === null || seconds === undefined) return "never";
  if (seconds < 10) return seconds.toFixed(1) + " s ago";
  if (seconds < 120) return Math.round(seconds) + " s ago";
  return fmtDuration(seconds) + " ago";
}

function fmtTime(tsSeconds) {
  if (!tsSeconds) return "-";
  return new Date(tsSeconds * 1000).toLocaleTimeString([], { hour12: false });
}

function sideClass(side) {
  return side ? "side-" + String(side).toLowerCase() : "";
}

function pnlClass(amount) {
  const n = Number(amount);
  if (!Number.isFinite(n) || n === 0) return "";
  return n > 0 ? "pos" : "neg";
}

function splitInstrument(id) {
  const dot = id.lastIndexOf(".");
  return dot > 0 ? [id.slice(0, dot), id.slice(dot + 1)] : [id, ""];
}

// ---------------------------------------------------------------- instruments

function ensureCard(id) {
  let card = cards.get(id);
  if (card) return card;
  const [symbol, venue] = splitInstrument(id);
  const refs = {
    age: h("span", { class: "age" }, "-"),
    mid: h("div", { class: "mid" }, "-"),
    bid: h("span", { class: "bid" }, "-"),
    ask: h("span", { class: "ask" }, "-"),
    spread: h("span", null, "-"),
    last: h("div", { class: "v" }, "-"),
    mark: h("div", { class: "v" }, "-"),
    index: h("div", { class: "v" }, "-"),
    funding: h("div", { class: "v" }, "-"),
    next: h("div", { class: "v" }, "-"),
    chart: h("div", { class: "chart" }),
  };
  const kv = (label, el) => h("div", null, h("div", { class: "k" }, label), el);
  const el = h(
    "article",
    { class: "card", "data-id": id },
    h("div", { class: "card-head" }, h("h3", null, symbol), h("span", { class: "venue" }, venue), refs.age),
    h(
      "div",
      { class: "price-row" },
      refs.mid,
      h("div", { class: "bidask" }, h("span", null, "bid ", refs.bid), h("span", null, "ask ", refs.ask)),
      h("div", { class: "bidask" }, h("span", null, "spread ", refs.spread)),
    ),
    h(
      "div",
      { class: "kv" },
      kv("Last trade", refs.last),
      kv("Mark", refs.mark),
      kv("Index", refs.index),
      kv("Funding", refs.funding),
      kv("Next funding", refs.next),
    ),
    refs.chart,
  );
  const chart = LightweightCharts.createChart(refs.chart, {
    autoSize: true,
    layout: {
      background: { type: "solid", color: "transparent" },
      textColor: "#7d8795",
      attributionLogo: true,
    },
    grid: { vertLines: { color: "#1a212c" }, horzLines: { color: "#1a212c" } },
    rightPriceScale: { borderColor: "#232b38" },
    timeScale: { borderColor: "#232b38", timeVisible: true, secondsVisible: true },
    crosshair: { mode: 0 },
  });
  const series = chart.addSeries(LightweightCharts.LineSeries, {
    color: "#4da3ff",
    lineWidth: 2,
    priceLineVisible: true,
    lastValueVisible: true,
  });
  card = { id, el, refs, chart, series, lastMid: null, lastTime: null, nextFundingTs: null, ageBase: null, ageAt: 0 };
  cards.set(id, card);
  // Keep the cards sorted by instrument ID.
  const container = document.getElementById("instruments");
  const sorted = [...cards.keys()].sort();
  const index = sorted.indexOf(id);
  container.insertBefore(el, container.children[index] || null);
  return card;
}

function applyInstrument(view, replaceHistory) {
  const card = ensureCard(view.instrument_id);
  const r = card.refs;
  const q = view.quote;
  if (view.mid !== null && view.mid !== undefined) {
    const mid = Number(view.mid);
    if (card.lastMid !== null && mid !== card.lastMid) {
      r.mid.classList.toggle("up", mid > card.lastMid);
      r.mid.classList.toggle("down", mid < card.lastMid);
    }
    card.lastMid = mid;
    setText(r.mid, fmt(view.mid));
  }
  if (q) {
    setText(r.bid, fmt(q.bid) + (q.bid_size ? " x " + q.bid_size : ""));
    setText(r.ask, fmt(q.ask) + (q.ask_size ? " x " + q.ask_size : ""));
  }
  setText(
    r.spread,
    view.spread === null || view.spread === undefined
      ? "-"
      : view.spread + (view.spread_bps !== null && view.spread_bps !== undefined ? ` (${view.spread_bps} bps)` : ""),
  );
  if (view.trade) {
    setText(r.last, `${fmt(view.trade.price)} x ${view.trade.size ?? "?"} ${view.trade.side ?? ""}`.trim());
  }
  if (view.mark) setText(r.mark, fmt(view.mark.value));
  if (view.index) setText(r.index, fmt(view.index.value));
  if (view.funding) {
    const f = view.funding;
    const interval = f.interval_min ? ` / ${f.interval_min / 60}h` : "";
    setText(r.funding, fmtPct(f.rate) + interval);
    card.nextFundingTs = f.next_funding_ts;
  }
  card.ageBase = view.age_s;
  card.ageAt = performance.now();

  if (replaceHistory) {
    const data = view.history.map(([t, v]) => ({ time: t + tzShift, value: v }));
    card.series.setData(data);
    card.lastTime = data.length ? data[data.length - 1].time : null;
    card.chart.timeScale().scrollToRealTime();
  } else if (view.points) {
    for (const [t, v] of view.points) {
      const time = t + tzShift;
      // The server re-sends the last delivered bucket; the chart throws on older times.
      if (card.lastTime !== null && time < card.lastTime) continue;
      card.series.update({ time, value: v });
      card.lastTime = time;
    }
  }
}

function safeApplyInstrument(view, replaceHistory) {
  // A chart error must never drop the rest of the message (accounts, orders, events...).
  try {
    applyInstrument(view, replaceHistory);
  } catch (err) {
    console.error("instrument update failed", err);
  }
}

// --------------------------------------------------------------------- panels

function emptyState(...parts) {
  return h("div", { class: "empty" }, ...parts);
}

function keysHint() {
  const env = store.status ? store.status.environment : "demo";
  return h(
    "span",
    null,
    "Data-only mode: add ",
    h("code", null, KEY_VARS[env] || KEY_VARS.demo),
    " to ",
    h("code", null, ".env"),
    " and run ",
    h("code", null, "docker compose up -d node"),
    " to see account data. If keys are already set, check ",
    h("code", null, "docker compose logs node"),
    " (execution client connection).",
  );
}

function table(headers, rows) {
  const head = h("tr", null, ...headers.map(([label, num]) => h("th", { class: num ? "num" : "" }, label)));
  return h("table", null, h("thead", null, head), h("tbody", null, ...rows));
}

function td(text, cls, num) {
  return h("td", { class: [cls, num ? "num" : ""].filter(Boolean).join(" ") }, text);
}

function renderBalances() {
  const body = document.querySelector("#panel-balances .body");
  const accounts = [...store.accounts.values()];
  if (accounts.length === 0) {
    body.replaceChildren(emptyState(keysHint()));
    return;
  }
  const blocks = [];
  for (const acct of accounts) {
    const rows = acct.balances.map((b) =>
      h("tr", null, td(b.currency, "txt"), td(fmt(b.total), "", true), td(fmt(b.locked), "", true), td(fmt(b.free), "", true)),
    );
    const meta = [acct.account_type, "source: " + acct.source, "updated " + fmtTime(acct.updated)]
      .filter(Boolean)
      .join(" · ");
    blocks.push(
      h("div", { class: "account-head" }, h("strong", null, acct.account_id), "  ", meta),
      rows.length
        ? table([["Currency"], ["Total", 1], ["Locked", 1], ["Free", 1]], rows)
        : emptyState("Account has no balances reported."),
    );
    if (acct.margins && acct.margins.length) {
      const mrows = acct.margins.map((m) =>
        h("tr", null, td(m.currency, "txt"), td(m.instrument_id || "account", "txt"), td(fmt(m.initial), "", true), td(fmt(m.maintenance), "", true)),
      );
      blocks.push(table([["Margin ccy"], ["Scope"], ["Initial", 1], ["Maintenance", 1]], mrows));
    }
  }
  body.replaceChildren(...blocks);
}

function renderPositions() {
  const body = document.querySelector("#panel-positions .body");
  const positions = [...store.positions.values()].sort((a, b) => a.position_id.localeCompare(b.position_id));
  if (positions.length === 0) {
    const connected = store.accounts.size > 0;
    body.replaceChildren(
      emptyState(connected ? "No open positions." : "No account connected (data-only mode): positions are not reconciled."),
    );
    return;
  }
  const rows = positions.map((p) => {
    const upnl = p.unrealized_pnl;
    const inst = store.instruments.get(p.instrument_id);
    const ref = inst && inst.mark ? inst.mark.value : inst ? inst.mid : null;
    return h(
      "tr",
      null,
      td(p.instrument_id, "txt"),
      td(p.side || "-", sideClass(p.side)),
      td(fmt(p.quantity), "", true),
      td(fmt(p.avg_px_open), "", true),
      td(fmt(ref), "", true),
      td(upnl ? fmtMoney(upnl) + (upnl.source === "event" ? " *" : "") : "-", upnl ? pnlClass(upnl.amount) : "", true),
      td(p.strategy_id || "-", "txt"),
    );
  });
  body.replaceChildren(
    table([["Instrument"], ["Side"], ["Qty", 1], ["Avg entry", 1], ["Mark/mid", 1], ["Unrealized PnL", 1], ["Strategy"]], rows),
    h("div", { class: "empty" }, "uPnL is estimated from the live mark/mid for linear contracts; * = last value reported by the node."),
  );
}

function renderOrders() {
  const body = document.querySelector("#panel-orders .body");
  const orders = [...store.orders.values()]
    .sort((a, b) => Number(CLOSED.has(a.status)) - Number(CLOSED.has(b.status)) || b.updated - a.updated)
    .slice(0, MAX_ORDER_ROWS);
  if (orders.length === 0) {
    body.replaceChildren(
      emptyState(
        store.accounts.size > 0
          ? "No orders. This node never places orders; orders appear only if a strategy you add submits them."
          : "No account connected (data-only mode) and this node places no orders.",
      ),
    );
    return;
  }
  const rows = orders.map((o) =>
    h(
      "tr",
      null,
      td(fmtTime(o.updated), "txt"),
      td(o.instrument_id || "-", "txt"),
      td(o.side || "-", sideClass(o.side)),
      td(o.order_type || "-", "txt"),
      td(fmt(o.quantity), "", true),
      td(fmt(o.filled_qty), "", true),
      td(fmt(o.price ?? o.trigger_price), "", true),
      td(o.avg_px ? fmt(o.avg_px) : "-", "", true),
      td(o.status, o.status === "FILLED" ? "status-filled" : CLOSED.has(o.status) ? "status-closed" : "status-open"),
      td(o.reason || "", "txt"),
    ),
  );
  body.replaceChildren(
    table(
      [["Updated"], ["Instrument"], ["Side"], ["Type"], ["Qty", 1], ["Filled", 1], ["Price", 1], ["Avg fill", 1], ["Status"], ["Reason"]],
      rows,
    ),
  );
}

function renderEvents() {
  const body = document.querySelector("#panel-events .body");
  if (store.events.length === 0) {
    body.replaceChildren(
      emptyState("No order, fill or position events yet. They appear here when the node's account (API keys) reports activity."),
    );
    return;
  }
  const rows = store.events
    .slice(-MAX_EVENT_ROWS)
    .reverse()
    .map((e) =>
      h(
        "tr",
        null,
        td(fmtTime(e.ts), "txt"),
        td(e.kind, "txt"),
        td(e.event, "txt"),
        td(e.instrument_id || "-", "txt"),
        td(e.side || "-", sideClass(e.side)),
        td(fmt(e.quantity), "", true),
        td(fmt(e.price), "", true),
        td(e.status || "", "txt"),
        td(e.detail || "", "txt"),
      ),
    );
  body.replaceChildren(
    table([["Time"], ["Kind"], ["Event"], ["Instrument"], ["Side"], ["Qty", 1], ["Price", 1], ["Status"], ["Detail"]], rows),
  );
}

// --------------------------------------------------------------------- header

function nodeAgeNow() {
  const s = store.status;
  if (!s || s.node_age_s === null || s.node_age_s === undefined) return null;
  return s.node_age_s + (performance.now() - store.statusAt) / 1000;
}

function renderHeader() {
  const s = store.status;
  const topbar = document.getElementById("topbar");
  const env = s ? s.environment : null;
  const envBadge = document.getElementById("env-badge");
  if (env) {
    setBadge(envBadge, env === "mainnet" ? "MAINNET - REAL FUNDS" : env.toUpperCase(), "badge-" + env);
  } else {
    setBadge(envBadge, "ENV ?", "badge-muted");
  }
  topbar.classList.toggle("mainnet", env === "mainnet");

  const mode = document.getElementById("mode-badge");
  if (s) setBadge(mode, s.mode, s.mode === "DATA+ACCOUNT" ? "badge-ok" : "badge-muted");
  else setBadge(mode, "MODE ?", "badge-muted");

  const conn = document.getElementById("conn-badge");
  if (!store.wsOpen) setBadge(conn, "disconnected", "badge-bad");
  else if (s && !s.redis_connected) setBadge(conn, "redis down", "badge-bad");
  else setBadge(conn, "live", "badge-ok");

  const nodeBadge = document.getElementById("node-badge");
  const age = nodeAgeNow();
  if (!s || age === null) {
    setBadge(nodeBadge, "node: never seen", "badge-warn");
  } else if (age > STALE_NODE_SECONDS || !store.wsOpen) {
    setBadge(nodeBadge, "node: " + fmtAge(age) + " - STALE", "badge-warn");
  } else {
    setBadge(nodeBadge, "node: " + fmtAge(age), "badge-ok");
  }

  renderBanner(age);
}

function renderBanner(age) {
  const s = store.status;
  const banner = document.getElementById("banner");
  let text = null;
  let bad = false;
  if (!store.wsOpen) {
    text = "Lost connection to the dashboard server - reconnecting...";
    bad = true;
  } else if (s && !s.redis_connected) {
    text = "The dashboard cannot reach Redis" + (s.redis_error ? " (" + s.redis_error + ")" : "") + ". Retrying...";
    bad = true;
  } else if (s && s.streams === 0) {
    text = s.msgbus_streams
      ? "No node message bus streams found in Redis yet. Is the node running? (docker compose logs node)"
      : "MSGBUS_STREAMS=false: the node publishes no message bus streams, so there is no live data. Set it to true in .env and recreate the node.";
  } else if (age !== null && age > STALE_NODE_SECONDS) {
    text = "Node is stale: nothing received from it for " + fmtAge(age).replace(" ago", "") + ". Data shown may be out of date.";
  }
  banner.hidden = text === null;
  banner.classList.toggle("bad", bad);
  if (text !== null) setText(banner, text);
}

function renderTick() {
  setText(document.getElementById("clock"), new Date().toLocaleString([], { hour12: false }));
  const now = performance.now();
  for (const card of cards.values()) {
    let age = null;
    if (card.ageBase !== null && card.ageBase !== undefined) age = card.ageBase + (now - card.ageAt) / 1000;
    const stale = age === null || age > STALE_CARD_SECONDS || !store.wsOpen;
    card.el.classList.toggle("stale", stale);
    setText(card.refs.age, age === null ? "no data" : fmtAge(age));
    if (card.nextFundingTs) {
      const left = card.nextFundingTs - Date.now() / 1000;
      setText(card.refs.next, left > 0 ? "in " + fmtDuration(left) : "due");
    }
  }
  renderHeader();
}

// ------------------------------------------------------------------ messages

function setStatus(status) {
  store.status = status;
  store.statusAt = performance.now();
}

function onSnapshot(msg) {
  setStatus(msg.status);
  store.instruments.clear();
  for (const view of Object.values(msg.instruments)) {
    store.instruments.set(view.instrument_id, view);
    safeApplyInstrument(view, true);
  }
  store.accounts = new Map(msg.accounts.map((a) => [a.account_id, a]));
  store.positions = new Map(msg.positions.map((p) => [p.position_id, p]));
  store.orders = new Map(msg.orders.map((o) => [o.client_order_id, o]));
  store.events = msg.events;
  renderBalances();
  renderPositions();
  renderOrders();
  renderEvents();
  renderTick();
}

function onUpdate(msg) {
  setStatus(msg.status);
  for (const view of Object.values(msg.instruments)) {
    const previous = store.instruments.get(view.instrument_id) || {};
    store.instruments.set(view.instrument_id, { ...previous, ...view });
    safeApplyInstrument(view, false);
  }
  let accounts = false;
  let positions = msg.positions.length > 0 || msg.removed.positions.length > 0;
  let orders = msg.orders.length > 0 || msg.removed.orders.length > 0;
  for (const a of msg.accounts) {
    store.accounts.set(a.account_id, a);
    accounts = true;
  }
  for (const p of msg.positions) store.positions.set(p.position_id, p);
  for (const id of msg.removed.positions) store.positions.delete(id);
  for (const o of msg.orders) store.orders.set(o.client_order_id, o);
  for (const id of msg.removed.orders) store.orders.delete(id);
  if (msg.events.length) {
    store.events.push(...msg.events);
    if (store.events.length > 300) store.events.splice(0, store.events.length - 300);
  }
  if (accounts) {
    renderBalances();
    positions = true; // empty-state wording depends on whether an account is known
    orders = true;
  }
  if (positions) renderPositions();
  if (orders) renderOrders();
  if (msg.events.length) renderEvents();
  renderTick();
}

// ----------------------------------------------------------------- websocket

let socket = null;
let retryMs = 1000;
let watchdog = null;

function armWatchdog() {
  clearTimeout(watchdog);
  watchdog = setTimeout(() => {
    if (socket) socket.close(); // the server sends at least one message per second
  }, WATCHDOG_MS);
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  socket = new WebSocket(`${scheme}://${location.host}/ws`);
  socket.onopen = () => {
    store.wsOpen = true;
    retryMs = 1000;
    armWatchdog();
    renderTick();
  };
  socket.onmessage = (event) => {
    armWatchdog();
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    if (msg.type === "snapshot") onSnapshot(msg);
    else if (msg.type === "update") onUpdate(msg);
  };
  socket.onclose = () => {
    clearTimeout(watchdog);
    store.wsOpen = false;
    socket = null;
    renderTick();
    setTimeout(connect, retryMs);
    retryMs = Math.min(retryMs * 2, 10000);
  };
  socket.onerror = () => {
    if (socket) socket.close();
  };
}

renderBalances();
renderPositions();
renderOrders();
renderEvents();
renderTick();
setInterval(renderTick, 1000);
connect();
