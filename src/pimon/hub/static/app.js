"use strict";

// ---------------------------------------------------------------- helpers

const $ = (sel, root = document) => root.querySelector(sel);
const view = $("#view");
const tooltip = $("#tooltip");

const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const dash = "—";

function fmtBytes(n, digits = 1) {
  if (!isNum(n)) return dash;
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (Math.abs(n) >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i === 0 ? 0 : digits)} ${units[i]}`;
}
const fmtRate = (n) => (isNum(n) ? `${fmtBytes(n)}/s` : dash);
const fmtPct = (n, d = 1) => (isNum(n) ? `${n.toFixed(d)}%` : dash);
const fmtTemp = (n) => (isNum(n) ? `${n.toFixed(1)} °C` : dash);
const fmtMhz = (n) => (isNum(n) ? `${Math.round(n)} MHz` : dash);
const fmtVolts = (n) => (isNum(n) ? `${n.toFixed(3)} V` : dash);
const fmtDbm = (n) => (isNum(n) ? `${n.toFixed(0)} dBm` : dash);
const fmtNum = (n, d = 2) => (isNum(n) ? n.toFixed(d) : dash);

function fmtDuration(s) {
  if (!isNum(s)) return dash;
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  return `${m}m`;
}
function fmtAgo(ts) {
  if (!isNum(ts)) return "never";
  const s = Date.now() / 1000 - ts;
  if (s < 5) return "just now";
  return s < 60 ? `${Math.round(s)}s ago` : `${fmtDuration(s)} ago`;
}
const fmtTime = (ts) => (isNum(ts) ? new Date(ts * 1000).toLocaleString() : dash);
const fmtClock = (ts, withDate) =>
  new Date(ts * 1000).toLocaleString([], withDate
    ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }
    : { hour: "2-digit", minute: "2-digit" });

// Status is never colour alone: every use renders a dot *and* a text label.
const STATUS_LABEL = { good: "OK", warning: "Warning", serious: "High", critical: "Critical", offline: "Offline" };
function badge(status, label) {
  return `<span class="badge s-${status}"><span class="dot" aria-hidden="true"></span>${esc(label ?? STATUS_LABEL[status])}</span>`;
}
function tempStatus(c) {
  if (!isNum(c)) return null;
  // Pi 4 firmware starts soft-throttling at 80 °C and hard-limits at 85 °C.
  return c < 60 ? "good" : c < 70 ? "warning" : c < 80 ? "serious" : "critical";
}
function usageStatus(p) {
  if (!isNum(p)) return null;
  return p < 75 ? "good" : p < 90 ? "warning" : p < 97 ? "serious" : "critical";
}

// Who the dashboard is signed in as. The hub enforces roles on every request;
// this only hides what the role can't do anyway.
let me = { user: null, role: null, via: null };
const isAdmin = () => me.role === "admin";

async function loadMe() {
  try { me = await api("/api/me"); } catch { /* older hub: no roles */ }
  document.body.classList.remove("role-viewer", "role-operator", "role-admin", "role-none");
  document.body.classList.add(`role-${me.role || "none"}`);
  const via = me.via === "local" ? " (local login)" : "";
  $("#whoami").textContent = me.user ? `${me.user} · ${me.role}${via}` : "";
  $("#whoami").title = me.via === "proxy" ? "Signed in through the front door" : "";
}

// Behind the front door an expired Authelia session turns API calls into a
// plain 401: reload, and NGINX sends the browser to the sign-in page. Not more
// than once in 30 s, so a hub-side 401 can't cause a reload loop.
function reauthIfLapsed(resp) {
  if (resp.status !== 401 || me.via !== "proxy") return;
  const last = Number(sessionStorage.getItem("pimon.reauth") || 0);
  if (Date.now() - last < 30000) return;
  sessionStorage.setItem("pimon.reauth", String(Date.now()));
  location.reload();
}

// The dashboard build this page was loaded with. After a deploy the hub sends
// a different one: offer a reload, since an open page keeps running old code.
let uiBuild = null;
function checkUiBuild(resp) {
  const b = resp.headers.get("X-Pimon-UI");
  if (!b) return;
  if (uiBuild === null) { uiBuild = b; return; }
  if (b === uiBuild || $("#ui-update")) return;
  const bar = document.createElement("div");
  bar.id = "ui-update";
  bar.setAttribute("role", "status");
  bar.innerHTML = `pimon was updated on the hub. <button type="button" class="btn primary">Reload</button> <span class="muted">to use the new version</span>`;
  bar.querySelector("button").addEventListener("click", () => location.reload());
  document.body.prepend(bar);
}

async function api(path) {
  const resp = await fetch(path, { headers: { Accept: "application/json" } });
  checkUiBuild(resp);
  if (!resp.ok) {
    reauthIfLapsed(resp);
    throw new Error(`${resp.status} ${resp.statusText} for ${path}`);
  }
  return resp.json();
}

// ---------------------------------------------------------------- theme

(function initTheme() {
  const saved = localStorage.getItem("pimon.theme");
  if (saved) document.documentElement.dataset.theme = saved;
  $("#theme-toggle").addEventListener("click", () => {
    const current = document.documentElement.dataset.theme
      || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    localStorage.setItem("pimon.theme", next);
    rerenderCharts();
  });
})();

// ---------------------------------------------------------------- router / polling

let pollTimer = null;
let pollInterval = 5000;
let current = null; // { kind: "fleet" } | { kind: "node", name } | { kind: "service", name, svc }
let leaveTarget = null;

const hasUnsavedEdits = () => [...document.querySelectorAll("#svc-root .dirty")].some((d) => d.textContent);

function route() {
  const hash = location.hash || "#/";
  if (current?.kind === "service" && hasUnsavedEdits() && hash !== leaveTarget) {
    // Put the URL back and ask on the page rather than with a blocking dialog.
    leaveTarget = hash;
    history.replaceState(null, "", `#/node/${encodeURIComponent(current.name)}/service/${current.svc}`);
    showLeaveWarning();
    return;
  }
  leaveTarget = null;
  clearTimeout(pollTimer);
  hideTooltip();
  if (current?.kind === "map") mapTeardown();
  const sm = hash.match(/^#\/node\/([^/]+)\/service\/([a-z0-9_-]+)$/);
  const um = hash.match(/^#\/node\/([^/]+)\/updates$/);
  const om = hash.match(/^#\/node\/([^/]+)\/os$/);
  const xm = hash.match(/^#\/node\/([^/]+)\/stress$/);
  const wm = hash.match(/^#\/node\/([^/]+)\/image$/);
  const fm = hash.match(/^#\/node\/([^/]+)\/wifi$/);
  const km_ = hash.match(/^#\/node\/([^/]+)\/kismet$/);
  const tm = hash.match(/^#\/node\/([^/]+)\/wtools$/);
  const pm = hash.match(/^#\/node\/([^/]+)\/capture$/);
  const rm = hash.match(/^#\/node\/([^/]+)\/router$/);
  const cm = hash === "#/cluster";
  const ufm = hash.match(/^#\/units(?:\/([^/]+))?$/);
  const mpm = hash.match(/^#\/map(?:\/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(\d+(?:\.\d+)?))?$/);
  const mpo = hash.match(/^#\/map\/on\/([^/]+)\/(maps_[A-Za-z0-9._-]+)$/);
  const im = hash.match(/^#\/catalogue\/([a-z0-9-]+)$/);
  const m = hash.match(/^#\/node\/([^/]+)$/);
  current = sm ? { kind: "service", name: decodeURIComponent(sm[1]), svc: sm[2] }
    : um ? { kind: "updates", name: decodeURIComponent(um[1]) }
      : om ? { kind: "os", name: decodeURIComponent(om[1]) }
        : xm ? { kind: "stress", name: decodeURIComponent(xm[1]) }
          : wm ? { kind: "image", name: decodeURIComponent(wm[1]) }
          : fm ? { kind: "wifi", name: decodeURIComponent(fm[1]) }
          : km_ ? { kind: "kismet", name: decodeURIComponent(km_[1]) }
          : tm ? { kind: "wtools", name: decodeURIComponent(tm[1]) }
          : pm ? { kind: "capture", name: decodeURIComponent(pm[1]) }
          : rm ? { kind: "router", name: decodeURIComponent(rm[1]) }
          : hash === "#/images" ? { kind: "images" }
          : hash === "#/catalogue" ? { kind: "catalogue" }
          : im ? { kind: "catalogue-item", name: im[1] }
          : cm ? { kind: "cluster" }
          : ufm ? { kind: "units", name: ufm[1] ? decodeURIComponent(ufm[1]) : null }
          : mpm ? { kind: "map", at: mpm[1] ? { lat: Number(mpm[1]), lon: Number(mpm[2]), zoom: Number(mpm[3]) } : null }
          : mpo ? { kind: "map", at: null, open: `${decodeURIComponent(mpo[1])}|${mpo[2]}` }
      : m ? { kind: "node", name: decodeURIComponent(m[1]) } : { kind: "fleet" };
  svcCards.node = null;
  chartState.clear();
  lastHistoryFetch = 0;
  view.innerHTML = "";
  tick();
}
window.addEventListener("hashchange", route);
window.addEventListener("beforeunload", (ev) => {
  if (current?.kind === "service" && hasUnsavedEdits()) { ev.preventDefault(); ev.returnValue = ""; }
});

async function tick() {
  const token = current;
  try {
    if (current.kind === "fleet") await renderFleet();
    else if (current.kind === "service") await renderServicePage(current.name, current.svc);
    else if (current.kind === "updates") await renderUpdatesPage(current.name);
    else if (current.kind === "os") await renderOsPage(current.name);
    else if (current.kind === "stress") await renderStressPage(current.name);
    else if (current.kind === "image") await renderWritePage(current.name);
    else if (current.kind === "wifi") await renderWifiPage(current.name);
    else if (current.kind === "kismet") await renderKismetPage(current.name);
    else if (current.kind === "wtools") await renderWToolsPage(current.name);
    else if (current.kind === "capture") await renderCapturePage(current.name);
    else if (current.kind === "router") await renderRouterPage(current.name);
    else if (current.kind === "images") await renderImagesPage();
    else if (current.kind === "cluster") await renderClusterPage();
    else if (current.kind === "units") await renderUnitsPage(current.name);
    else if (current.kind === "catalogue") await renderCataloguePage();
    else if (current.kind === "catalogue-item") await renderCatalogueItem(current.name);
    else if (current.kind === "map") await renderMapPage();
    else await renderNode(current.name);
    $("#last-refresh").textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    $("#last-refresh").textContent = `Refresh failed: ${err.message}`;
  }
  if (token === current) pollTimer = setTimeout(tick, pollInterval);
}

function setCrumbs(html) { $("#crumbs").innerHTML = html; }

// ---------------------------------------------------------------- fleet view

function meter(label, value, fmt = fmtPct) {
  const w = isNum(value) ? Math.max(0, Math.min(100, value)) : 0;
  return `<div class="meter"><span class="muted">${esc(label)}</span>
    <div class="track" role="meter" aria-label="${esc(label)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${isNum(value) ? value.toFixed(1) : ""}"><div class="fill" style="width:${w}%"></div></div>
    <span class="val">${fmt(value)}</span></div>`;
}

function nodeBadges(n) {
  const out = [n.online ? badge("good", "Online") : badge("offline", "Offline")];
  const ts = tempStatus(n.soc_c);
  if (ts && ts !== "good") out.push(badge(ts, `Temp ${fmtTemp(n.soc_c)}`));
  const th = n.throttled;
  if (th?.active) out.push(badge("critical", "Throttling now"));
  else if (th?.occurred) out.push(badge("warning", "Throttled since boot"));
  if (n.failed_units > 0) {
    const names = (n.failed_unit_names || []).join(", ");
    out.push(`<span title="${esc(names)}">${badge("serious", `${n.failed_units} failed unit${n.failed_units > 1 ? "s" : ""}`)}</span>`);
  }
  if (n.reboot_required) out.push(badge("warning", "Reboot required"));
  if (n.updates > 0) out.push(`<span class="badge">${n.updates} update${n.updates > 1 ? "s" : ""}</span>`);
  return out.join("");
}

// ---------------------------------------------------------------- network scanner
// Discover Raspberry Pis on the local network using nmap.

const ns = { scanning: false, results: null, error: null, available: null };

async function checkScannerAvailable() {
  try {
    const data = await api("/api/scan-network/status");
    ns.available = data.available;
  } catch { ns.available = false; }
}

async function runNetworkScan(pis_only = false) {
  if (ns.scanning) return;
  ns.scanning = true;
  ns.error = null;
  drawScanPanel();
  try {
    const resp = await fetch("/api/scan-network" + (pis_only ? "?pis_only=true" : ""), {
      method: "POST",
      headers: { Accept: "application/json", "X-Csrf": "1" },
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `${resp.status} ${resp.statusText}`);
    }
    ns.results = await resp.json();
  } catch (e) {
    ns.error = e.message || "Scan failed";
  } finally {
    ns.scanning = false;
    drawScanPanel();
  }
}

// Returns the scan panel inner HTML (for inline rendering to avoid :empty flash).
function getScanPanelHtml() {
  if (ns.scanning) {
    return `<div class="scan-status"><span class="spinner"></span> Scanning network for Raspberry Pis...</div>`;
  }
  if (ns.error) {
    return `<div class="scan-status scan-error">Scan failed: ${esc(ns.error)} <button type="button" class="btn small" id="scan-clear">Clear</button></div>`;
  }
  if (!ns.results) {
    return "";
  }

  const { devices, pis_found, total_found } = ns.results;
  const pis = devices.filter((d) => d.is_pi);
  const others = devices.filter((d) => !d.is_pi);

  let html = `<div class="scan-summary">${pis_found} Pi${pis_found !== 1 ? "s" : ""} found on the network (${total_found} devices total) <button type="button" class="btn small" id="scan-clear">Clear</button></div>`;

  if (pis.length) {
    html += `<div class="scan-section"><h4>Raspberry Pis</h4><div class="scan-devices">`;
    for (const d of pis) {
      const status = d.known_as ? "known" : d.agent_port_open ? "agent" : "new";
      const statusLabel = d.known_as ? `Already added as ${esc(d.known_as)}`
        : d.agent_port_open ? "Agent responding" : "No agent";
      const addBtn = d.known_as ? ""
        : `<a href="#/cluster" class="btn small primary">Add to fleet</a>`;
      html += `<div class="scan-device scan-${status}">
        <div class="scan-device-info">
          <span class="scan-ip">${esc(d.ip)}</span>
          ${d.hostname ? `<span class="scan-host">${esc(d.hostname)}</span>` : ""}
          ${d.mac ? `<span class="scan-mac muted">${esc(d.mac)}</span>` : ""}
        </div>
        <div class="scan-device-status">
          <span class="badge s-${status === "known" ? "good" : status === "agent" ? "warning" : "offline"}">${statusLabel}</span>
          ${addBtn}
        </div>
      </div>`;
    }
    html += `</div></div>`;
  }

  if (others.length) {
    html += `<details class="scan-section"><summary class="muted">${others.length} other device${others.length !== 1 ? "s" : ""}</summary><div class="scan-devices scan-others">`;
    for (const d of others) {
      html += `<div class="scan-device">
        <span class="scan-ip">${esc(d.ip)}</span>
        ${d.hostname ? `<span class="scan-host muted">${esc(d.hostname)}</span>` : ""}
        ${d.vendor ? `<span class="scan-vendor muted">${esc(d.vendor)}</span>` : ""}
      </div>`;
    }
    html += `</div></details>`;
  }

  return html;
}

function drawScanPanel() {
  const panel = $("#scan-panel");
  if (panel) panel.innerHTML = getScanPanelHtml();
}

function wireScanPanel() {
  const btn = $("#scan-btn");
  if (btn && !btn.dataset.wired) {
    btn.dataset.wired = "1";
    btn.addEventListener("click", () => runNetworkScan($("#scan-pis-only")?.checked));
  }
  const clear = $("#scan-clear");
  if (clear && !clear.dataset.wired) {
    clear.dataset.wired = "1";
    clear.addEventListener("click", () => {
      ns.results = null;
      ns.error = null;
      drawScanPanel();
    });
  }
}

async function renderFleet() {
  setCrumbs("");
  const data = await api("/api/nodes");
  pollInterval = Math.max(2000, data.poll_interval_s * 1000);
  const nodes = data.nodes;
  const online = nodes.filter((n) => n.online).length;
  const alerts = nodes.filter((n) => n.throttled?.active || tempStatus(n.soc_c) === "critical" || n.failed_units > 0).length;
  const updates = nodes.reduce((a, n) => a + (n.updates || 0), 0);
  const failedUnits = nodes.reduce((a, n) => a + (n.failed_units || 0), 0);

  // Check if network scanning is available (nmap installed)
  if (ns.available === null) await checkScannerAvailable();

  const scanTile = ns.available && isAdmin() ? `
    <button type="button" class="stat-tile tile-action" id="scan-btn" title="Scan local network for Raspberry Pis">
      <div class="value">Scan</div><div class="label">Find Pis on network</div>
    </button>` : "";

  // Build scan panel content inline to avoid :empty CSS flash on poll refresh.
  // No admin-only class: the scan button already has the isAdmin() check.
  const scanPanelContent = getScanPanelHtml();
  if (ns.results) console.log("[scan] renderFleet: ns.results exists, panelContent length:", scanPanelContent.length);
  const tiles = `<div class="fleet-stats">
    <div class="stat-tile"><div class="value">${online}/${nodes.length}</div><div class="label">Nodes online</div></div>
    <div class="stat-tile"><div class="value">${alerts}</div><div class="label">Nodes needing attention</div></div>
    <div class="stat-tile"><div class="value">${updates}</div><div class="label">Pending package updates</div></div>
    <a class="stat-tile${failedUnits ? " tile-warn" : ""}" href="#/units"><div class="value">${failedUnits}</div><div class="label">Failed systemd units</div></a>
    ${scanTile}
  </div>
  <div id="scan-panel" class="scan-panel">${scanPanelContent}</div>`;

  if (!nodes.length) {
    view.innerHTML = tiles + `<div class="panel empty">No nodes yet. Add Pis from <a href="#/cluster">Cluster</a> with a join code, or list them under <span class="mono">nodes:</span> in hub.yaml and restart the hub.</div>`;
    wireScanPanel();  // Content already inline in tiles
    return;
  }

  const card = (n) => `
    <a class="card" href="#/node/${encodeURIComponent(n.name)}">
      <div class="card-head"><span class="name">${esc(n.name)}</span><span class="muted">${esc(n.hostname || "")}</span></div>
      <div class="sub" title="${esc(n.model || "")}">${esc(n.model || n.url)}${n.os ? " · " + esc(n.os) : ""}</div>
      ${n.online || n.last_seen ? `
        ${meter("CPU", n.cpu_percent)}
        ${meter("Memory", n.memory_percent)}
        ${meter("Disk /", n.root_disk_percent)}
        <div class="meter"><span class="muted">SoC temp</span><span>${fmtTemp(n.soc_c)}</span><span class="val muted">load ${fmtNum(n.load1)}</span></div>
        <div class="muted" style="font-size:12px">Up ${fmtDuration(n.uptime_s)}${n.online ? "" : ` · last seen ${fmtAgo(n.last_seen)}`}</div>`
        : `<div class="muted">${esc(n.last_error || "Waiting for first poll…")}</div>`}
      <div class="badges">${nodeBadges(n)}</div>
    </a>`;
  const groups = data.groups || [];
  if (!groups.length) {
    view.innerHTML = tiles + `<div class="grid">${nodes.map(card).join("")}</div>`;
    wireScanPanel();
    if (ns.results) { const p = $("#scan-panel"); console.log("[scan] DOM after render: exists:", !!p, "innerHTML.length:", p?.innerHTML?.length, "computedDisplay:", p ? getComputedStyle(p).display : "N/A"); }
    return;
  }
  // Grouped, in update order; Pis without a group last.
  const sections = [...groups, null].map((g, i) => {
    const members = nodes.filter((n) => (n.group ?? null) === g);
    if (!members.length && g === null) return "";
    const up = members.filter((n) => n.online).length;
    return `<h3 class="fleet-group">${g === null ? "Not in a group" : `<span class="cl-pos">${i + 1}</span>${esc(g)}`}
      <span class="muted">· ${up}/${members.length} online</span></h3>
      ${members.length ? `<div class="grid">${members.map(card).join("")}</div>` : `<div class="muted">No Pis in this group yet. <a href="#/cluster">Assign some</a>.</div>`}`;
  });
  view.innerHTML = tiles + sections.join("");
  wireScanPanel();  // Content already inline in tiles
  // Debug: check DOM state after render
  const panelAfter = $("#scan-panel");
  if (ns.results) console.log("[scan] after innerHTML: panel exists:", !!panelAfter, "panel.innerHTML length:", panelAfter?.innerHTML?.length, "panel display:", panelAfter ? getComputedStyle(panelAfter).display : "N/A");
}

// ---------------------------------------------------------------- failed units
//
// Every failed systemd unit across the fleet, from each agent's once-a-minute
// check. Rendered from `uf` state and only written to the page when the HTML
// changes, so the poll never closes an open log or a pending confirmation.

const uf = {
  filter: null, data: null, html: "", wired: false,
  open: new Map(), // key -> { loading, data, err }
  busy: new Set(), // keys with an action in flight
  done: new Map(), // key -> time an action succeeded (row waits for the next check)
  confirm: null, // { key, action }
  results: [], // newest first: { kind, msg, extra }
};
const ufKey = (node, unit) => `${node}|${unit}`;

// systemd's Result= for a failed unit, in words, with what to do about it.
const UNIT_RESULT = {
  "exit-code": ["Exited with an error", "The program stopped with a non-zero exit status. The log shows why."],
  signal: ["Killed by a signal", "Something killed the process (or it crashed with a signal)."],
  "core-dump": ["Crashed", "The process crashed and dumped core. Restarting may work, but it will likely happen again."],
  timeout: ["Timed out", "It did not start or stop within its time limit: often a slow disk, network or dependency."],
  "start-limit-hit": ["Gave up restarting", "It failed too many times in a row and systemd stopped retrying. Restart clears that limit first."],
  resources: ["Could not be set up", "systemd could not prepare it: a missing file, directory, user or mount. Fix that first, then restart."],
  watchdog: ["Watchdog timeout", "It stopped answering its watchdog, so systemd killed it."],
  "oom-kill": ["Out of memory", "The kernel killed it for using too much memory."],
  dependency: ["A dependency failed", "A unit it needs failed first. Fix that one, then restart this."],
  protocol: ["Start protocol error", "It did not tell systemd it was ready in the way its unit file says it would."],
  "exec-condition": ["Pre-check failed", "Its ExecCondition= check refused to let it start."],
};
const unitResult = (r) => UNIT_RESULT[r] || [r ? r : "Failed", ""];

async function renderUnitsPage(filter) {
  setCrumbs(`<a href="#/">Fleet</a> / ${filter ? `<a href="#/units">Failed units</a> / ${esc(filter)}` : "Failed units"}`);
  if (uf.filter !== filter || !$("#uf-root")) {
    Object.assign(uf, { filter, data: null, html: "", wired: false, confirm: null, results: [] });
    uf.open.clear(); uf.busy.clear(); uf.done.clear();
    view.innerHTML = `<div id="uf-root"></div>`;
  }
  uf.data = await api("/api/failed-units");
  pollInterval = 5000;
  drawUnitsPage();
}

function drawUnitsPage() {
  const root = $("#uf-root");
  if (!root || !uf.data) return;
  const now = Date.now();
  for (const [k, t] of uf.done) if (now - t > 90000) uf.done.delete(k);
  const nodes = uf.data.nodes.filter((n) => !uf.filter || n.node === uf.filter);
  const failing = nodes.filter((n) => n.units?.length);
  const total = failing.reduce((a, n) => a + n.units.length, 0);
  const unknown = nodes.filter((n) => n.units == null);
  const healthy = nodes.filter((n) => n.units && !n.units.length);

  let html = `<div class="detail-head"><h1>Failed units</h1>
    ${total ? badge("serious", `${plural(total, "unit")} on ${plural(failing.length, "Pi")}`) : badge("good", "None failed")}
    <span class="spacer"></span><span class="muted">Each Pi checks once a minute, and again straight after an action here.</span></div>`;
  if (uf.results.length) {
    html += `<div class="uf-results">${uf.results.map((r, i) => ufResult(r, i)).join("")}</div>`;
  }
  if (!nodes.length) html += `<div class="panel empty">${uf.filter ? `No Pi called ${esc(uf.filter)}.` : "No nodes yet."}</div>`;

  for (const n of failing) {
    const canAct = n.control && isAdmin();
    const head = `<h3 class="fleet-group"><a href="#/node/${enc(n.node)}">${esc(n.node)}</a>
      ${n.online ? "" : badge("offline", `Offline · last seen ${fmtAgo(n.last_seen)}`)}
      <span class="muted">· ${plural(n.units.length, "failed unit")}</span></h3>`;
    const note = !n.control ? `<div class="muted uf-note">Service control is not enabled on this Pi, so units can only be viewed here (<span class="mono">install.sh --role agent --enable-control</span> and <span class="mono">admin_token_file</span> in hub.yaml).</div>`
      : !isAdmin() ? `<div class="muted uf-note">Restarting units needs the admin role.</div>` : "";
    const rows = n.units.map((u) => ufRow(n, u, canAct)).join("");
    html += `<section class="panel wide uf-node">${head}${note}<div class="table-scroll"><table class="uf-table">
      <thead><tr><th>Unit</th><th>Why</th><th>Failed at</th><th class="num">Restarts</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div></section>`;
  }
  if (unknown.length) {
    html += `<div class="warn-box uf-unknown">${badge("warning", "Unknown")} Could not read units from ${unknown.map((n) =>
      `<a href="#/node/${enc(n.node)}">${esc(n.node)}</a>${n.online ? "" : " (offline)"}`).join(", ")}.</div>`;
  }
  if (healthy.length) {
    html += `<div class="muted uf-healthy">${badge("good", "No failed units")} ${healthy.map((n) => `<a href="#/node/${enc(n.node)}">${esc(n.node)}</a>`).join(", ")}</div>`;
  }

  if (html === uf.html) return;
  // Keep the scroll position of any log the user is reading.
  const scrolls = [...root.querySelectorAll("pre[data-scroll]")].map((p) => [p.dataset.scroll, p.scrollTop]);
  uf.html = html;
  root.innerHTML = html;
  for (const [k, top] of scrolls) {
    const p = root.querySelector(`pre[data-scroll="${CSS.escape(k)}"]`);
    if (p) p.scrollTop = top;
  }
  if (!uf.wired) { uf.wired = true; root.addEventListener("click", onUnitsClick); }
}

function ufRow(n, u, canAct) {
  const key = ufKey(n.node, u.unit);
  const [why, hint] = unitResult(u.result);
  const busy = uf.busy.has(key);
  const open = uf.open.get(key);
  const done = uf.done.has(key);
  const a = (act, label, cls = "") =>
    `<button type="button" class="btn small ${cls}" data-uf="${act}" data-node="${esc(n.node)}" data-unit="${esc(u.unit)}"${busy || done ? " disabled" : ""}>${label}</button>`;
  const actions = done ? `<span class="muted">Done; waiting for the next check…</span>`
    : busy ? `<span class="muted">Working…</span>`
      : [n.control && isAdmin() ? a("logs", open ? "Hide log" : "Log") : "",
        canAct && !u.restart_refusal ? a("restart", "Restart…", "primary") : "",
        canAct ? a("reset", "Clear…") : ""].join(" ");
  let html = `<tr class="${open ? "uf-open" : ""}">
    <td><b class="mono">${esc(u.unit)}</b>${u.description && u.description !== u.unit ? `<div class="muted">${esc(u.description)}</div>` : ""}</td>
    <td>${badge("serious", why)}${u.sub_state && u.sub_state !== "failed" ? ` <span class="muted mono">${esc(u.sub_state)}</span>` : ""}</td>
    <td>${u.failed_at ? esc(fmtTime(u.failed_at)) : dash}</td>
    <td class="num">${isNum(u.n_restarts) ? u.n_restarts : dash}</td>
    <td class="uf-actions">${actions}${canAct && u.restart_refusal && !busy && !done ? `<div class="muted uf-why">Not restarted here: ${esc(u.restart_refusal)}</div>` : ""}</td></tr>`;
  if (uf.confirm?.key === key) html += `<tr class="uf-sub"><td colspan="5">${ufConfirm(n.node, u)}</td></tr>`;
  if (open) {
    let body;
    if (open.loading) body = `<div class="muted">Loading status and log…</div>`;
    else if (open.err) body = `<div class="error-box">${esc(open.err)}</div>`;
    else {
      const d = open.data;
      body = (hint ? `<div class="muted uf-hint">${esc(hint)}</div>` : "") +
        (d.restart_refusal ? `<div class="warn-box uf-hint">${badge("warning", "No restart")} Not restarted from here: ${esc(d.restart_refusal)}.</div>` : "") +
        (d.status.fragment_path ? `<div class="muted">Unit file <span class="mono">${esc(d.status.fragment_path)}</span></div>` : "") +
        (d.status_text ? `<pre class="mono out" data-scroll="${esc(key)}|s">${esc(d.status_text)}</pre>` : "") +
        `<div class="muted uf-loghead">Log since boot (last 60 lines)</div>
        <pre class="mono out uf-log" data-scroll="${esc(key)}|j">${esc(d.journal || "No journal entries for this unit since boot.")}</pre>`;
    }
    html += `<tr class="uf-sub"><td colspan="5">${body}</td></tr>`;
  }
  return html;
}

function ufConfirm(node, u) {
  const restart = uf.confirm.action === "restart";
  const title = restart ? `Restart ${u.unit} on ${node}?` : `Clear the failure of ${u.unit} on ${node}?`;
  const body = restart
    ? `Clears its failed state and start limit, runs <span class="mono">systemctl restart</span>, then checks it is still up a few seconds later. If it fails again, the log is shown here.`
    : `Runs <span class="mono">systemctl reset-failed</span>: it stops being listed as failed, but nothing is started. Use it for a one-off failure you have already dealt with.`;
  return `<div class="confirm-bar" role="alertdialog">
    <div class="confirm-text"><b>${esc(title)}</b><div class="muted">${body}</div></div>
    <div class="confirm-btns"><button type="button" class="btn primary go" data-uf="go">${restart ? "Restart" : "Clear"}</button>
    <button type="button" class="btn cancel" data-uf="cancel">Cancel</button></div></div>`;
}

function ufResult(r, i) {
  const cls = { good: "ok-box", critical: "error-box", warning: "warn-box" }[r.kind];
  const label = { good: "Done", critical: "Failed", warning: "Note" }[r.kind];
  const blocks = [];
  if (r.extra?.output) blocks.push(["Output", r.extra.output]);
  if (r.extra?.journal) blocks.push(["Log", r.extra.journal]);
  return `<div class="${cls}">${badge(r.kind, label)} <span class="msg">${esc(r.msg)}</span>
    <button type="button" class="btn small uf-dismiss" data-uf="dismiss" data-i="${i}" aria-label="Dismiss">✕</button>
    ${blocks.map(([l, t]) => `<details open><summary>${esc(l)}</summary><pre class="mono out">${esc(t)}</pre></details>`).join("")}</div>`;
}

function onUnitsClick(ev) {
  const btn = ev.target.closest("[data-uf]");
  if (!btn) return;
  const act = btn.dataset.uf;
  if (act === "dismiss") { uf.results.splice(Number(btn.dataset.i), 1); drawUnitsPage(); return; }
  if (act === "cancel") { uf.confirm = null; drawUnitsPage(); return; }
  if (act === "go") {
    const { key, action } = uf.confirm;
    uf.confirm = null;
    const [node, unit] = [key.slice(0, key.indexOf("|")), key.slice(key.indexOf("|") + 1)];
    unitAction(node, unit, action);
    return;
  }
  const { node, unit } = btn.dataset;
  const key = ufKey(node, unit);
  if (act === "logs") {
    if (uf.open.has(key)) uf.open.delete(key); else loadUnitLog(node, unit);
    drawUnitsPage();
  } else if (act === "restart" || act === "reset") {
    uf.confirm = { key, action: act };
    drawUnitsPage();
    $("#uf-root .confirm-bar .go")?.focus();
  }
}

async function loadUnitLog(node, unit) {
  const key = ufKey(node, unit);
  const entry = { loading: true };
  uf.open.set(key, entry);
  try {
    entry.data = await apiGet(`/api/nodes/${enc(node)}/units/${enc(unit)}`);
  } catch (err) {
    entry.err = err.message;
  }
  entry.loading = false;
  if (uf.open.get(key) === entry) drawUnitsPage();
}

async function unitAction(node, unit, action) {
  const key = ufKey(node, unit);
  uf.busy.add(key);
  drawUnitsPage();
  const verb = action === "restart" ? "Restarted" : "Cleared";
  try {
    const res = await apiSend("POST", `/api/nodes/${enc(node)}/units/${enc(unit)}/${action}`);
    const st = res.status;
    const state = st ? `${st.active_state}${st.sub_state && st.sub_state !== st.active_state ? ` (${st.sub_state})` : ""}` : "unloaded";
    uf.results.unshift({ kind: "good", msg: `${verb} ${unit} on ${node}: now ${state}.` });
    uf.done.set(key, Date.now());
    uf.open.delete(key);
  } catch (err) {
    const d = err.detail && typeof err.detail === "object" ? err.detail : {};
    uf.results.unshift({ kind: "critical", msg: `${action === "restart" ? "Restart" : "Clear"} of ${unit} on ${node}: ${err.message}`, extra: d });
  }
  uf.results.splice(10);
  uf.busy.delete(key);
  // Fetch the list again now: the agent re-checked its units after the action.
  clearTimeout(pollTimer);
  tick();
}

// ---------------------------------------------------------------- charts

const RANGES = [["15m", 15], ["1h", 60], ["6h", 360], ["24h", 1440], ["7d", 10080]];
let rangeMinutes = Number(localStorage.getItem("pimon.range")) || 60;

const CHARTS = [
  { id: "cpu", title: "CPU usage", series: [{ m: "cpu.percent" }], min: 0, max: 100, fmt: fmtPct },
  { id: "temp", title: "SoC temperature", series: [{ m: "thermal.soc_c" }], fmt: fmtTemp, pad: 5 },
  { id: "mem", title: "Memory used", series: [{ m: "memory.percent" }], min: 0, max: 100, fmt: fmtPct },
  { id: "load", title: "Load average (1 min)", series: [{ m: "cpu.load1" }], min: 0, fmt: (v) => fmtNum(v) },
  { id: "net", title: "Network throughput", series: [{ m: "net.rx_bps", label: "Receive" }, { m: "net.tx_bps", label: "Transmit" }], min: 0, fmt: fmtRate },
  { id: "disk", title: "Disk I/O", series: [{ m: "disk.read_bps", label: "Read" }, { m: "disk.write_bps", label: "Write" }], min: 0, fmt: fmtRate },
  { id: "arm", title: "ARM clock", series: [{ m: "clock.arm_mhz" }], min: 0, fmt: fmtMhz },
  { id: "volt", title: "Core voltage", series: [{ m: "power.core_v" }], fmt: fmtVolts, pad: 0.02 },
  { id: "wifi", title: "Wi-Fi signal", series: [{ m: "wifi.signal_dbm" }], fmt: fmtDbm, pad: 5 },
];
const HISTORY_METRICS = [...new Set(CHARTS.flatMap((c) => c.series.map((s) => s.m)))];

// id -> { spec, data, el, hovering }
const chartState = new Map();

const cssVar = (name) => getComputedStyle(document.body).getPropertyValue(name).trim();

function niceExtent(spec, values) {
  let lo = Math.min(...values), hi = Math.max(...values);
  if (spec.pad !== undefined) { lo -= spec.pad; hi += spec.pad; }
  if (spec.min !== undefined) lo = spec.min;
  if (spec.max !== undefined) hi = Math.max(spec.max, hi);
  if (hi === lo) hi = lo + 1;
  else if (spec.max === undefined) hi += (hi - lo) * 0.08;
  return [lo, hi];
}

function bisect(points, t) {
  let lo = 0, hi = points.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid][0] < t) lo = mid + 1; else hi = mid;
  }
  if (lo > 0 && Math.abs(points[lo - 1][0] - t) < Math.abs(points[lo][0] - t)) lo--;
  return points[lo];
}

function drawChart(state) {
  const { spec, data, el } = state;
  const svg = el.querySelector("svg");
  const width = svg.clientWidth || 340, height = 150;
  const series = spec.series.map((s, i) => ({ ...s, color: cssVar(`--series-${i + 1}`), points: data[s.m] || [] }));
  const all = series.flatMap((s) => s.points);
  const nowEl = el.querySelector(".now");
  if (!all.length) {
    svg.innerHTML = `<text x="${width / 2}" y="${height / 2}" text-anchor="middle" class="axis-label">Collecting data…</text>`;
    nowEl.textContent = "";
    return;
  }
  const multi = series.length > 1;
  const m = { l: 52, r: multi ? 64 : 10, t: 8, b: 20 };
  const now = Date.now() / 1000;
  const t0 = now - rangeMinutes * 60, t1 = now;
  const [lo, hi] = niceExtent(spec, all.map((p) => p[1]));
  const x = (t) => m.l + ((t - t0) / (t1 - t0)) * (width - m.l - m.r);
  const y = (v) => m.t + (1 - (v - lo) / (hi - lo)) * (height - m.t - m.b);

  let out = "";
  for (const v of [lo, (lo + hi) / 2, hi]) {
    out += `<line class="gridline" x1="${m.l}" x2="${width - m.r}" y1="${y(v)}" y2="${y(v)}"/>`;
    out += `<text class="axis-label" x="${m.l - 6}" y="${y(v) + 3.5}" text-anchor="end">${esc(spec.fmt(v))}</text>`;
  }
  const withDate = rangeMinutes > 1440;
  for (const t of [t0, (t0 + t1) / 2, t1]) {
    const anchor = t === t0 ? "start" : t === t1 ? "end" : "middle";
    out += `<text class="axis-label" x="${x(t)}" y="${height - 4}" text-anchor="${anchor}">${esc(fmtClock(t, withDate))}</text>`;
  }
  for (const s of series) {
    if (!s.points.length) continue;
    // Break the line across gaps (node offline) instead of drawing a false bridge.
    const step = s.points.length > 1 ? (s.points[s.points.length - 1][0] - s.points[0][0]) / (s.points.length - 1) : 0;
    let d = "", prev = null;
    for (const [t, v] of s.points) {
      d += `${prev === null || t - prev > Math.max(step * 3, 30) ? "M" : "L"}${x(t).toFixed(1)},${y(v).toFixed(1)}`;
      prev = t;
    }
    out += `<path class="series" d="${d}" stroke="${s.color}"/>`;
  }
  if (multi) {
    // Direct end-labels, nudged apart so series ending at similar values don't collide.
    const labels = series.filter((s) => s.points.length).map((s) => {
      const last = s.points[s.points.length - 1];
      return { text: s.label, x: x(last[0]) + 6, y: y(last[1]) + 4 };
    }).sort((a, b) => a.y - b.y);
    for (let i = 1; i < labels.length; i++) labels[i].y = Math.max(labels[i].y, labels[i - 1].y + 13);
    const overflow = labels.length ? labels[labels.length - 1].y - (height - m.b) : 0;
    for (const l of labels) {
      if (overflow > 0) l.y -= overflow;
      out += `<text class="direct-label" x="${l.x}" y="${l.y}">${esc(l.text)}</text>`;
    }
  }
  out += `<g class="hover" style="display:none"><line class="crosshair" y1="${m.t}" y2="${height - m.b}"/>${series.map((s) => `<circle class="hover-dot" r="4" fill="${s.color}"/>`).join("")}</g>`;
  out += `<rect class="hit" x="${m.l}" y="0" width="${Math.max(0, width - m.l - m.r)}" height="${height}" fill="transparent"/>`;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.innerHTML = out;

  const latest = series.map((s) => s.points[s.points.length - 1]?.[1]);
  nowEl.textContent = multi ? latest.map((v, i) => `${series[i].label} ${spec.fmt(v)}`).join(" · ") : spec.fmt(latest[0]);

  const hover = svg.querySelector(".hover");
  const hit = svg.querySelector(".hit");
  hit.addEventListener("mousemove", (ev) => {
    state.hovering = true;
    const rect = svg.getBoundingClientRect();
    const px = ((ev.clientX - rect.left) / rect.width) * width;
    const t = t0 + ((px - m.l) / (width - m.l - m.r)) * (t1 - t0);
    const picks = series.map((s) => (s.points.length ? bisect(s.points, t) : null));
    const anchor = picks.find(Boolean);
    if (!anchor) return;
    hover.style.display = "";
    hover.querySelector(".crosshair").setAttribute("x1", x(anchor[0]));
    hover.querySelector(".crosshair").setAttribute("x2", x(anchor[0]));
    hover.querySelectorAll(".hover-dot").forEach((c, i) => {
      if (!picks[i]) { c.style.display = "none"; return; }
      c.style.display = "";
      c.setAttribute("cx", x(picks[i][0]));
      c.setAttribute("cy", y(picks[i][1]));
    });
    tooltip.innerHTML = `<div class="t">${esc(fmtTime(anchor[0]))}</div>` + series.map((s, i) =>
      `<div class="row"><span class="dot" style="background:${s.color}"></span>${esc(s.label || spec.title)}: <b>${esc(spec.fmt(picks[i]?.[1]))}</b></div>`).join("");
    tooltip.hidden = false;
    const tw = tooltip.offsetWidth;
    tooltip.style.left = `${Math.min(ev.clientX + 14, window.innerWidth - tw - 8)}px`;
    tooltip.style.top = `${ev.clientY + 14}px`;
  });
  hit.addEventListener("mouseleave", () => {
    state.hovering = false;
    hover.style.display = "none";
    hideTooltip();
  });
}

function hideTooltip() { tooltip.hidden = true; }
function rerenderCharts() { for (const s of chartState.values()) if (s.data) drawChart(s); }
window.addEventListener("resize", () => { clearTimeout(window.__rz); window.__rz = setTimeout(rerenderCharts, 150); });

// ---------------------------------------------------------------- node view

function kv(rows) {
  return `<table><tbody>${rows.filter(Boolean).map(([k, v]) => `<tr><td class="k">${esc(k)}</td><td>${v}</td></tr>`).join("")}</tbody></table>`;
}
function table(headers, rows, numeric = []) {
  if (!rows.length) return `<div class="muted">None</div>`;
  const th = headers.map((h, i) => `<th class="${numeric.includes(i) ? "num" : ""}">${esc(h)}</th>`).join("");
  const body = rows.map((r) => `<tr>${r.map((c, i) => `<td class="${numeric.includes(i) ? "num" : ""}">${c}</td>`).join("")}</tr>`).join("");
  return `<div class="table-scroll"><table><thead><tr>${th}</tr></thead><tbody>${body}</tbody></table></div>`;
}
const panel = (title, body, wide = false) => `<section class="panel${wide ? " wide" : ""}"><h3>${esc(title)}</h3>${body}</section>`;

const THROTTLE_LABELS = {
  under_voltage: "Under-voltage",
  arm_freq_capped: "ARM frequency capped",
  throttled: "Throttled",
  soft_temp_limit: "Soft temperature limit",
};

function throttlePanel(th) {
  if (!th) return `<div class="muted">vcgencmd not available on this node.</div>`;
  const rows = Object.entries(THROTTLE_LABELS).map(([key, label]) => [
    esc(label),
    th.flags[key] ? badge("critical", "Active") : badge("good", "No"),
    th.flags[`${key}_occurred`] ? badge("warning", "Yes") : badge("good", "No"),
  ]);
  return table(["Condition", "Now", "Since boot"], rows) + `<div class="muted mono" style="margin-top:6px">get_throttled = ${esc(th.hex)}</div>`;
}

function ensureNodeLayout(name) {
  if ($("#node-root")?.dataset.node === name) return;
  view.innerHTML = `<div id="node-root" data-node="${esc(name)}">
    <div class="detail-head" id="node-head"></div>
    <div id="node-error"></div>
    <div id="node-services" hidden></div>
    <div class="toolbar" role="group" aria-label="Time range">
      <span class="muted">Range</span>
      ${RANGES.map(([l, mins]) => `<button type="button" class="btn" data-range="${mins}" aria-pressed="${mins === rangeMinutes}">${l}</button>`).join("")}
    </div>
    <div class="charts" id="charts">
      ${CHARTS.map((c) => `<section class="panel" id="chart-${c.id}">
        <div class="chart-title"><h2>${esc(c.title)}</h2><span class="now"></span></div>
        ${c.series.length > 1 ? `<div class="legend">${c.series.map((s, i) => `<span><span class="sw" style="background:var(--series-${i + 1})"></span>${esc(s.label)}</span>`).join("")}</div>` : ""}
        <svg class="chart" role="img" aria-label="${esc(c.title)} over time"></svg>
      </section>`).join("")}
    </div>
    <div class="panels" id="node-panels"></div>
  </div>`;
  view.querySelectorAll("[data-range]").forEach((b) => b.addEventListener("click", () => {
    rangeMinutes = Number(b.dataset.range);
    localStorage.setItem("pimon.range", rangeMinutes);
    view.querySelectorAll("[data-range]").forEach((o) => o.setAttribute("aria-pressed", String(o === b)));
    lastHistoryFetch = 0;
    clearTimeout(pollTimer);
    tick();
  }));
  for (const c of CHARTS) chartState.set(c.id, { spec: c, data: null, el: $(`#chart-${c.id}`), hovering: false });
}

let lastHistoryFetch = 0;

async function renderNode(name) {
  setCrumbs(`<a href="#/">Fleet</a> / ${esc(name)}`);
  ensureNodeLayout(name);
  const detail = await api(`/api/nodes/${encodeURIComponent(name)}`);
  const { summary: s, info, metrics: m } = detail;

  $("#node-head").innerHTML = `<h1>${esc(name)}</h1>
    <span class="muted">${esc(info?.model || s.url)}</span>
    ${nodeBadges(s)}
    <span class="spacer"></span>
    <span class="muted">${s.online ? `Up ${fmtDuration(s.uptime_s)} · poll ${fmtNum(s.latency_ms, 0)} ms` : `Last seen ${fmtAgo(s.last_seen)}`}</span>`;
  $("#node-error").innerHTML = s.last_error ? `<div class="error-box"><b>Agent unreachable:</b> ${esc(s.last_error)}</div>` : "";
  $("#node-services").hidden = !s.control;
  // Not awaited: a slow helper call must not hold up the metrics refresh.
  if (s.control) renderServiceCards(name);

  // History is coarser than live data; refresh it at most every other poll.
  if (Date.now() - lastHistoryFetch > pollInterval * 2 - 100) {
    lastHistoryFetch = Date.now();
    const hist = await api(`/api/nodes/${encodeURIComponent(name)}/history?minutes=${rangeMinutes}&metrics=${HISTORY_METRICS.join(",")}`);
    for (const state of chartState.values()) {
      const hasAny = state.spec.series.some((x) => (hist.series[x.m] || []).length);
      const anyData = Object.values(hist.series).some((v) => v.length);
      // Hide charts for readings this node never reports (e.g. no vcgencmd).
      state.el.hidden = anyData && !hasAny;
      state.data = hist.series;
      if (!state.hovering) drawChart(state);
    }
  }

  if (!m) {
    $("#node-panels").innerHTML = panel("No data yet", `<div class="muted">The hub has not received a sample from this node.</div>`, true);
    return;
  }
  $("#node-panels").innerHTML = nodePanels(info || {}, m, name);
}

function nodePanels(info, m, nodeName) {
  const parts = [];
  const rev = info.revision || {};
  const cpu = m.cpu || {};
  const mem = m.memory || {};
  const sys = m.system || {};
  const upd = sys.updates || {};

  parts.push(panel("Hardware & OS", kv([
    ["Model", esc(info.model || dash)],
    rev.board && ["Board", `${esc(rev.board)} rev ${esc(rev.pcb_revision)} · ${esc(rev.processor)} · ${esc(rev.manufacturer)}`],
    rev.memory_mb && ["Installed RAM", fmtBytes(rev.memory_mb * 1048576, 0)],
    ["Revision code", `<span class="mono">${esc(rev.code || dash)}</span>`],
    ["Serial", `<span class="mono">${esc(info.serial || dash)}</span>`],
    ["Hostname", esc(info.hostname)],
    ["OS", esc(info.os?.pretty_name)],
    ["Kernel", `<span class="mono">${esc(info.kernel?.release)}</span>`],
    ["Architecture", esc(info.architecture)],
    ["Booted", esc(fmtTime(info.boot_time))],
    info.mem_split_mb && ["Memory split", `ARM ${info.mem_split_mb.arm ?? dash} MB · GPU ${info.mem_split_mb.gpu ?? dash} MB`],
    ["Agent", `${esc(info.agent_version)} (Python ${esc(info.python)})`],
  ])));

  parts.push(panel("Firmware", kv([
    ["VideoCore firmware", `<pre class="mono" style="margin:0;white-space:pre-wrap">${esc(info.firmware || dash)}</pre>`],
    ["Bootloader EEPROM", `<pre class="mono" style="margin:0;white-space:pre-wrap">${esc(info.bootloader || dash)}</pre>`],
    info.sd_card && ["SD card", `${esc(info.sd_card.name)} · manfid ${esc(info.sd_card.manfid)} · ${esc(info.sd_card.date)}`],
    info.sd_card && ["SD CID", `<span class="mono">${esc(info.sd_card.cid)}</span>`],
  ])));

  parts.push(panel("Power & throttling", throttlePanel(m.power?.throttled) +
    (m.power?.volts ? `<div style="margin-top:10px">${table(["Rail", "Voltage"], Object.entries(m.power.volts).map(([k, v]) => [esc(k), fmtVolts(v)]), [1])}</div>` : "")));

  const ts = tempStatus(m.thermal?.soc_c);
  parts.push(panel("Thermal", kv([
    ["SoC temperature", `${fmtTemp(m.thermal?.soc_c)} ${ts ? badge(ts) : ""}`],
    ...(m.thermal?.zones || []).map((z) => [`${z.name} (${z.type})`, fmtTemp(z.temp_c)]),
    ...(m.thermal?.cooling_devices || []).map((c) => [`${c.name} (${c.type})`, `state ${esc(c.cur_state)} / ${esc(c.max_state)}`]),
    ...(m.thermal?.fans || []).map((f) => [`Fan ${f.sensor}`, `${f.rpm ?? dash} RPM`]),
  ])));

  parts.push(panel("CPU", kv([
    ["Usage", fmtPct(cpu.percent)],
    ["Load (1/5/15 min)", `${fmtNum(cpu.load?.["1m"])} / ${fmtNum(cpu.load?.["5m"])} / ${fmtNum(cpu.load?.["15m"])}`],
    cpu.freq_mhz && ["Frequency", `${fmtMhz(cpu.freq_mhz.current)} (min ${fmtMhz(cpu.freq_mhz.min)}, max ${fmtMhz(cpu.freq_mhz.max)})`],
    ["Context switches", isNum(cpu.ctx_switches_ps) ? `${Math.round(cpu.ctx_switches_ps).toLocaleString()}/s` : dash],
    ["Interrupts", isNum(cpu.interrupts_ps) ? `${Math.round(cpu.interrupts_ps).toLocaleString()}/s` : dash],
    ["Time split", Object.entries(cpu.times_percent || {}).filter(([, v]) => v > 0).map(([k, v]) => `${esc(k)} ${v.toFixed(1)}%`).join(" · ")],
  ]) + `<div style="margin-top:8px">${(cpu.per_core || []).map((v, i) => meter(`Core ${i}`, v)).join("")}</div>`));

  if (m.clocks_mhz) {
    parts.push(panel("VideoCore clocks", table(["Clock", "Frequency"],
      Object.entries(m.clocks_mhz).map(([k, v]) => [esc(k), v === 0 ? `<span class="muted">gated</span>` : fmtMhz(v)]), [1])));
  }

  parts.push(panel("Memory", kv([
    ["Used", `${fmtBytes(mem.used)} of ${fmtBytes(mem.total)} (${fmtPct(mem.percent)})`],
    ["Available", fmtBytes(mem.available)],
    ["Buffers / cache", `${fmtBytes(mem.buffers)} / ${fmtBytes(mem.cached)}`],
    ["Swap", `${fmtBytes(mem.swap?.used)} of ${fmtBytes(mem.swap?.total)} (${fmtPct(mem.swap?.percent)})`],
  ]) + meter("RAM", mem.percent) + meter("Swap", mem.swap?.percent)));

  parts.push(panel("Filesystems", table(["Mount", "Type", "Used", "Size", "Use"],
    (m.disks || []).map((d) => [
      `${esc(d.mountpoint)}${d.readonly ? ' <span class="muted">(ro)</span>' : ""}<div class="muted mono">${esc(d.device)}</div>`,
      esc(d.fstype), fmtBytes(d.used), fmtBytes(d.total),
      `${fmtPct(d.percent)} ${usageStatus(d.percent) !== "good" ? badge(usageStatus(d.percent)) : ""}`,
    ]), [2, 3, 4])));

  parts.push(panel("Disk I/O", table(["Device", "Read", "Write", "Read IOPS", "Write IOPS", "Busy"],
    (m.disk_io || []).map((d) => [
      `<span class="mono">${esc(d.device)}</span>`, fmtRate(d.read_bps), fmtRate(d.write_bps),
      fmtNum(d.read_iops, 1), fmtNum(d.write_iops, 1), fmtPct(d.busy_percent),
    ]), [1, 2, 3, 4, 5])));

  parts.push(panel("Network interfaces", table(["Interface", "State", "Addresses", "Rx", "Tx", "Rx total", "Tx total", "Errors / drops"],
    (m.network || []).filter((n) => n.name !== "lo").map((n) => [
      `<b>${esc(n.name)}</b>${n.speed_mbps ? `<div class="muted">${n.speed_mbps} Mb/s · MTU ${n.mtu}</div>` : ""}`,
      n.is_up ? badge("good", "Up") : badge("offline", "Down"),
      `<span class="mono">${n.addresses.map((a) => esc(a.address)).join("<br>")}</span>`,
      fmtRate(n.rx_bps), fmtRate(n.tx_bps), fmtBytes(n.rx_total), fmtBytes(n.tx_total),
      `${n.errors_in + n.errors_out} / ${n.drops_in + n.drops_out}`,
    ]), [3, 4, 5, 6, 7]), true));

  if ((m.wireless || []).length) {
    parts.push(panel("Wireless", table(["Interface", "Link quality", "Signal", "Noise"],
      m.wireless.map((w) => [esc(w.interface), `${fmtNum(w.link_quality, 0)}/70`, fmtDbm(w.signal_dbm), fmtDbm(w.noise_dbm)]), [1, 2, 3])));
  }

  const failed = sys.failed_units;
  parts.push(panel("System health", kv([
    ["Failed systemd units", failed == null ? dash : failed.length
      ? failed.map((u) => badge("serious", u)).join(" ") + ` <a href="#/units/${enc(nodeName)}">Logs and restart</a>`
      : badge("good", "None")],
    ["Reboot required", sys.reboot_required ? badge("warning", "Yes") : badge("good", "No")],
    ["Logged-in users", (sys.users || []).map((u) => `${esc(u.name)}${u.host ? ` (${esc(u.host)})` : ""}`).join(", ") || "None"],
    ["Processes", `${m.processes?.total ?? dash} (${Object.entries(m.processes?.by_status || {}).map(([k, v]) => `${esc(k)} ${v}`).join(", ")})`],
    ["Package updates", upd.count == null ? (upd.checked_at ? "apt unavailable" : "Not checked yet") : `${upd.count} pending · checked ${esc(fmtAgo(upd.checked_at))}`],
  ])));

  const procRow = (p) => [String(p.pid), esc(p.name), esc(p.user), fmtPct(p.cpu_percent), fmtPct(p.memory_percent, 2), fmtBytes(p.rss)];
  parts.push(panel("Top processes by CPU", table(["PID", "Name", "User", "CPU", "Mem", "RSS"], (m.processes?.top_cpu || []).map(procRow), [0, 3, 4, 5])));
  parts.push(panel("Top processes by memory", table(["PID", "Name", "User", "CPU", "Mem", "RSS"], (m.processes?.top_memory || []).map(procRow), [0, 3, 4, 5])));

  if ((upd.packages || []).length) {
    parts.push(panel(`Pending updates (${upd.packages.length})`, table(["Package", "Current", "Available", "Suite"],
      upd.packages.map((p) => [esc(p.name), `<span class="mono">${esc(p.current_version)}</span>`, `<span class="mono">${esc(p.new_version)}</span>`, esc(p.suite)])), true));
  }
  return parts.join("");
}

// ---------------------------------------------------------------- service control
//
// Rendered once per node page and then updated in place (status/stats only), so
// the 5 s metrics refresh never wipes an editor the user is typing in.

const SVC_REFRESH_MS = 10000;
const svc = { node: null, only: null, lastFetch: 0, loading: false, items: new Map() };
// last: the last status each card got, per node, kept when a refresh fails.
const svcCards = { node: null, lastFetch: 0, loading: false, last: new Map() };
const enc = encodeURIComponent;

const ACTION_LABEL = {
  start: "Start", stop: "Stop", restart: "Restart", reload: "Reload",
  flush_all: "Flush cache", flush_zone: "Flush zone",
};
const CONFIRM_ACTIONS = new Set(["stop", "restart"]);
const ZONE_TYPES = ["static", "transparent", "typetransparent", "redirect", "refuse", "deny", "inform",
  "always_nxdomain", "always_refuse", "always_transparent", "nodefault"];
const ACCESS_ACTIONS = ["allow", "allow_setrd", "allow_snoop", "deny", "refuse", "deny_non_local", "refuse_non_local"];

const REC_SECTIONS = [
  {
    key: "records", title: "DNS records", add: "Add record",
    hint: "Names this server answers itself. Tick PTR to also answer the reverse lookup for an A/AAAA address. MX value: \"10 mail.lan\"; SRV: \"0 5 5060 host.lan\".",
    cols: [
      { f: "name", label: "Name", ph: "nas.lan" },
      { f: "type", label: "Type", opts: ["A", "AAAA", "CNAME", "TXT", "MX", "SRV", "PTR"] },
      { f: "value", label: "Value", ph: "192.168.1.20", wide: true },
      { f: "ttl", label: "TTL (s)", num: true },
      { f: "ptr", label: "PTR", check: true },
    ],
    blank: () => ({ name: "", type: "A", value: "", ttl: 3600, ptr: false }),
  },
  {
    key: "local_zones", title: "Local zones", add: "Add zone",
    hint: "static: only the records above exist in the zone. transparent: other names in the zone resolve normally.",
    cols: [{ f: "name", label: "Zone", ph: "lan" }, { f: "type", label: "Type", opts: ZONE_TYPES }],
    blank: () => ({ name: "", type: "static" }),
  },
  {
    key: "forward_zones", title: "Forwarding", add: "Add forward zone",
    hint: "Send queries for a zone (\".\" = everything) to upstream resolvers instead of resolving them here. Servers: IP[@port][#tls-name], comma-separated.",
    cols: [
      { f: "name", label: "Zone", ph: "." },
      { f: "addrs", label: "Upstream servers", ph: "1.1.1.1@853#cloudflare-dns.com, 9.9.9.9@853#dns.quad9.net", list: true, wide: true },
      { f: "tls", label: "DNS over TLS", check: true },
    ],
    blank: () => ({ name: ".", addrs: [], tls: false }),
  },
  {
    key: "access_control", title: "Access control", add: "Add rule",
    hint: "Which client networks may query this server.",
    cols: [{ f: "netblock", label: "Network", ph: "192.168.1.0/24" }, { f: "action", label: "Action", opts: ACCESS_ACTIONS }],
    blank: () => ({ netblock: "", action: "allow" }),
  },
];
const SECTION_TITLE = Object.fromEntries(REC_SECTIONS.map((s) => [s.key, s.title]));

// -------- requests

const cleanMsg = (m) => String(m ?? "").replace(/^Value error, /, "");
function fmtValidation(e) {
  const loc = (e.loc || []).filter((p) => p !== "body");
  if (loc[0] === "records" && typeof loc[2] === "number") {
    const field = loc.slice(3).filter((p) => typeof p === "string").join(".");
    return `${SECTION_TITLE[loc[1]] || loc[1]}, row ${loc[2] + 1}${field ? ` (${field})` : ""}: ${cleanMsg(e.msg)}`;
  }
  return `${loc.join(".") || "request"}: ${cleanMsg(e.msg)}`;
}
function errorMessage(data, resp) {
  const d = data?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) return d.map(fmtValidation).join("\n");
  if (d && typeof d === "object") return d.message || JSON.stringify(d);
  return `${resp.status} ${resp.statusText}`;
}

// The X-Pimon-Request header is the hub's CSRF guard on state-changing calls.
async function apiGet(path) {
  const resp = await fetch(path, { headers: { Accept: "application/json" } });
  checkUiBuild(resp);
  let data = null;
  try { data = await resp.json(); } catch { /* non-JSON error body */ }
  if (!resp.ok) {
    reauthIfLapsed(resp);
    const err = new Error(errorMessage(data, resp));
    err.detail = data?.detail; err.status = resp.status;
    throw err;
  }
  return data;
}

async function apiSend(method, path, body) {
  const resp = await fetch(path, {
    method,
    headers: { Accept: "application/json", "Content-Type": "application/json", "X-Pimon-Request": "1" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  checkUiBuild(resp);
  let data = null;
  try { data = await resp.json(); } catch { /* non-JSON error body */ }
  if (!resp.ok) {
    reauthIfLapsed(resp);
    const err = new Error(errorMessage(data, resp));
    err.detail = data?.detail;
    err.status = resp.status;
    throw err;
  }
  return data;
}

// -------- state and layout

function resetServices(name, only = null) {
  svc.node = name;
  svc.only = only;
  svc.lastFetch = 0;
  svc.loading = false;
  svc.items.clear();
  const root = $("#node-services");
  if (root) root.innerHTML = `<div class="svc-error"></div>`;
}

const servicePath = (node, name) => `/api/nodes/${enc(node)}/services/${enc(name)}`;
const section = (name) => $(`#svc-${name}`);

async function refreshServices(node, force = false) {
  const root = $("#node-services");
  if (!root || svc.node !== node || svc.loading) return;
  if (!force && Date.now() - svc.lastFetch < SVC_REFRESH_MS) return;
  if (!force && [...svc.items.values()].some((i) => i.busy)) return;
  svc.loading = true;
  svc.lastFetch = Date.now();
  try {
    const list = await apiSend("GET", `/api/nodes/${enc(node)}/services`);
    if (svc.node !== node) return;
    const services = list.services.filter((s) => !svc.only || s.name === svc.only);
    root.querySelector(".svc-error").innerHTML = services.length ? ""
      : `<div class="error-box">${svc.only ? `Service ${esc(svc.only)} is not managed on ${esc(node)}.` : "No services are listed in /etc/pimon/helper.yaml on this node."}</div>`;
    for (const s of services) {
      // describe adds statistics for unbound; plain status comes from the list.
      const full = s.kind === "unbound" && s.status.active_state === "active"
        ? await apiSend("GET", servicePath(node, s.name)).catch(() => s) : s;
      if (svc.node !== node) return;
      let item = svc.items.get(s.name);
      if (!item) {
        item = { name: s.name, data: full, busy: false, tab: null, raw: {}, rec: null, prevQ: null };
        svc.items.set(s.name, item);
        root.insertAdjacentHTML("beforeend", serviceShell(full));
        wireService(node, item);
        openTab(node, item, full.kind === "unbound" && full.files.records ? "records" : `file:${Object.keys(full.files)[0] || ""}`);
      }
      item.data = full;
      renderServiceStatus(item);
    }
  } catch (err) {
    if (svc.node === node) {
      root.querySelector(".svc-error").innerHTML = `<div class="error-box"><b>Services:</b> ${esc(err.message)}</div>`;
    }
  } finally {
    svc.loading = false;
  }
}

function serviceShell(s) {
  const buttons = s.actions.filter((a) => a !== "flush_zone")
    .map((a) => `<button type="button" class="btn" data-act="${a}">${esc(ACTION_LABEL[a] || a)}</button>`).join("");
  const tabs = [];
  if (s.kind === "unbound" && s.files.records) tabs.push(["records", "Records"]);
  for (const fid of Object.keys(s.files)) tabs.push([`file:${fid}`, `${fid} (raw)`]);
  tabs.push(["history", "History"]);
  return `<section class="panel wide service" id="svc-${esc(s.name)}">
    <div class="svc-head">
      <h2>${esc(s.name)}</h2><span class="muted mono">${esc(s.unit)}</span>
      <span class="svc-status"></span>
      <span class="spacer"></span>
      <div class="svc-actions" role="group" aria-label="${esc(s.name)} actions">${buttons}</div>
    </div>
    <div class="svc-stats"></div>
    ${s.actions.includes("flush_zone") ? `<div class="svc-flush">
      <label>Flush cached answers for <input type="text" class="zone-input" placeholder="example.lan" aria-label="Zone to flush"></label>
      <button type="button" class="btn" data-act="flush_zone">Flush zone</button></div>` : ""}
    <div class="svc-result" role="status" aria-live="polite"></div>
    <div class="tabs" role="tablist" aria-label="${esc(s.name)} configuration">
      ${tabs.map(([id, label]) => `<button type="button" role="tab" class="tab" data-tab="${esc(id)}" aria-selected="false">${esc(label)}</button>`).join("")}
    </div>
    ${tabs.map(([id]) => `<div class="tab-panel" role="tabpanel" data-panel="${esc(id)}" hidden></div>`).join("")}
  </section>`;
}

function stateBadge(st) {
  if (st.load_state === "not-found") return badge("critical", "Not installed");
  switch (st.active_state) {
    case "active": return badge("good", "Running");
    case "failed": return badge("critical", "Failed");
    case "activating": case "reloading": case "deactivating": return badge("warning", st.active_state);
    case "inactive": return badge("offline", "Stopped");
    default: return badge("offline", st.active_state || "Unknown");
  }
}

function renderServiceStatus(item) {
  const el = section(item.name);
  if (!el) return;
  const st = item.data.status;
  const bits = [];
  if (st.active_state === "active" && st.active_since) bits.push(`started ${fmtAgo(st.active_since)}`);
  if (st.main_pid) bits.push(`PID ${st.main_pid}`);
  if (st.n_restarts) bits.push(`${st.n_restarts} automatic restart${st.n_restarts > 1 ? "s" : ""}`);
  if (st.unit_file_state) bits.push(`boot: ${st.unit_file_state}`);
  el.querySelector(".svc-status").innerHTML = `${stateBadge(st)} <span class="muted">${esc(bits.join(" · "))}</span>`;

  const stats = item.data.stats;
  const statsEl = el.querySelector(".svc-stats");
  if (!stats) { statsEl.innerHTML = ""; return; }
  if (!stats.available) {
    statsEl.innerHTML = `<div class="muted">Statistics unavailable: ${esc(stats.error)}${st.active_state === "active" ? " Enable remote-control in unbound.conf to see query statistics." : ""}</div>`;
    return;
  }
  const v = stats.values;
  const q = v["total.num.queries"], hits = v["total.num.cachehits"];
  const now = Date.now() / 1000;
  let qps = null;
  if (item.prevQ && isNum(q) && q >= item.prevQ.q && now > item.prevQ.t) qps = (q - item.prevQ.q) / (now - item.prevQ.t);
  if (isNum(q)) item.prevQ = { q, t: now };
  const tile = (value, label) => `<div class="stat-tile"><div class="value">${value}</div><div class="label">${esc(label)}</div></div>`;
  const tiles = [
    tile(isNum(q) ? Math.round(q).toLocaleString() : dash, "Queries since start"),
    tile(isNum(qps) ? qps.toFixed(1) : dash, "Queries/s (recent)"),
    tile(isNum(q) && q > 0 && isNum(hits) ? fmtPct((hits / q) * 100) : dash, "Cache hit rate"),
    tile(isNum(v["total.recursion.time.avg"]) ? `${(v["total.recursion.time.avg"] * 1000).toFixed(0)} ms` : dash, "Avg recursion time"),
    tile(fmtDuration(v["time.up"]), "Unbound uptime"),
  ];
  if (isNum(v["num.answer.rcode.SERVFAIL"])) tiles.push(tile(Math.round(v["num.answer.rcode.SERVFAIL"]).toLocaleString(), "SERVFAIL answers"));
  if (isNum(v["num.answer.rcode.NXDOMAIN"])) tiles.push(tile(Math.round(v["num.answer.rcode.NXDOMAIN"]).toLocaleString(), "NXDOMAIN answers"));
  statsEl.innerHTML = `<div class="fleet-stats">${tiles.join("")}</div>`;
}

// -------- results

function showResult(name, kind, msg, extra) {
  const el = section(name)?.querySelector(".svc-result");
  if (!el) return;
  const blocks = [];
  let text = msg;
  if (typeof extra === "string" && extra.trim()) blocks.push(["Output", extra]);
  else if (extra && typeof extra === "object") {
    if (extra.rolled_back) {
      text += extra.recovery?.ok === false
        ? " The previous config was restored, but the service did not come back up: see the journal below."
        : " The service is running on the previous config.";
    }
    if (extra.output) blocks.push(["Output", extra.output]);
    if (extra.journal) blocks.push(["Recent journal", extra.journal]);
    if (extra.recovery?.journal) blocks.push(["Journal after rollback", extra.recovery.journal]);
  }
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box", warning: "warn-box" }[kind];
  const label = { good: "Done", critical: "Failed", warning: "Check" }[kind];
  el.innerHTML = `<div class="${cls}">${label ? badge(kind, label) + " " : ""}<span class="msg">${esc(text)}</span>
    ${blocks.map(([l, t]) => `<details${kind === "good" ? "" : " open"}><summary>${esc(l)}</summary><pre class="mono out">${esc(t)}</pre></details>`).join("")}</div>`;
}

function setBusy(item, busy) {
  item.busy = busy;
  const el = section(item.name);
  if (!el) return;
  el.classList.toggle("busy", busy);
  el.querySelectorAll(".svc-actions button, .svc-flush button, .editor-bar .save").forEach((b) => { b.disabled = busy; });
}

// Two-step confirmation instead of a blocking browser dialog.
function confirmClick(btn, run) {
  if (btn.dataset.armed === "1") {
    clearTimeout(btn._disarm);
    disarm(btn);
    run();
    return;
  }
  btn.dataset.armed = "1";
  btn.dataset.label = btn.textContent;
  btn.textContent = `Confirm ${btn.textContent.toLowerCase()}`;
  btn.classList.add("danger");
  btn._disarm = setTimeout(() => disarm(btn), 4000);
}
// For heavyweight actions: a bar that states what will happen and waits for an
// explicit answer, instead of a button that re-arms itself after a timeout.
function askConfirm(slot, { title, body, action, danger = false }, run) {
  slot.innerHTML = `<div class="confirm-bar ${danger ? "danger" : ""}" role="alertdialog">
    <div class="confirm-text"><b>${esc(title)}</b><div class="muted">${body}</div></div>
    <div class="confirm-btns"><button type="button" class="btn ${danger ? "danger" : "primary"} go">${esc(action)}</button>
    <button type="button" class="btn cancel">Cancel</button></div></div>`;
  slot.querySelector(".go").addEventListener("click", () => { slot.innerHTML = ""; run(); });
  slot.querySelector(".cancel").addEventListener("click", () => { slot.innerHTML = ""; });
  slot.querySelector(".go").focus();
}

function disarm(btn) {
  btn.dataset.armed = "";
  if (btn.dataset.label) btn.textContent = btn.dataset.label;
  btn.classList.remove("danger");
}

// -------- actions

function wireService(node, item) {
  const el = section(item.name);
  el.querySelectorAll("[data-act]").forEach((btn) => btn.addEventListener("click", () => {
    const action = btn.dataset.act;
    let zone;
    if (action === "flush_zone") {
      zone = el.querySelector(".zone-input").value.trim();
      if (!zone) { showResult(item.name, "warning", "Enter a zone name to flush, e.g. example.lan"); return; }
    }
    const go = () => runAction(node, item, action, zone);
    if (CONFIRM_ACTIONS.has(action)) confirmClick(btn, go); else go();
  }));
  el.querySelectorAll("[role=tab]").forEach((btn) => btn.addEventListener("click", () => openTab(node, item, btn.dataset.tab)));
}

async function runAction(node, item, action, zone) {
  const label = ACTION_LABEL[action] || action;
  setBusy(item, true);
  showResult(item.name, "pending", `${label}${zone ? ` ${zone}` : ""}: running…`);
  try {
    const r = await apiSend("POST", `${servicePath(node, item.name)}/actions/${action}`, zone ? { zone } : undefined);
    showResult(item.name, "good", `${label}${zone ? ` ${zone}` : ""} completed.`, r.output);
  } catch (err) {
    showResult(item.name, "critical", err.message, err.detail);
  } finally {
    setBusy(item, false);
    refreshServices(node, true);
    reloadHistory(node, item);
  }
}

// -------- tabs

function openTab(node, item, tab) {
  const el = section(item.name);
  item.tab = tab;
  el.querySelectorAll("[role=tab]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
  el.querySelectorAll(".tab-panel").forEach((p) => { p.hidden = p.dataset.panel !== tab; });
  const panelEl = el.querySelector(`.tab-panel[data-panel="${CSS.escape(tab)}"]`);
  if (!panelEl || panelEl.dataset.loaded) {
    if (tab === "history" && panelEl) loadHistory(node, item, panelEl);
    return;
  }
  panelEl.dataset.loaded = "1";
  if (tab === "records") loadRecords(node, item, panelEl);
  else if (tab.startsWith("file:")) loadRaw(node, item, tab.slice(5), panelEl);
  else loadHistory(node, item, panelEl);
}

function editorBar(item) {
  return `<div class="editor-bar">
    <label>After saving
      <select class="apply" aria-label="What to do after saving">
        <option value="reload" selected>reload ${esc(item.name)}</option>
        <option value="restart">restart ${esc(item.name)}</option>
        <option value="none">nothing (apply later)</option>
      </select></label>
    <button type="button" class="btn primary save">Validate &amp; save</button>
    <button type="button" class="btn revert">Discard changes</button>
    <button type="button" class="btn refetch">Reload from Pi</button>
    <span class="dirty muted" aria-live="polite"></span>
  </div>`;
}

function saveSummary(r) {
  const parts = [`Saved ${r.path}.`];
  if (!r.changed) parts.push("(Content unchanged.)");
  parts.push(r.validation?.ran ? "Validation passed." : "No validator configured.");
  const a = r.applied || {};
  if (a.skipped) parts.push(a.skipped + ".");
  else if (a.mode === "none") parts.push("Not applied yet: reload or restart to use it.");
  else parts.push(`${a.mode === "restart" ? "Restarted" : "Reloaded"}; service is running.`);
  return parts.join(" ");
}

function saveError(err) {
  if (err.status === 409) {
    return "The file was changed on the Pi after you opened it. Use “Reload from Pi” to see the current version (your edits here will be lost), then re-apply them.";
  }
  return err.message;
}

// Keep the Records form and the raw view of the same file in step.
function siblingChanged(node, item, fid) {
  const el = section(item.name);
  if (fid === "records") {
    const recPanel = el.querySelector('.tab-panel[data-panel="records"]');
    if (recPanel?.dataset.loaded && !recPanel.querySelector(".dirty")?.textContent) loadRecords(node, item, recPanel);
  }
  const rawPanel = el.querySelector(`.tab-panel[data-panel="file:${CSS.escape(fid)}"]`);
  if (rawPanel?.dataset.loaded && !rawPanel.querySelector(".dirty")?.textContent) loadRaw(node, item, fid, rawPanel);
}

// -------- raw editor

async function loadRaw(node, item, fid, panelEl) {
  panelEl.innerHTML = `<div class="muted">Loading ${esc(fid)}…</div>`;
  let f;
  try {
    f = await apiSend("GET", `${servicePath(node, item.name)}/files/${enc(fid)}`);
  } catch (err) {
    panelEl.innerHTML = `<div class="error-box">${esc(err.message)} <button type="button" class="btn retry">Retry</button></div>`;
    panelEl.querySelector(".retry").addEventListener("click", () => loadRaw(node, item, fid, panelEl));
    return;
  }
  const st = { sha: f.sha256, original: f.content };
  item.raw[fid] = st;
  panelEl.innerHTML = `<div class="editor-meta muted"><span class="mono">${esc(f.path)}</span>${f.exists ? "" : " · does not exist yet; saving creates it"}${fid === "records" && item.data.kind === "unbound" ? " · also edited by the Records tab, which only understands its own layout" : ""}</div>
    <textarea class="code" spellcheck="false" rows="18" aria-label="${esc(fid)} config file"></textarea>
    ${editorBar(item)}`;
  const ta = panelEl.querySelector("textarea");
  ta.value = f.content;
  const dirtyEl = panelEl.querySelector(".dirty");
  const markDirty = () => { dirtyEl.textContent = ta.value !== st.original ? "Unsaved changes" : ""; };
  ta.addEventListener("input", markDirty);
  panelEl.querySelector(".revert").addEventListener("click", () => { ta.value = st.original; markDirty(); });
  panelEl.querySelector(".refetch").addEventListener("click", (ev) => {
    const go = () => loadRaw(node, item, fid, panelEl);
    if (dirtyEl.textContent) confirmClick(ev.currentTarget, go); else go();
  });
  panelEl.querySelector(".save").addEventListener("click", async () => {
    const apply = panelEl.querySelector(".apply").value;
    setBusy(item, true);
    showResult(item.name, "pending", `Validating and saving ${fid}…`);
    try {
      const r = await apiSend("PUT", `${servicePath(node, item.name)}/files/${enc(fid)}`,
        { content: ta.value, expected_sha256: st.sha, apply });
      st.sha = r.sha256;
      st.original = ta.value;
      markDirty();
      showResult(item.name, "good", saveSummary(r), r.validation?.output);
      siblingChanged(node, item, fid);
    } catch (err) {
      showResult(item.name, "critical", saveError(err), err.detail);
    } finally {
      setBusy(item, false);
      refreshServices(node, true);
      reloadHistory(node, item);
    }
  });
}

// -------- records form (unbound)

function cellInput(c, row, i) {
  const v = row[c.f];
  const attrs = `data-f="${c.f}" aria-label="${esc(c.label)}, row ${i + 1}"`;
  if (c.opts) return `<select ${attrs}>${c.opts.map((o) => `<option${o === v ? " selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
  if (c.check) return `<input type="checkbox" ${attrs}${v ? " checked" : ""}>`;
  if (c.num) return `<input type="number" min="0" max="604800" ${attrs} value="${esc(v)}">`;
  const val = c.list ? (v || []).join(", ") : v;
  return `<input type="text" ${attrs} placeholder="${esc(c.ph || "")}" value="${esc(val)}">`;
}

function recSectionHtml(sec, rows) {
  const head = sec.cols.map((c) => `<th>${esc(c.label)}</th>`).join("") + `<th><span class="sr-only">Remove</span></th>`;
  const body = rows.map((row, i) => `<tr>${sec.cols.map((c) => `<td${c.wide ? ' class="wide"' : ""}>${cellInput(c, row, i)}</td>`).join("")}
    <td><button type="button" class="btn icon" data-remove="${i}" aria-label="Remove ${esc(sec.title)} row ${i + 1}">✕</button></td></tr>`).join("");
  return `<fieldset class="rec-section" data-sec="${sec.key}">
    <legend>${esc(sec.title)} <span class="muted">(${rows.length})</span></legend>
    <p class="muted hint">${esc(sec.hint)}</p>
    ${rows.length ? `<div class="table-scroll"><table class="form-table"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>` : `<div class="muted">None.</div>`}
    <button type="button" class="btn add" data-add="${sec.key}">${esc(sec.add)}</button>
  </fieldset>`;
}

// Key order differs between the server's JSON and the form, so compare a
// canonical, order-fixed projection when deciding whether there are edits.
const canonRecords = (data) =>
  JSON.stringify(REC_SECTIONS.map((sec) => (data[sec.key] || []).map((row) => sec.cols.map((c) => row[c.f]))));

function collectRecords(panelEl) {
  const out = {};
  for (const sec of REC_SECTIONS) {
    out[sec.key] = [...panelEl.querySelectorAll(`[data-sec="${sec.key}"] tbody tr`)].map((tr) => {
      const row = {};
      for (const c of sec.cols) {
        const el = tr.querySelector(`[data-f="${c.f}"]`);
        row[c.f] = c.check ? el.checked
          : c.num ? (el.value === "" ? 3600 : Number(el.value))
          : c.list ? el.value.split(",").map((x) => x.trim()).filter(Boolean)
          : el.value.trim();
      }
      return row;
    });
  }
  return out;
}

async function loadRecords(node, item, panelEl) {
  panelEl.innerHTML = `<div class="muted">Loading records…</div>`;
  let r;
  try {
    r = await apiSend("GET", `${servicePath(node, item.name)}/unbound-records`);
  } catch (err) {
    const raw = err.detail?.code === "unparseable";
    panelEl.innerHTML = `<div class="${raw ? "warn-box" : "error-box"}">${esc(err.message)}
      <div style="margin-top:8px">${raw ? `<button type="button" class="btn to-raw">Open raw editor</button> ` : ""}<button type="button" class="btn retry">Retry</button></div></div>`;
    panelEl.querySelector(".retry").addEventListener("click", () => loadRecords(node, item, panelEl));
    panelEl.querySelector(".to-raw")?.addEventListener("click", () => openTab(node, item, "file:records"));
    return;
  }
  const st = { sha: r.sha256, original: r.records };
  item.rec = st;
  panelEl.innerHTML = `<div class="editor-meta muted">Writes <span class="mono">${esc(r.path)}</span>${r.exists ? "" : " (created on first save)"}.
      Settings elsewhere in unbound's config are not shown here: use the raw files for anything else.</div>
    <div class="rec-sections"></div>
    ${editorBar(item)}`;
  const sectionsEl = panelEl.querySelector(".rec-sections");
  const dirtyEl = panelEl.querySelector(".dirty");
  const render = (data) => { sectionsEl.innerHTML = REC_SECTIONS.map((sec) => recSectionHtml(sec, data[sec.key] || [])).join(""); };
  const markDirty = () => {
    dirtyEl.textContent = canonRecords(collectRecords(panelEl)) !== canonRecords(st.original) ? "Unsaved changes" : "";
  };
  render(st.original);

  sectionsEl.addEventListener("input", markDirty);
  sectionsEl.addEventListener("change", markDirty);
  sectionsEl.addEventListener("click", (ev) => {
    const add = ev.target.closest("[data-add]");
    const remove = ev.target.closest("[data-remove]");
    if (!add && !remove) return;
    const data = collectRecords(panelEl);
    if (add) {
      const sec = REC_SECTIONS.find((s) => s.key === add.dataset.add);
      data[sec.key].push(sec.blank());
      render(data);
      const rows = sectionsEl.querySelectorAll(`[data-sec="${sec.key}"] tbody tr`);
      rows[rows.length - 1]?.querySelector("input, select")?.focus();
    } else {
      const key = remove.closest("[data-sec]").dataset.sec;
      data[key].splice(Number(remove.dataset.remove), 1);
      render(data);
    }
    markDirty();
  });
  panelEl.querySelector(".revert").addEventListener("click", () => { render(st.original); markDirty(); });
  panelEl.querySelector(".refetch").addEventListener("click", (ev) => {
    const go = () => loadRecords(node, item, panelEl);
    if (dirtyEl.textContent) confirmClick(ev.currentTarget, go); else go();
  });
  panelEl.querySelector(".save").addEventListener("click", async () => {
    const apply = panelEl.querySelector(".apply").value;
    setBusy(item, true);
    showResult(item.name, "pending", "Validating and saving records…");
    try {
      const res = await apiSend("PUT", `${servicePath(node, item.name)}/unbound-records`,
        { records: collectRecords(panelEl), expected_sha256: st.sha, apply });
      st.sha = res.sha256;
      st.original = res.records;
      render(res.records); // show the normalised values the server stored
      markDirty();
      showResult(item.name, "good", saveSummary(res), res.validation?.output);
      siblingChanged(node, item, "records");
    } catch (err) {
      showResult(item.name, "critical", saveError(err), err.detail);
    } finally {
      setBusy(item, false);
      refreshServices(node, true);
      reloadHistory(node, item);
    }
  });
}

// -------- history

async function loadHistory(node, item, panelEl) {
  if (!panelEl.innerHTML) panelEl.innerHTML = `<div class="muted">Loading…</div>`;
  try {
    const a = await api(`/api/audit?node=${enc(node)}&service=${enc(item.name)}&limit=50`);
    panelEl.innerHTML = `<p class="muted hint">Changes made from this dashboard (newest first). The Pi keeps the previous version of each edited file in /var/lib/pimon-helper/backups.</p>` +
      table(["When", "User", "Action", "Result"], a.entries.map((e) => [
        esc(fmtTime(e.ts)), esc(e.user || dash), esc(e.action),
        (e.ok ? badge("good", "OK") : badge("critical", "Failed")) + (e.message && e.message !== "ok" ? ` <span class="muted">${esc(e.message)}</span>` : ""),
      ]));
  } catch (err) {
    panelEl.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

function reloadHistory(node, item) {
  const p = section(item.name)?.querySelector('.tab-panel[data-panel="history"]');
  if (p?.dataset.loaded) loadHistory(node, item, p);
}

// -------- node page cards and the per-service page

function staleNote(html, err) {
  if (!err) return html;
  const note = `<div class="svc-card-stale warn-text" title="${esc(err.message)}">Couldn't refresh: ${esc(err.message)}</div>`;
  return html.replace(/<\/a>\s*$/, `${note}</a>`);
}

function unavailableCard(title, href, err) {
  return `<a class="card svc-card" href="${href}">
    <div class="card-head"><span class="name">${esc(title)}</span></div>
    <div class="svc-card-row">${badge("offline", "Status unavailable")}</div>
    <div class="svc-card-stale warn-text" title="${esc(err?.message || "")}">${esc(err?.message || "")}</div>
    <div class="svc-card-foot muted"><span>Retrying shortly</span><span class="go">Manage →</span></div>
  </a>`;
}

function serviceCard(node, s) {
  const st = s.status;
  const since = st.active_state === "active" && st.active_since ? `started ${fmtAgo(st.active_since)}` : "";
  const files = Object.keys(s.files).length;
  const what = s.kind === "unbound" ? "Records, forwarding, cache, stats" : `${files} config file${files === 1 ? "" : "s"}`;
  return `<a class="card svc-card" href="#/node/${enc(node)}/service/${enc(s.name)}">
    <div class="card-head"><span class="name">${esc(s.name)}</span><span class="muted mono">${esc(s.unit)}</span></div>
    <div class="svc-card-row">${stateBadge(st)}<span class="muted">${esc(since)}</span></div>
    <div class="svc-card-foot muted"><span>${esc(what)}</span><span class="go">Manage →</span></div>
  </a>`;
}

async function renderServiceCards(node) {
  const root = $("#node-services");
  if (!root || svcCards.loading) return;
  if (svcCards.node === node && Date.now() - svcCards.lastFetch < SVC_REFRESH_MS) return;
  svcCards.node = node;
  svcCards.loading = true;
  svcCards.lastFetch = Date.now();
  // One failed refresh must not make a card vanish: keep its last status (or
  // show it as unavailable) and say why. Only an agent that lacks the API
  // (404) or has the feature turned off leaves a card out.
  const fetchCard = async (kind, path) => {
    const key = `${node}\u0000${kind}`;
    try {
      const st = await apiSend("GET", `/api/nodes/${enc(node)}/${path}`);
      svcCards.last.set(key, st);
      return { st, err: null };
    } catch (err) {
      if (err.status === 404) {
        svcCards.last.delete(key);
        return { st: null, err: null };
      }
      return { st: svcCards.last.get(key) ?? null, err, unknown: !svcCards.last.has(key) };
    }
  };
  const admin = isAdmin();
  try {
    const [list, os, stressSt, imageSt, deploy, wifiSt, kismetSt, wtoolsSt, captureSt, routerSt] = await Promise.all([
      fetchCard("services", "services"),
      ...(admin ? [fetchCard("os", "os"), fetchCard("stress", "stress"), fetchCard("image", "image"), fetchCard("deploy", "deploy"), fetchCard("wifi", "wifi"), fetchCard("kismet", "kismet"), fetchCard("wtools", "wtools"), fetchCard("capture", "capture"), fetchCard("router", "router")] : []),
    ]);
    if (current?.kind !== "node" || current.name !== node) return;
    const cards = (list.st?.services || []).map((s) => serviceCard(node, s));
    // Deploys, OS upgrades, stress tests, disk writes and Wi-Fi are for admins only.
    const add = (r, render, title, href) => {
      if (!r) return;
      if (r.st?.configured) cards.push(staleNote(render(node, r.st), r.err));
      else if (r.unknown) cards.push(unavailableCard(title, `#/node/${enc(node)}/${href}`, r.err));
    };
    if (admin) {
      add(os, osCard, "OS updates", "os");
      add(stressSt, stressCard, "Stress test", "stress");
      add(imageSt, imageCard, "Write image", "image");
      add(deploy, updatesCard, "pimon updates", "updates");
      add(wifiSt, wifiCard, "Wi-Fi", "wifi");
      add(kismetSt, kismetCard, "Kismet", "kismet");
      add(wtoolsSt, wtoolsCard, "Wireless tools", "wtools");
      add(captureSt, captureCard, "Packet capture", "capture");
      // Router: shown only on the node where it is enabled (endpoint 200);
      // the status dict is always present, even before credentials are set.
      if (routerSt?.st) cards.push(staleNote(routerCard(node, routerSt.st), routerSt.err));
    }
    const listNote = !list.err ? "" : list.st
      ? `<div class="muted">Couldn't refresh the services just now (${esc(list.err.message)}); showing the last status.</div>`
      : `<div class="warn-box">Couldn't load the services: ${esc(list.err.message)}. Retrying shortly.</div>`;
    root.innerHTML = cards.length || listNote ? `<h3>Management</h3>${listNote}<div class="svc-cards">${cards.join("")}</div>` : "";
  } catch (err) {
    if (current?.kind === "node" && current.name === node) {
      root.innerHTML = `<h3>Services</h3><div class="error-box">${esc(err.message)}</div>`;
    }
  } finally {
    svcCards.loading = false;
  }
}

function ensureServiceLayout(node, name) {
  const root = $("#svc-root");
  if (root?.dataset.node === node && root.dataset.svc === name) return;
  view.innerHTML = `<div id="svc-root" data-node="${esc(node)}" data-svc="${esc(name)}">
    <div id="svc-leave"></div>
    <div id="node-services"></div>
  </div>`;
  resetServices(node, name);
}

async function renderServicePage(node, name) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / ${esc(name)}`);
  ensureServiceLayout(node, name);
  await refreshServices(node);
}

function showLeaveWarning() {
  const el = $("#svc-leave");
  if (!el) return;
  el.innerHTML = `<div class="warn-box">${badge("warning", "Unsaved")} You have unsaved changes on this page.
    <button type="button" class="btn stay">Stay</button>
    <button type="button" class="btn danger leave">Discard changes and leave</button></div>`;
  el.querySelector(".stay").addEventListener("click", () => { el.innerHTML = ""; leaveTarget = null; });
  el.querySelector(".leave").addEventListener("click", () => { el.innerHTML = ""; location.hash = leaveTarget || "#/"; });
  el.scrollIntoView({ block: "nearest" });
}

// -------- pimon updates (deploy from git)

const PAGE_LOADED = Date.now() / 1000;
const upd = { node: null, check: null, status: null, deploying: false };

const shortSha = (sha) => (sha || "").slice(0, 7);

// The cached check only describes the checkout it was made against.
function relevantCheck(st) {
  const chk = upd.check || st.last_check;
  if (!chk || !st.head) return null;
  return chk.head?.sha === st.head.sha || chk.remote?.sha === st.head.sha ? chk : null;
}

// A check made before the last deploy is "stale": it still tells us we're up
// to date, but its commit list and can_deploy no longer apply.
const isStale = (st, chk) => !!chk && chk.head?.sha !== st.head?.sha;
const canDeploy = (st, chk) => !!chk && !isStale(st, chk) && chk.can_deploy && !st.dirty?.length && !st.running;

function deployState(st) {
  if (st.running) return ["warning", "Deploying…"];
  const job = st.job;
  if (job && (job.status === "starting" || job.status === "running")) return ["critical", "Deploy interrupted"];
  const chk = relevantCheck(st);
  if (job?.status === "failed" && (!chk || job.started >= chk.checked_at)) return ["critical", "Last deploy failed"];
  if (chk) {
    if (chk.remote?.sha === st.head?.sha || chk.behind === 0) return ["good", "Up to date"];
    return ["warning", `${chk.behind} new commit${chk.behind > 1 ? "s" : ""}`];
  }
  return ["offline", "Not checked"];
}

function updatesCard(node, st) {
  const [kind, label] = deployState(st);
  const chk = relevantCheck(st);
  return `<a class="card svc-card" href="#/node/${enc(node)}/updates">
    <div class="card-head"><span class="name">pimon updates</span><span class="muted mono">${esc(`${st.remote}/${st.branch}`)}</span></div>
    <div class="svc-card-row">${badge(kind, label)}<span class="muted mono">${esc(shortSha(st.head?.sha))}</span></div>
    <div class="svc-card-foot muted"><span>${esc(chk ? `checked ${fmtAgo(chk.checked_at)}` : "Deploy pimon from git")}</span><span class="go">Manage →</span></div>
  </a>`;
}

function ensureUpdatesLayout(node) {
  if ($("#upd-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="upd-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head">
        <h2>pimon updates</h2><span class="muted mono upd-where"></span>
        <span class="upd-status"></span><span class="spacer"></span>
        <div class="svc-actions">
          <button type="button" class="btn upd-check">Check for updates</button>
          <button type="button" class="btn primary upd-deploy" disabled>Deploy</button>
        </div>
      </div>
      <div class="upd-confirm"></div>
      <div class="upd-info"></div>
      <div class="svc-result upd-result" role="status" aria-live="polite"></div>
      <div class="upd-pending"></div>
      <div class="upd-job"></div>
    </section>
  </div>`;
  upd.node = node;
  upd.check = null;
  upd.status = null;
  upd.deploying = false;
  const root = $("#upd-root");
  root.querySelector(".upd-check").addEventListener("click", () => checkUpdates(node));
  root.querySelector(".upd-deploy").addEventListener("click", () => {
    const st = upd.status;
    const chk = st && relevantCheck(st);
    if (!canDeploy(st, chk)) return;
    const sha = chk.remote.sha;
    askConfirm(root.querySelector(".upd-confirm"), {
      title: `Deploy ${shortSha(sha)} to ${node}?`,
      body: `Moves ${esc(st.repo)} forward ${plural(chk.behind, "commit")} and re-runs ${(st.install || []).map((a) => `<span class="mono">install.sh ${esc(a.join(" "))}</span>`).join(" and ")} as root. pimon-agent${(st.install || []).some((a) => a.includes("hub")) ? " and pimon-hub restart" : " restarts"}; this page reconnects by itself.`,
      action: `Deploy ${shortSha(sha)}`,
    }, () => startDeploy(node, sha));
  });
}

function setUpdResult(kind, msg, extra) {
  const el = $("#upd-root .upd-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box", warning: "warn-box" }[kind];
  const label = { good: "Done", critical: "Failed", warning: "Check" }[kind];
  const out = typeof extra === "string" ? extra : extra?.output;
  el.innerHTML = `<div class="${cls}">${label ? badge(kind, label) + " " : ""}<span class="msg">${esc(msg)}</span>${out ? `<details open><summary>Output</summary><pre class="mono out">${esc(out)}</pre></details>` : ""}</div>`;
}

function setUpdBusy(busy) {
  $("#upd-root")?.querySelectorAll(".svc-actions button").forEach((b) => { b.disabled = busy; });
}

async function checkUpdates(node) {
  setUpdBusy(true);
  setUpdResult("pending", "Fetching from git…");
  try {
    upd.check = await apiSend("POST", `/api/nodes/${enc(node)}/deploy/check`);
    const c = upd.check;
    setUpdResult(c.can_deploy ? "good" : c.behind === 0 && !c.ahead && !c.dirty.length ? "good" : "warning",
      c.can_deploy ? `${c.behind} new commit${c.behind > 1 ? "s" : ""} on ${c.remote.sha.slice(0, 7)}. Review below, then deploy.`
        : c.blocked_reason === "already up to date" ? "Already up to date." : `Can't deploy: ${c.blocked_reason}.`);
  } catch (err) {
    setUpdResult("critical", err.message, err.detail);
  } finally {
    setUpdBusy(false);
    clearTimeout(pollTimer);
    tick();
  }
}

async function startDeploy(node, sha) {
  setUpdBusy(true);
  setUpdResult("pending", `Starting deploy of ${shortSha(sha)}…`);
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/deploy/start`, { target_sha: sha });
    upd.deploying = true;
    setUpdResult("pending", `Deploying ${shortSha(sha)}. pimon-agent and pimon-hub restart during this; the page reconnects by itself.`);
  } catch (err) {
    setUpdResult("critical", err.message, err.detail);
  } finally {
    clearTimeout(pollTimer);
    tick();
  }
}

async function renderUpdatesPage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / updates`);
  ensureUpdatesLayout(node);
  let st;
  try {
    st = await apiSend("GET", `/api/nodes/${enc(node)}/deploy`);
  } catch (err) {
    if (upd.deploying || upd.status?.running) {
      // The agent and hub restart mid-deploy: keep polling quietly.
      setUpdResult("pending", "pimon is restarting as part of the deploy; reconnecting…");
      pollInterval = 2000;
      return;
    }
    throw err;
  }
  if (upd.node !== node) return;
  const wasRunning = upd.deploying || upd.status?.running;
  upd.status = st;
  pollInterval = st.running ? 2000 : 5000;
  const root = $("#upd-root");
  if (!st.configured) {
    root.querySelector(".upd-info").innerHTML = `<div class="muted">Deploys are not configured on this node. Re-run <span class="mono">sudo deploy/install.sh --role agent --enable-control</span> from the git checkout to add them.</div>`;
    root.querySelectorAll(".svc-actions button").forEach((b) => { b.disabled = true; });
    return;
  }
  if (wasRunning && !st.running) {
    upd.deploying = false;
    upd.check = null;
    const job = st.job || {};
    if (job.status === "success") {
      const hubUpdated = (st.install || []).some((a) => a.includes("hub"));
      setUpdResult("good", `Deployed ${shortSha(job.target)}.${hubUpdated ? " Reload the page to load the new dashboard." : ""}`);
    } else {
      setUpdResult("critical", `Deploy failed at “${job.step}”: ${job.error || "see the log below"}.`);
    }
  }

  const [kind, label] = deployState(st);
  root.querySelector(".upd-where").textContent = `${st.repo} · ${st.remote}/${st.branch}`;
  root.querySelector(".upd-status").innerHTML = badge(kind, label);

  const chk = relevantCheck(st);
  root.querySelector(".upd-info").innerHTML = kv([
    ["Installed commit", st.head ? `<span class="mono">${esc(shortSha(st.head.sha))}</span> ${esc(st.head.subject)} <span class="muted">· ${esc(fmtTime(st.head.date))}</span>` : `<span class="muted">${esc(st.repo_error || dash)}</span>`],
    ["Local changes", st.dirty?.length ? badge("warning", `${st.dirty.length} modified`) + ` <span class="mono">${esc(st.dirty.join(", "))}</span>` : badge("good", "None")],
    ["Deploy runs", (st.install || []).map((a) => `<span class="mono">install.sh ${esc(a.join(" "))}</span>`).join("<br>") || dash],
    ["git runs as", `<span class="mono">${esc(st.user)}</span> (install.sh as root)`],
    ["Last checked", chk ? esc(fmtAgo(chk.checked_at)) : "Not yet"],
  ]);

  const deployBtn = root.querySelector(".upd-deploy");
  const ok = canDeploy(st, chk);
  deployBtn.disabled = !ok;
  deployBtn.textContent = ok ? `Deploy ${shortSha(chk.remote.sha)}…` : "Deploy";
  if (!ok) root.querySelector(".upd-confirm").innerHTML = "";
  root.querySelector(".upd-check").disabled = st.running;

  let pending = "";
  if (chk && !isStale(st, chk) && chk.behind > 0) {
    pending = `<h3>New on ${esc(st.remote)}/${esc(st.branch)} (${chk.behind})</h3>` +
      table(["Commit", "Subject", "Author", "Date"], chk.commits.map((c) => [
        `<span class="mono">${esc(shortSha(c.sha))}</span>`, esc(c.subject), esc(c.author), esc(fmtTime(c.date)),
      ])) +
      `<details class="upd-files"><summary>${chk.files.length} changed file${chk.files.length === 1 ? "" : "s"}</summary>` +
      table(["", "File"], chk.files.map((f) => [`<span class="mono">${esc(f.status)}</span>`, `<span class="mono">${esc(f.path)}</span>`])) + `</details>`;
    if (!chk.can_deploy) pending = `<div class="warn-box">${badge("warning", "Blocked")} ${esc(chk.blocked_reason)}.</div>` + pending;
  }
  root.querySelector(".upd-pending").innerHTML = pending;

  const job = st.job;
  const jobEl = root.querySelector(".upd-job");
  if (!job) { jobEl.innerHTML = ""; return; }
  const jobBadge = st.running ? badge("warning", "Running")
    : job.status === "success" ? badge("good", "Succeeded")
      : job.status === "failed" ? badge("critical", "Failed") : badge("critical", "Interrupted");
  renderJob(jobEl, `<h3>${st.running ? "Current deploy" : "Last deploy"}</h3>` + kv([
    ["Result", `${jobBadge} <span class="muted">${esc(job.step || "")}</span>`],
    ["Commit", `<span class="mono">${esc(shortSha(job.from))} → ${esc(shortSha(job.target))}</span>`],
    ["Started", esc(fmtTime(job.started))],
    job.finished && ["Finished", `${esc(fmtTime(job.finished))} <span class="muted">(${fmtDuration(job.finished - job.started)})</span>`],
    job.error && ["Error", esc(job.error)],
  ]), st.log, `pimon-deploy-${node}.log`);
  const extra = jobEl.querySelector(".job-extra");
  if (job.status === "success" && job.finished > PAGE_LOADED && (st.install || []).some((a) => a.includes("hub")) && !extra.querySelector(".reload")) {
    extra.innerHTML = `<button type="button" class="btn primary reload">Reload dashboard</button>`;
    extra.querySelector(".reload").addEventListener("click", () => location.reload());
  }
}

// -------- OS updates (apt + reboot)

const osu = { node: null, status: null, busy: false, rebootAt: null, lastJob: null };
function plural(n, word) { return `${n} ${word}${n === 1 ? "" : "s"}`; }
const OS_ACTION_LABEL = { refresh: "Check", upgrade: "Upgrade", restart: "Restart" };
const restartable = (st) => (st.stale || []).filter((e) => e.restartable);
const unitName = (u) => (u === "init.scope" ? "systemd (PID 1)" : u.replace(/^user:/, "").replace(/\.service$/, ""));
// What a restart of each service interrupts, for the confirmation text.
const RESTART_IMPACT = [
  [/^unbound$/, "DNS answers pause for a second or two"],
  [/^(NetworkManager|wpa_supplicant|dhcpcd|systemd-networkd)$/, "the network drops for a few seconds; this page reconnects"],
  [/^pimon-(agent|hub)$/, "this page reconnects"],
  [/^(ssh|sshd)$/, "open SSH sessions stay connected"],
  [/^(mariadb|mysql|postgresql.*)$/, "open database connections are dropped"],
  [/^squid$/, "open proxy connections are dropped"],
  [/^systemd \(PID 1\)$/, "re-executes systemd in place; services keep running"],
  [/^systemd-journald$/, "logging restarts; nothing else is affected"],
  [/^systemd-logind$/, "logins and open sessions keep working"],
  [/^systemd-udevd$/, "device events pause for a moment"],
  [/^systemd-timesyncd$/, "clock sync resumes straight away"],
];
const restartImpact = (u) => RESTART_IMPACT.find(([re]) => re.test(unitName(u)))?.[1] || "";

function osState(st) {
  if (st.rebooting || osu.rebootAt) return ["warning", "Rebooting…"];
  const job = st.job;
  if (st.running) return ["warning", job?.action === "upgrade" ? "Upgrading…" : "Checking…"];
  if (job && (job.status === "starting" || job.status === "running")) return ["critical", "Interrupted"];
  if (job?.status === "failed") return ["critical", `${OS_ACTION_LABEL[job.action] || "Job"} failed`];
  if (st.reboot?.required) return ["critical", "Reboot required"];
  const n = restartable(st).length;
  if (n) return ["warning", `${plural(n, "service")} need${n === 1 ? "s" : ""} restart`];
  if (st.plan) return st.plan.count ? ["warning", plural(st.plan.count, "update")] : ["good", "Up to date"];
  return ["offline", "Not checked"];
}

function osCard(node, st) {
  const [kind, label] = osState(st);
  const plan = st.plan;
  return `<a class="card svc-card" href="#/node/${enc(node)}/os">
    <div class="card-head"><span class="name">OS updates</span><span class="muted">${esc(st.os || "")}</span></div>
    <div class="svc-card-row">${badge(kind, label)}<span class="muted mono">${esc(st.kernel || "")}</span></div>
    <div class="svc-card-foot muted"><span>${esc(plan ? `checked ${fmtAgo(plan.checked_at)}` : "apt update / upgrade / reboot")}</span><span class="go">Manage →</span></div>
  </a>`;
}

function ensureOsLayout(node) {
  if ($("#os-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="os-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head">
        <h2>OS updates</h2><span class="muted os-where"></span>
        <span class="os-status"></span><span class="spacer"></span>
        <div class="svc-actions">
          <button type="button" class="btn os-refresh">Check for updates</button>
          <button type="button" class="btn primary os-upgrade" disabled>Upgrade</button>
          <button type="button" class="btn os-reboot" hidden>Reboot</button>
        </div>
      </div>
      <div class="os-confirm"></div>
      <div class="os-info"></div>
      <div class="svc-result os-result" role="status" aria-live="polite"></div>
      <div class="os-stale"></div>
      <div class="os-plan"></div>
      <div class="os-job"></div>
    </section>
  </div>`;
  Object.assign(osu, { node, status: null, busy: false, rebootAt: null, lastJob: null });
  const root = $("#os-root");
  root.querySelector(".os-refresh").addEventListener("click", () => osAction(node, "refresh"));
  const slot = root.querySelector(".os-confirm");
  root.querySelector(".os-upgrade").addEventListener("click", () => {
    const st = osu.status;
    const plan = st?.plan;
    if (!plan?.count) return;
    const notes = [
      plan.remove.length && `<b>${plural(plan.remove.length, "package")} will be removed.</b>`,
      plan.kernel_or_firmware?.length && "Includes kernel/firmware packages: plan to reboot afterwards.",
    ].filter(Boolean).join(" ");
    askConfirm(slot, {
      title: `Upgrade ${plural(plan.count, "package")} on ${node}?`,
      body: `Runs <span class="mono">apt-get ${esc(st.mode)}</span> as root. Services using upgraded packages (pimon included) may restart. ${notes}`,
      action: `Upgrade ${plural(plan.count, "package")}`,
    }, () => osAction(node, "upgrade"));
  });
  root.querySelector(".os-reboot").addEventListener("click", () => {
    askConfirm(slot, {
      title: `Reboot ${node} now?`,
      body: "Everything on it goes offline for a minute or two: DNS, and this dashboard if the hub runs there. The page waits and reconnects.",
      action: `Reboot ${node}`,
      danger: true,
    }, () => osAction(node, "reboot"));
  });
}

function setOsResult(kind, msg, extra) {
  const el = $("#os-root .os-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box", warning: "warn-box" }[kind];
  const label = { good: "Done", critical: "Failed", warning: "Note" }[kind];
  const out = typeof extra === "string" ? extra : extra?.output;
  el.innerHTML = `<div class="${cls}">${label ? badge(kind, label) + " " : ""}<span class="msg">${esc(msg)}</span>${out ? `<details open><summary>Output</summary><pre class="mono out">${esc(out)}</pre></details>` : ""}</div>`;
}

async function osAction(node, action, units) {
  osu.busy = true;
  $("#os-root")?.querySelectorAll(".svc-actions button").forEach((b) => { b.disabled = true; });
  const pending = { refresh: "Starting apt update…", upgrade: "Starting the upgrade…", restart: "Starting the restarts…", reboot: "Scheduling a reboot…" }[action];
  setOsResult("pending", pending);
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/os/actions/${action}`, units ? { units } : undefined);
    if (action === "reboot") {
      osu.rebootAt = Date.now() / 1000;
      setOsResult("pending", `${node} reboots in about 5 seconds. Its services, and this dashboard if the hub runs there, are offline for a minute or two; this page waits and reconnects.`);
    } else {
      const running = {
        upgrade: () => "Upgrading. This can take several minutes; services (pimon included) may restart along the way.",
        restart: () => `Restarting ${(units || []).map(unitName).join(", ")}…`,
        refresh: () => "Refreshing the package lists…",
      }[action];
      setOsResult("pending", running ? running() : "Working…");
    }
  } catch (err) {
    setOsResult("critical", err.message, err.detail);
  } finally {
    osu.busy = false;
    clearTimeout(pollTimer);
    tick();
  }
}

function osJobFinished(st) {
  const job = st.job;
  const key = job ? `${job.action}:${job.started}` : "";
  // First look: whatever finished before the page opened is not news.
  if (osu.lastJob === null) { osu.lastJob = st.running ? "" : key; return; }
  if (!job || st.running || !job.finished || osu.lastJob === key) return;
  osu.lastJob = key;
  if (job.status !== "success") {
    setOsResult("critical", job.action === "restart"
      ? `${(job.error || "restart failed").replace(/^restart failed: /, "Could not restart ")}. The log below has its status; the other services were restarted.`
      : `${OS_ACTION_LABEL[job.action] || "Job"} failed at “${job.step}”: ${job.error || "see the log below"}.`);
    return;
  }
  const n = st.plan?.count ?? 0;
  const stale = restartable(st).length;
  if (job.action === "restart") {
    setOsResult(stale ? "warning" : "good", `Restarted ${(job.units || []).map(unitName).join(", ")}.${stale ? ` ${plural(stale, "service")} still running outdated code.` : ""}`);
    return;
  }
  if (job.action === "refresh") {
    setOsResult(n ? "warning" : "good", n ? `${plural(n, "package change")} available. Review below, then upgrade.` : "Package lists refreshed. Everything is up to date.");
  } else {
    setOsResult(st.reboot?.required ? "warning" : "good",
      `Upgrade finished.${n ? ` ${plural(n, "change")} still pending (kept back or new since).` : ""}${st.reboot?.required ? " A reboot is needed to finish." : stale ? ` ${plural(stale, "service")} still run the old libraries: restart them below.` : ""}`);
  }
}

async function renderOsPage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / OS updates`);
  ensureOsLayout(node);
  let st;
  try {
    st = await apiSend("GET", `/api/nodes/${enc(node)}/os`);
  } catch (err) {
    if (osu.rebootAt || osu.status?.running) {
      // The node is rebooting, or the upgrade restarted pimon: keep waiting.
      setOsResult("pending", osu.rebootAt ? `Waiting for ${node} to come back after the reboot…` : "pimon restarted during the upgrade; reconnecting…");
      pollInterval = 3000;
      return;
    }
    throw err;
  }
  if (osu.node !== node) return;
  if (osu.rebootAt) {
    if (st.booted && st.booted > osu.rebootAt - 5) {
      osu.rebootAt = null;
      setOsResult("good", `${node} is back up after the reboot (kernel ${st.kernel}).`);
    } else if (Date.now() / 1000 - osu.rebootAt > 600) {
      osu.rebootAt = null;
      setOsResult("critical", `${node} answers but has not rebooted after 10 minutes. Check it by hand.`);
    }
  }
  osu.status = st;
  pollInterval = st.running || osu.rebootAt ? 2000 : 5000;
  const root = $("#os-root");
  if (!st.configured) {
    root.querySelector(".os-info").innerHTML = `<div class="muted">OS updates are disabled in <span class="mono">/etc/pimon/helper.yaml</span> on this node (<span class="mono">os_updates: enabled: false</span>).</div>`;
    root.querySelectorAll(".svc-actions button").forEach((b) => { b.disabled = true; });
    return;
  }
  osJobFinished(st);

  const [kind, label] = osState(st);
  root.querySelector(".os-where").textContent = st.os || "";
  root.querySelector(".os-status").innerHTML = badge(kind, label);
  const plan = st.plan;
  root.querySelector(".os-info").innerHTML = kv([
    ["Operating system", esc(st.os || dash)],
    ["Kernel", `<span class="mono">${esc(st.kernel || dash)}</span>`],
    ["Up since", st.booted ? `${esc(fmtTime(st.booted))} <span class="muted">(${fmtDuration(Date.now() / 1000 - st.booted)})</span>` : dash],
    ["Package lists", st.lists_updated ? `updated ${esc(fmtAgo(st.lists_updated))}` : dash],
    ["Upgrade runs", `<span class="mono">apt-get ${esc(st.mode)}</span> <span class="muted">(non-interactive; keeps your edited config files)</span>`],
    ["Reboot", st.reboot?.required
      ? badge("critical", "Required") + (st.reboot.packages.length ? ` <span class="mono">${esc(st.reboot.packages.join(", "))}</span>` : "")
      : badge("good", "Not needed")],
  ]);

  const busy = osu.busy || st.running || st.rebooting || !!osu.rebootAt;
  const upBtn = root.querySelector(".os-upgrade");
  upBtn.disabled = busy || !plan?.count;
  upBtn.textContent = plan?.count ? `Upgrade ${plural(plan.count, "package")}…` : "Upgrade";
  root.querySelector(".os-refresh").disabled = busy;
  const rbBtn = root.querySelector(".os-reboot");
  rbBtn.hidden = !st.allow_reboot;
  rbBtn.disabled = busy;
  rbBtn.textContent = "Reboot…";
  rbBtn.classList.toggle("primary", !!st.reboot?.required);
  if (busy) root.querySelector(".os-confirm").innerHTML = "";

  renderStale(root, node, st, busy);

  let html = "";
  if (plan) {
    const rows = [
      ...plan.upgrade.map((p) => [esc(p.name), `<span class="mono">${esc(p.from)}</span>`, `<span class="mono">${esc(p.to)}</span>`]),
      ...plan.install.map((p) => [`${esc(p.name)} <span class="badge-new">new</span>`, dash, `<span class="mono">${esc(p.to)}</span>`]),
      ...plan.remove.map((p) => [`${esc(p.name)} <span class="badge-rm">remove</span>`, `<span class="mono">${esc(p.from)}</span>`, dash]),
    ];
    html += `<h3>Pending <span class="muted">· checked ${esc(fmtAgo(plan.checked_at))}${plan.summary ? ` · ${esc(plan.summary)}` : ""}</span></h3>`;
    if (plan.kernel_or_firmware?.length) {
      html += `<div class="warn-box">${badge("warning", "Reboot")} Includes kernel/firmware/core packages (<span class="mono">${esc(plan.kernel_or_firmware.join(", "))}</span>); expect to reboot afterwards.</div>`;
    }
    if (plan.remove.length) {
      html += `<div class="warn-box">${badge("warning", "Removes")} ${plural(plan.remove.length, "package")} will be removed. Check the list before upgrading.</div>`;
    }
    html += rows.length ? table(["Package", "Installed", "New"], rows) : `<div class="muted">Nothing to upgrade.</div>`;
    if (plan.kept_back.length) html += `<div class="muted os-kept">Kept back: <span class="mono">${esc(plan.kept_back.join(", "))}</span></div>`;
  } else {
    html = `<div class="muted">Not checked yet. <b>Check for updates</b> runs <span class="mono">apt-get update</span> and previews the upgrade without changing anything.</div>`;
  }
  root.querySelector(".os-plan").innerHTML = html;

  const job = st.job;
  const jobEl = root.querySelector(".os-job");
  if (!job) { jobEl.innerHTML = ""; return; }
  const jobBadge = st.running ? badge("warning", "Running")
    : job.status === "success" ? badge("good", "Succeeded")
      : job.status === "failed" ? badge("critical", "Failed") : badge("critical", "Interrupted");
  renderJob(jobEl, `<h3>${st.running ? "Current job" : "Last job"}: ${esc(({ upgrade: "upgrade", restart: "restart services", refresh: "check for updates" }[job.action] || job.action))}</h3>` + kv([
    ["Result", `${jobBadge} <span class="muted">${esc(job.step || "")}</span>`],
    ["Started", esc(fmtTime(job.started))],
    job.finished && ["Finished", `${esc(fmtTime(job.finished))} <span class="muted">(${fmtDuration(job.finished - job.started)})</span>`],
    job.error && ["Error", esc(job.error)],
  ]), st.log, `pimon-os-${node}.log`);
}

// Services still running libraries/binaries an upgrade replaced. Rebuilt only
// when the set changes, so ticked boxes survive the 5 s refresh.
function renderStale(root, node, st, busy) {
  const el = root.querySelector(".os-stale");
  const stale = st.stale || [];
  const key = JSON.stringify(stale.map((e) => [e.unit, e.pids]));
  if (el.dataset.key !== key) {
    el.dataset.key = key;
    const can = stale.filter((e) => e.restartable);
    const cannot = stale.filter((e) => !e.restartable);
    if (!stale.length) {
      el.innerHTML = "";
    } else {
      const rows = can.map((e) => [
        `<input type="checkbox" class="stale-pick" value="${esc(e.unit)}" checked aria-label="Restart ${esc(unitName(e.unit))}">`,
        `<b>${esc(unitName(e.unit))}</b>`,
        `<span class="mono">${esc(e.commands.join(", "))}</span> <span class="muted">(${e.pids.length === 1 ? `PID ${e.pids[0]}` : `${e.pids.length} processes`})</span>`,
        `<span class="mono">${esc(e.files.slice(0, 3).join(", "))}${e.files.length > 3 ? ` +${e.files.length - 3}` : ""}</span>`,
        `<span class="muted">${esc(restartImpact(e.unit))}</span>`,
      ]);
      el.innerHTML = `<h3>Running outdated code <span class="muted">· ${can.length ? `${plural(can.length, "service")} to restart` : "nothing restartable here"}</span></h3>
        <div class="muted stale-intro">These were running when an upgrade replaced their libraries, so they still use the old versions (and miss any security fixes) until restarted.</div>` +
        (can.length ? table(["", "Service", "Processes", "Old files", "Restarting"], rows) +
          `<div class="stale-actions"><button type="button" class="btn primary stale-restart">Restart selected…</button>
           <label class="muted"><input type="checkbox" class="stale-all" checked> all</label></div>` : "") +
        (cannot.length ? `<div class="muted stale-cannot">Not restarted from here: ${cannot.map((e) =>
          `<span class="mono">${esc(unitName(e.unit))}</span> (${esc(e.commands.join(", "))}: ${esc(e.note)})`).join("; ")}.</div>` : "");
      const picks = () => [...el.querySelectorAll(".stale-pick")];
      el.querySelector(".stale-all")?.addEventListener("change", (ev) => {
        picks().forEach((c) => { c.checked = ev.target.checked; });
        el.querySelector(".stale-restart").disabled = osu.busy || !ev.target.checked;
      });
      picks().forEach((c) => c.addEventListener("change", () => {
        const on = picks().filter((x) => x.checked).length;
        el.querySelector(".stale-all").checked = on === picks().length;
        el.querySelector(".stale-restart").disabled = osu.busy || !on;
      }));
      el.querySelector(".stale-restart")?.addEventListener("click", () => {
        const units = picks().filter((c) => c.checked).map((c) => c.value);
        if (!units.length) return;
        const impacts = units.map((u) => [unitName(u), restartImpact(u)]).filter(([, i]) => i);
        askConfirm(root.querySelector(".os-confirm"), {
          title: `Restart ${plural(units.length, "service")} on ${node}?`,
          body: `Restarts ${units.map((u) => `<span class="mono">${esc(unitName(u))}</span>`).join(", ")} one at a time so they load the new libraries.` +
            (impacts.length ? ` ${impacts.map(([n, i]) => `${esc(n)}: ${esc(i)}`).join("; ")}.` : ""),
          action: `Restart ${plural(units.length, "service")}`,
        }, () => osAction(node, "restart", units));
      });
    }
  }
  const btn = el.querySelector(".stale-restart");
  if (btn) btn.disabled = busy || !el.querySelector(".stale-pick:checked");
}

// -------- stress test

const STRESS_AREAS = [
  ["cpu", "CPU", "every core busy at full clock"],
  ["memory", "Memory", "99% of RAM written and verified"],
  ["storage", "Storage", "root disk saturated (writes ~1-4 GB)"],
  ["network", "Network", "iperf3 to a peer, both directions"],
];
const stz = { node: null, status: null, primed: false, lastJob: null, busy: false, histKey: null, open: null };
const PEER_KEY = "pimon.stress.peer";

function stressState(st) {
  const job = st.job;
  if (st.running) return ["warning", `Running: ${job?.phase || "starting"}`];
  if (!job) return ["offline", "Not run"];
  const res = Object.values(job.results || {});
  const passed = res.filter((r) => r.status === "pass").length;
  const scored = res.filter((r) => r.status === "pass" || r.status === "fail").length;
  if (job.status === "passed") return ["good", `Passed ${passed}/${scored}`];
  if (job.status === "failed") return ["critical", `Failed: ${passed}/${scored} passed`];
  if (job.status === "stopped") return ["warning", "Stopped"];
  if (job.status === "starting" || job.status === "running") return ["critical", "Interrupted"];
  return ["critical", "Error"];
}

function hwLine(r) {
  const mem = r.board_memory_mb ? `${r.board_memory_mb / 1024} GB` : r.mem_total ? fmtBytes(r.mem_total) : "?";
  return `${r.cores} cores${r.max_freq_mhz ? ` @ ${r.max_freq_mhz} MHz` : ""} · ${mem}`;
}

function stressCard(node, st) {
  const [kind, label] = stressState(st);
  const job = st.job;
  return `<a class="card svc-card" href="#/node/${enc(node)}/stress">
    <div class="card-head"><span class="name">Stress test</span><span class="muted">${esc(hwLine(st.rated))}</span></div>
    <div class="svc-card-row">${badge(kind, label)}${job?.summary?.peak_temp_c ? `<span class="muted">peak ${job.summary.peak_temp_c}°C</span>` : ""}</div>
    <div class="svc-card-foot muted"><span>${esc(job?.finished ? `last run ${fmtAgo(job.finished)}` : "CPU, memory, storage, network")}</span><span class="go">Manage →</span></div>
  </a>`;
}

function ensureStressLayout(node) {
  if ($("#stz-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="stz-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head">
        <h2>Stress test</h2><span class="muted stz-where"></span>
        <span class="stz-status"></span><span class="spacer"></span>
        <div class="svc-actions">
          <button type="button" class="btn primary stz-start">Start…</button>
          <button type="button" class="btn danger stz-stop" hidden>Stop test</button>
        </div>
      </div>
      <div class="stz-confirm"></div>
      <div class="svc-result stz-result" role="status" aria-live="polite"></div>
      <div class="stz-live"></div>
      <div class="stz-grid">
        <div><h3>Rated maximums <span class="muted">· from this node's hardware</span></h3><div class="stz-rated"></div></div>
        <form class="stz-form" onsubmit="return false">
          <h3>Test plan</h3>
          <fieldset class="stz-areas">${STRESS_AREAS.map(([id, name, what]) =>
            `<label><input type="checkbox" name="area" value="${id}" checked> <b>${name}</b> <span class="muted">${what}</span></label>`).join("")}
          </fieldset>
          <label>Hold each area at target for <input type="number" class="stz-hold" min="1" max="60" step="1"> min</label>
          <label>Then burn-in (everything at once) for <input type="number" class="stz-burnin" min="0" max="240" step="5"> min <span class="muted">(0 = skip)</span></label>
          <label class="stz-peer-row">iperf3 peer <input type="text" class="stz-peer" placeholder="e.g. stourport" maxlength="253" autocomplete="off" spellcheck="false">
            <span class="muted">run <span class="mono">iperf3 -s</span> there; allow TCP <span class="stz-port">5201</span></span></label>
          <div class="muted stz-estimate"></div>
        </form>
      </div>
      <div class="stz-results"></div>
      <div class="stz-history"></div>
      <div class="stz-job"></div>
    </section>
  </div>`;
  Object.assign(stz, { node, status: null, primed: false, lastJob: null, busy: false, histKey: null, open: null });
  const root = $("#stz-root");
  root.querySelector(".stz-form").addEventListener("input", () => updateEstimate(root));
  root.querySelector(".stz-start").addEventListener("click", () => confirmStress(root, node));
  root.querySelector(".stz-history").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-run]");
    if (btn) openStressRun(node, Number(btn.dataset.run));
  });
  root.querySelector(".stz-stop").addEventListener("click", () => {
    askConfirm(root.querySelector(".stz-confirm"), {
      title: "Stop the stress test?",
      body: "Load generators are stopped straight away; results so far are kept.",
      action: "Stop test",
      danger: true,
    }, () => stressCall(node, "stop"));
  });
}

function stressPlan(root) {
  const areas = [...root.querySelectorAll('.stz-areas input:checked')].map((c) => c.value);
  const hold = Math.max(1, Math.min(60, parseInt(root.querySelector(".stz-hold").value, 10) || 5));
  const burnin = Math.max(0, Math.min(240, parseInt(root.querySelector(".stz-burnin").value, 10) || 0));
  const peer = root.querySelector(".stz-peer").value.trim();
  return { areas, hold, burnin, peer };
}

function updateEstimate(root) {
  const { areas, hold, burnin, peer } = stressPlan(root);
  const mins = areas.length * (hold + 0.25) + (burnin ? burnin + 0.25 : 0);
  const notes = [];
  if (!areas.length) notes.push("pick at least one area");
  if (areas.includes("network") && !peer) notes.push("the network test needs a peer");
  root.querySelector(".stz-peer-row").classList.toggle("dim", !areas.includes("network"));
  const missing = Object.entries(stz.status?.tools || {}).filter(([, ok]) => !ok).map(([t]) => t);
  if (missing.length) notes.push(`${missing.join(", ")} will be installed from apt first`);
  root.querySelector(".stz-estimate").innerHTML = `About <b>${Math.round(mins)} min</b> in total.${notes.length ? ` <span class="warn-text">${esc(notes.join("; "))}.</span>` : ""}`;
  const st = stz.status;
  root.querySelector(".stz-start").disabled = stz.busy || !st || st.running || !areas.length || (areas.includes("network") && !peer);
}

function confirmStress(root, node) {
  const { areas, hold, burnin, peer } = stressPlan(root);
  const r = stz.status.rated;
  const effects = [
    "DNS, proxy and database on this Pi will be slow for the whole run",
    areas.includes("memory") && "memory goes to 99%: if anything else grows, the kernel kills the stress workers first, but services can still be squeezed",
    areas.includes("storage") && "the SD card gets several GB of writes (some wear)",
    areas.includes("network") && `the ${r.net.iface} link is saturated to ${peer}`,
    `the run stops by itself at ${r.temp_limit_c}°C or on under-voltage`,
  ].filter(Boolean);
  askConfirm(root.querySelector(".stz-confirm"), {
    title: `Stress ${node}: ${areas.join(", ")}${burnin ? ` + ${burnin} min burn-in` : ""}?`,
    body: `${hold} min at target per area. ${effects.map((e) => esc(e[0].toUpperCase() + e.slice(1))).join(". ")}.`,
    action: "Start stress test",
    danger: true,
  }, () => {
    if (peer) localStorage.setItem(PEER_KEY, peer);
    stressCall(node, "start", { areas, hold_s: hold * 60, burnin_s: burnin * 60, ...(peer ? { peer } : {}) });
  });
}

function setStzResult(kind, msg, extra) {
  const el = $("#stz-root .stz-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box", warning: "warn-box" }[kind];
  const label = { good: "Done", critical: "Failed", warning: "Note" }[kind];
  const out = typeof extra === "string" ? extra : extra?.output;
  el.innerHTML = `<div class="${cls}">${label ? badge(kind, label) + " " : ""}<span class="msg">${esc(msg)}</span>${out ? `<details open><summary>Output</summary><pre class="mono out">${esc(out)}</pre></details>` : ""}</div>`;
}

async function stressCall(node, what, body) {
  stz.busy = true;
  setStzResult("pending", what === "start" ? "Starting the stress test…" : "Stopping…");
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/stress/${what}`, body);
    setStzResult("pending", what === "start"
      ? "Running. Live readings below; the page can be closed, the test carries on and keeps its results."
      : "Stopping: load generators are being shut down.");
  } catch (err) {
    setStzResult("critical", err.message, err.detail);
  } finally {
    stz.busy = false;
    clearTimeout(pollTimer);
    tick();
  }
}

function stressLive(st) {
  const s = st.live;
  const r = st.rated;
  const job = st.job || {};
  if (!st.running || !s) return "";
  const tile = (value, label, warn) => `<div class="stat-tile${warn ? " tile-warn" : ""}"><div class="value">${value}</div><div class="label">${esc(label)}</div></div>`;
  const cpu = s.cpu?.length ? (s.cpu.reduce((a, b) => a + b, 0) / s.cpu.length).toFixed(1) : dash;
  const elapsed = Date.now() / 1000 - job.started;
  const flags = s.throttled ? decodeThrottleShort(s.throttled) : "none";
  return `<div class="stz-phase"><b>${esc(job.phase || "")}</b> <span class="muted">· ${fmtDuration(elapsed)} of about ${fmtDuration(job.expected_s || 0)}</span></div>
    <div class="fleet-stats svc-stats">
      ${tile(`${cpu}%`, `CPU (${s.cpu?.map((c) => Math.round(c)).join(" / ") || "-"})`)}
      ${tile(s.freq_mhz ? `${s.freq_mhz}` : dash, `MHz (max ${r.max_freq_mhz || "?"})`, r.max_freq_mhz && s.freq_mhz < 0.99 * r.max_freq_mhz)}
      ${tile(s.temp_c != null ? `${s.temp_c}°` : dash, `°C (stop at ${r.temp_limit_c})`, s.temp_c >= 80)}
      ${tile(s.mem_used_pct != null ? `${s.mem_used_pct}%` : dash, "memory in use")}
      ${tile(s.disk_busy_pct != null ? `${s.disk_busy_pct}%` : dash, `${r.block_device || "disk"} busy`)}
      ${tile(esc(flags), "throttling", !!s.throttled)}
    </div>`;
}

function decodeThrottleShort(raw) {
  const names = { 0: "under-voltage", 1: "freq capped", 2: "throttled", 3: "soft temp limit" };
  return Object.entries(names).filter(([bit]) => raw & (1 << bit)).map(([, n]) => n).join(", ") || "none";
}

function stressResults(st) {
  const job = st.job;
  if (!job?.results || (!Object.keys(job.results).length && !job.summary)) return "";
  const statusBadge = { pass: ["good", "Pass"], fail: ["critical", "Fail"], info: ["offline", "Measured"], skipped: ["warning", "Skipped"] };
  const rows = Object.entries(job.results).map(([area, res]) => {
    const [k, l] = statusBadge[res.status] || ["offline", res.status];
    return [`<b>${esc(area)}</b>`, badge(k, l), esc(res.target), esc(res.achieved)];
  });
  const sm = job.summary || {};
  const power = [
    sm.under_voltage && badge("critical", "Under-voltage"),
    sm.throttled && badge("warning", "Throttled"),
    sm.freq_capped && badge("warning", "Clock capped"),
    sm.soft_temp_limit && badge("warning", "Soft temp limit"),
  ].filter(Boolean).join(" ") || badge("good", "None seen");
  const [kind, label] = stressState(st);
  return `<h3>${st.running ? "Results so far" : "Last run"} <span class="muted">· ${esc(fmtTime(job.started))}${job.finished ? ` · ${fmtDuration(job.finished - job.started)}` : ""}</span> ${st.running ? "" : badge(kind, label)}</h3>` +
    (job.error ? `<div class="warn-box">${badge(job.status === "stopped" ? "warning" : "critical", job.status === "stopped" ? "Stopped" : "Error")} ${esc(job.error)}</div>` : "") +
    (rows.length ? table(["Area", "Result", "Target (rated)", "Achieved"], rows) : "") +
    (job.summary ? kv([
      ["Peak temperature", sm.peak_temp_c != null ? `${sm.peak_temp_c}°C <span class="muted">(limit ${esc(job.rated?.temp_limit_c ?? "")}°C)</span>` : dash],
      ["Lowest clock", sm.min_freq_mhz ? `${sm.min_freq_mhz} MHz <span class="muted">(max ${esc(job.rated?.max_freq_mhz ?? "?")})</span>` : dash],
      ["Power / throttling", power],
    ]) : "");
}

function stressJobFinished(st) {
  const job = st.job;
  const key = job ? String(job.started) : "";
  if (stz.lastJob === null) { stz.lastJob = st.running ? "" : key; return; }
  if (!job || st.running || job.phase !== "done" || stz.lastJob === key) return;
  stz.lastJob = key;
  const [kind, label] = stressState(st);
  const msg = job.status === "stopped" ? `Stopped: ${job.error}.`
    : job.status === "error" ? `The test could not run: ${job.error}.`
      : `${label}. Results below.`;
  setStzResult(kind === "good" ? "good" : kind === "warning" ? "warning" : "critical", msg);
}

async function renderStressPage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / stress test`);
  ensureStressLayout(node);
  let st;
  try {
    st = await apiSend("GET", `/api/nodes/${enc(node)}/stress`);
  } catch (err) {
    if (stz.status?.running) {
      setStzResult("pending", "Lost contact with the node (it may be busy); retrying…");
      pollInterval = 3000;
      return;
    }
    throw err;
  }
  if (stz.node !== node) return;
  stz.status = st;
  pollInterval = st.running ? 2000 : 5000;
  const root = $("#stz-root");
  if (!st.configured) {
    root.querySelector(".stz-rated").innerHTML = `<div class="muted">Stress tests are disabled in <span class="mono">/etc/pimon/helper.yaml</span> on this node.</div>`;
    root.querySelectorAll("button, input").forEach((b) => { b.disabled = true; });
    return;
  }
  const r = st.rated;
  if (!stz.primed) {
    stz.primed = true;
    root.querySelector(".stz-hold").value = Math.round(st.defaults.hold_s / 60);
    root.querySelector(".stz-burnin").value = Math.round(st.defaults.burnin_s / 60);
    root.querySelector(".stz-peer").value = localStorage.getItem(PEER_KEY) || st.defaults.peer || "";
    root.querySelector(".stz-port").textContent = st.defaults.port;
  }
  stressJobFinished(st);
  const [kind, label] = stressState(st);
  root.querySelector(".stz-where").textContent = r.model || "";
  root.querySelector(".stz-status").innerHTML = badge(kind, label);
  root.querySelector(".stz-start").hidden = st.running;
  root.querySelector(".stz-stop").hidden = !st.running;
  root.querySelector(".stz-form").classList.toggle("dim", st.running);
  root.querySelectorAll(".stz-form input").forEach((i) => { i.disabled = st.running; });
  // Drop a confirmation bar that no longer applies (start while running, stop after it ended).
  const go = root.querySelector(".stz-confirm .go");
  if (go && (go.textContent === "Start stress test") === st.running) root.querySelector(".stz-confirm").innerHTML = "";

  const net = r.net || {};
  const html = kv([
    ["Board", `${esc(r.model || "unknown")}${r.board_memory_mb ? ` <span class="muted">(${r.board_memory_mb} MB)</span>` : ""}`],
    ["CPU", `${r.cores} cores, max ${r.max_freq_mhz ?? "?"} MHz`],
    ["Memory", r.mem_total ? `${fmtBytes(r.mem_total)} usable <span class="muted">(99% = ${fmtBytes(r.mem_total * 0.99)})</span>` : dash],
    ["Storage", r.block_device ? `<span class="mono">${esc(r.block_device)}</span> <span class="muted">(target: busy 99% of the time)</span>` : dash],
    ["Network", net.iface ? `<span class="mono">${esc(net.iface)}</span> ${net.wireless ? "Wi-Fi" : "wired"}${net.link_mbps ? `, ${net.link_mbps} Mbit/s link` : ""}${net.max_link_mbps && net.link_mbps < net.max_link_mbps ? ` <span class="warn-text">(port supports ${net.max_link_mbps}: check cable/switch)</span>` : ""}${net.achievable_mbps ? ` <span class="muted">(${net.achievable_mbps} achievable over TCP)</span>` : net.wireless ? ` <span class="muted">(measured only: no rated rate on Wi-Fi)</span>` : ""}` : dash],
    ["Stops at", `${r.temp_limit_c}°C or under-voltage`],
  ]);
  const ratedEl = root.querySelector(".stz-rated");
  if (ratedEl.innerHTML !== html) ratedEl.innerHTML = html;
  updateEstimate(root);

  const liveHtml = stressLive(st);
  const liveEl = root.querySelector(".stz-live");
  if (liveEl.innerHTML !== liveHtml) liveEl.innerHTML = liveHtml;
  const resHtml = stressResults(st);
  const resEl = root.querySelector(".stz-results");
  if (resEl.innerHTML !== resHtml) resEl.innerHTML = resHtml;

  const histKey = `${st.running}|${st.job?.started}|${st.job?.finished}`;
  if (histKey !== stz.histKey) {
    stz.histKey = histKey;
    renderStressHistory(node).catch(() => { stz.histKey = null; });
  }

  const job = st.job;
  const jobEl = root.querySelector(".stz-job");
  if (!job) { jobEl.innerHTML = ""; return; }
  renderJob(jobEl, `<h3>Log</h3>`, st.log, `pimon-stress-${node}.log`);
}

const RUN_STATUS = { passed: ["good", "Passed"], failed: ["critical", "Failed"], stopped: ["warning", "Stopped"], error: ["critical", "Error"] };
const AREA_BADGE = { pass: "good", fail: "critical", info: "offline", skipped: "warning" };

function runBadge(run) {
  const [k, l] = RUN_STATUS[run.status] || ["offline", run.status];
  return badge(k, l);
}

// Every finished run is kept on the hub (the node keeps only its latest), with
// the board serial, so what each Pi can do stays on record.
async function renderStressHistory(node) {
  const d = await api(`/api/nodes/${enc(node)}/assessments`);
  const el = $("#stz-root .stz-history");
  if (!el || stz.node !== node) return;
  const q = d.queued;
  const queued = q ? `<div class="info-box">${badge("warning", q.started ? "Assessment running" : "Assessment queued")} ${esc(q.reason)}${q.started ? "" : "; starts once the node is idle"}${q.last_error ? ` <span class="muted">(last try: ${esc(q.last_error)})</span>` : ""}</div>` : "";
  const rows = d.runs.map((r) => [
    esc(fmtTime(r.started)),
    esc(r.trigger === "manual" ? "started by hand" : r.trigger),
    esc(r.areas.join(", ")) + (r.burnin_s ? ` <span class="muted">+ ${Math.round(r.burnin_s / 60)} min burn-in</span>` : ""),
    runBadge(r) + " " + Object.entries(r.results).map(([a, st]) => badge(AREA_BADGE[st] || "offline", a)).join(" "),
    `<button type="button" class="btn small" data-run="${r.id}">${stz.open === r.id ? "Showing" : "View"}</button>`,
  ]);
  el.innerHTML = `<h3>History <span class="muted">· kept on the hub${d.runs[0]?.serial ? ` · board serial <span class="mono">${esc(d.runs[0].serial)}</span>` : ""}</span></h3>` +
    queued + (rows.length ? table(["Started", "Why", "Areas", "Result", ""], rows) : `<div class="muted">No runs recorded yet.</div>`) +
    `<div class="stz-run-detail"></div>`;
  if (stz.open) openStressRun(node, stz.open, true);
}

async function openStressRun(node, id, keep = false) {
  const el = $("#stz-root .stz-run-detail");
  if (!el) return;
  if (stz.open === id && !keep) {
    stz.open = null;
    el.innerHTML = "";
    $("#stz-root").querySelectorAll("button[data-run]").forEach((b) => { b.textContent = "View"; });
    return;
  }
  stz.open = id;
  $("#stz-root").querySelectorAll("button[data-run]").forEach((b) => { b.textContent = Number(b.dataset.run) === id ? "Showing" : "View"; });
  const run = await api(`/api/nodes/${enc(node)}/assessments/${id}`);
  if (stz.open !== id) return;
  el.innerHTML = stressResults({ job: run.job, running: false }).replace("Last run", "Run") +
    (run.log ? `<details><summary>Log (end)</summary><pre class="mono out">${esc(run.log)}</pre></details>` : "");
}

// -------- cluster: groups, adding Pis

const cl = { key: "", data: null, lastCode: null };

function ensureClusterLayout() {
  if ($("#cl-root")) return;
  view.innerHTML = `<div id="cl-root">
    <section class="panel wide">
      <div class="svc-head"><h2>Groups</h2><span class="muted">cluster-wide updates go one group at a time, top to bottom</span></div>
      <div class="cl-note"></div>
      <div class="cl-confirm"></div>
      <div class="svc-result cl-result" role="status" aria-live="polite"></div>
      <div class="cl-groups"></div>
      <form class="cl-add-group" onsubmit="return false">
        <input type="text" class="cl-group-name" placeholder="New group, e.g. group 1" maxlength="32" autocomplete="off">
        <button type="submit" class="btn">Add group</button>
      </form>
    </section>
    <section class="panel wide">
      <div class="svc-head"><h2>Pis</h2><span class="muted">put Pis that do the same job (e.g. two DNS servers) in different groups, so one keeps running while the other updates</span></div>
      <div class="cl-nodes"></div>
    </section>
    <section class="panel wide">
      <div class="svc-head"><h2>Add Pis</h2></div>
      <form class="cl-code-form" onsubmit="return false">
        <label>Group <select class="cl-code-group"></select></label>
        <label>Pis it can add <input type="number" class="cl-code-uses" min="1" max="50" value="1"></label>
        <label>Valid for <select class="cl-code-ttl">
          <option value="1">1 hour</option><option value="24" selected>24 hours</option>
          <option value="72">3 days</option><option value="168">7 days</option></select></label>
        <label class="cl-code-assess-row"><input type="checkbox" class="cl-code-assess" checked> Stress-test each Pi after it joins <span class="muted">(about 55 min; records what it can do)</span></label>
        <button type="submit" class="btn primary">Create join code</button>
      </form>
      <div class="cl-code-out"></div>
      <div class="cl-codes"></div>
    </section>
  </div>`;
  Object.assign(cl, { key: "", data: null, lastCode: null });
  const root = $("#cl-root");
  root.querySelector(".cl-add-group").addEventListener("submit", () => {
    const input = root.querySelector(".cl-group-name");
    const name = input.value.trim();
    if (!name) return;
    clusterCall("POST", "/api/cluster/groups", { name }, `Added group “${name}”.`).then((ok) => { if (ok) input.value = ""; });
  });
  root.querySelector(".cl-code-form").addEventListener("submit", createJoinCode);
  root.addEventListener("click", onClusterClick);
  root.addEventListener("change", (ev) => {
    const sel = ev.target.closest("select[data-node]");
    if (!sel) return;
    const node = sel.dataset.node;
    const group = sel.value || null;
    clusterCall("PUT", `/api/cluster/nodes/${enc(node)}/group`, { group },
      group ? `${node} is now in “${group}”.` : `${node} is no longer in a group.`);
  });
}

function setClResult(kind, msg) {
  const el = $("#cl-root .cl-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box" }[kind];
  el.innerHTML = msg ? `<div class="${cls}">${kind === "critical" ? badge("critical", "Failed") + " " : ""}<span class="msg">${esc(msg)}</span></div>` : "";
}

async function clusterCall(method, path, body, okMsg) {
  try {
    const out = await apiSend(method, path, body);
    setClResult("good", okMsg);
    cl.key = "";
    clearTimeout(pollTimer);
    tick();
    return out || true;
  } catch (err) {
    setClResult("critical", err.message);
    return null;
  }
}

function onClusterClick(ev) {
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const root = $("#cl-root");
  const { act, name } = btn.dataset;
  const groups = cl.data.groups;
  if (act === "up" || act === "down") {
    const i = groups.indexOf(name);
    const j = act === "up" ? i - 1 : i + 1;
    if (j < 0 || j >= groups.length) return;
    const names = [...groups];
    [names[i], names[j]] = [names[j], names[i]];
    clusterCall("PUT", "/api/cluster/groups", { names }, `Update order: ${names.join(" → ")}.`);
  } else if (act === "del-group") {
    const members = cl.data.nodes.filter((n) => n.group === name).map((n) => n.name);
    askConfirm(root.querySelector(".cl-confirm"), {
      title: `Delete group “${name}”?`,
      body: members.length ? `${esc(members.join(", "))} will be left without a group (nothing on the Pis changes).` : "It has no Pis in it.",
      action: "Delete group",
      danger: true,
    }, () => clusterCall("DELETE", `/api/cluster/groups/${enc(name)}`, undefined, `Deleted group “${name}”.`));
  } else if (act === "remove") {
    askConfirm(root.querySelector(".cl-confirm"), {
      title: `Remove ${name} from the hub?`,
      body: "The hub stops monitoring it and deletes its tokens. pimon stays installed on the Pi; to add it back, run install.sh with a new join code.",
      action: "Remove",
      danger: true,
    }, () => clusterCall("DELETE", `/api/cluster/nodes/${enc(name)}`, undefined, `Removed ${name}.`));
  } else if (act === "assess") {
    askConfirm(root.querySelector(".cl-confirm"), {
      title: `Assess ${name}?`,
      body: "Runs the full stress test (CPU, memory, storage, network, then a burn-in: about 55 minutes) as soon as the Pi is idle, and keeps the results on the hub. Services on it are slow for the whole run.",
      action: "Queue assessment",
    }, () => clusterCall("POST", `/api/nodes/${enc(name)}/assessments`, undefined, `Assessment of ${name} queued.`));
  } else if (act === "unassess") {
    clusterCall("DELETE", `/api/nodes/${enc(name)}/assessments/queued`, undefined, `Queued assessment of ${name} cancelled.`);
  } else if (act === "revoke") {
    clusterCall("DELETE", `/api/cluster/join-codes/${name}`, undefined, `Join code #${name} revoked.`);
  } else if (act === "copy-cmd") {
    copyText(cl.lastCode.command).then((ok) => { btn.textContent = ok ? "Copied" : "Select and copy"; });
  }
}

async function createJoinCode() {
  const root = $("#cl-root");
  const group = root.querySelector(".cl-code-group").value || null;
  const uses = Math.max(1, Math.min(50, parseInt(root.querySelector(".cl-code-uses").value, 10) || 1));
  const ttl = Number(root.querySelector(".cl-code-ttl").value);
  const assess = root.querySelector(".cl-code-assess").checked;
  const out = await clusterCall("POST", "/api/cluster/join-codes", { group, uses, ttl_hours: ttl, assess },
    `Join code created${group ? ` for “${group}”` : ""}.`);
  if (!out) return;
  cl.lastCode = out;
  root.querySelector(".cl-code-out").innerHTML = `<div class="ok-box cl-code-box">
    <div><b>On each new Pi</b> <span class="muted">(Raspberry Pi OS, network up, this repository cloned):</span></div>
    <pre class="mono out cl-cmd">${esc(out.command)}</pre>
    <div class="cl-code-actions"><button type="button" class="btn" data-act="copy-cmd">Copy command</button>
    <span class="muted">Adds ${plural(uses, "Pi")}${group ? ` to “${esc(group)}”` : ""}${assess ? ", each stress-tested once it is up" : ""}; expires ${esc(fmtTime(out.expires))}. The code is shown only now: the hub keeps just a hash of it.</span></div>
  </div>`;
}

function renderClusterLists(d) {
  const root = $("#cl-root");
  const byGroup = (g) => d.nodes.filter((n) => n.group === g);
  const chip = (n) => `<a class="cl-chip ${n.online ? "" : "off"}" href="#/node/${enc(n.name)}">${esc(n.name)}</a>`;
  const ro = !d.manageable;
  root.querySelector(".cl-note").innerHTML = ro
    ? `<div class="warn-box">${badge("warning", "Read-only")} ${me.role
      ? `Managing groups and adding Pis needs the admin role; you are signed in as ${esc(me.role)}.`
      : `Set <span class="mono">auth</span> or <span class="mono">proxy_auth</span> in hub.yaml to manage groups and add Pis.`}</div>` : "";
  root.querySelectorAll(".cl-add-group, .cl-code-form").forEach((f) => f.classList.toggle("dim", ro));
  root.querySelectorAll(".cl-add-group *, .cl-code-form *").forEach((i) => { i.disabled = ro; });

  const rows = d.groups.map((g, i) => `<div class="cl-group">
      <span class="cl-pos">${i + 1}</span><b>${esc(g)}</b>
      <span class="cl-members">${byGroup(g).map(chip).join("") || `<span class="muted">no Pis yet</span>`}</span>
      <span class="spacer"></span>
      ${ro ? "" : `<button type="button" class="btn small" data-act="up" data-name="${esc(g)}" ${i === 0 ? "disabled" : ""} aria-label="Move ${esc(g)} up">↑</button>
      <button type="button" class="btn small" data-act="down" data-name="${esc(g)}" ${i === d.groups.length - 1 ? "disabled" : ""} aria-label="Move ${esc(g)} down">↓</button>
      <button type="button" class="btn small danger" data-act="del-group" data-name="${esc(g)}">Delete</button>`}
    </div>`);
  const loose = byGroup(null);
  if (loose.length) {
    rows.push(`<div class="cl-group loose"><span class="cl-pos">–</span><b>Not in a group</b>
      <span class="cl-members">${loose.map(chip).join("")}</span>
      <span class="spacer"></span><span class="muted">${d.groups.length ? "updated after every group" : ""}</span></div>`);
  }
  root.querySelector(".cl-groups").innerHTML = rows.join("") || `<div class="muted">No groups yet. Add one below, then put Pis in it.</div>`;

  const options = (sel) => [`<option value="">(none)</option>`, ...d.groups.map((g) => `<option value="${esc(g)}" ${g === sel ? "selected" : ""}>${esc(g)}</option>`)].join("");
  const assessCell = (n) => {
    const a = d.assess?.[n.name] || {};
    const q = a.queued;
    const link = (html) => n.control ? `<a href="#/node/${enc(n.name)}/stress">${html}</a>` : html;
    if (q) {
      return (q.started ? badge("warning", "Assessing") : badge("warning", "Queued")) +
        (q.last_error && !q.started ? ` <span class="muted" title="${esc(q.last_error)}">waiting</span>` : "") +
        (ro || q.started ? "" : ` <button type="button" class="btn small" data-act="unassess" data-name="${esc(n.name)}">Cancel</button>`);
    }
    // Always offer a (re-)assessment: after a failed run, a hardware change, or
    // just to compare, a Pi needs assessing again.
    const btn = ro || !n.control ? "" : ` <button type="button" class="btn small" data-act="assess" data-name="${esc(n.name)}">${a.latest ? "Assess again…" : "Assess…"}</button>`;
    if (a.latest) return link(runBadge(a.latest)) + ` <span class="muted">${esc(fmtTime(a.latest.started))}</span>` + btn;
    return `<span class="muted">Not assessed</span>` + btn;
  };
  root.querySelector(".cl-nodes").innerHTML = table(["Pi", "Group", "Added from", "Status", "Assessment", ""], d.nodes.map((n) => [
    `<a href="#/node/${enc(n.name)}"><b>${esc(n.name)}</b></a> <span class="muted mono">${esc(n.url.replace(/^https?:\/\//, ""))}</span>`,
    ro ? esc(n.group || "–") : `<select data-node="${esc(n.name)}" aria-label="Group for ${esc(n.name)}">${options(n.group)}</select>`,
    n.source === "joined" ? "join code" : `<span class="mono">hub.yaml</span>`,
    `${n.online ? badge("good", "Online") : badge("critical", "Offline")}${n.control ? "" : ` <span class="muted">read-only</span>`}`,
    assessCell(n),
    n.source === "joined" && !ro ? `<button type="button" class="btn small danger" data-act="remove" data-name="${esc(n.name)}">Remove</button>` : "",
  ]));

  const codeSel = root.querySelector(".cl-code-group");
  const keep = codeSel.value;
  codeSel.innerHTML = options(d.groups.includes(keep) ? keep : d.groups[0] ?? "");
  root.querySelector(".cl-codes").innerHTML = d.codes.length
    ? `<h3>Active join codes</h3>` + table(["#", "Group", "Pis left", "Expires", "Created by", ""], d.codes.map((c) => [
      `#${c.id}`, esc(c.group || "(none)"), `${c.uses_left} <span class="muted">(${c.used} used)</span>`,
      esc(fmtTime(c.expires)), esc(c.created_by || ""),
      ro ? "" : `<button type="button" class="btn small" data-act="revoke" data-name="${c.id}">Revoke</button>`,
    ]))
    : "";
}

async function renderClusterPage() {
  setCrumbs(`<a href="#/">Fleet</a> / cluster`);
  ensureClusterLayout();
  const [d, assess] = await Promise.all([api("/api/cluster"), api("/api/assessments").catch(() => null)]);
  if (!$("#cl-root")) return;
  d.assess = assess?.nodes || {};
  cl.data = d;
  pollInterval = 5000;
  const key = JSON.stringify([d.manageable, d.groups, d.nodes, d.codes, d.assess]);
  // Don't rebuild under an open dropdown.
  if (key === cl.key || $("#cl-root").contains(document.activeElement) && document.activeElement.tagName === "SELECT") return;
  cl.key = key;
  renderClusterLists(d);
}

// -------- job log (deploy / OS updates)

// Built once, then only the parts that change are touched, so a selection in
// the log survives the 2 s refresh.
function renderJob(jobEl, headHtml, log, filename) {
  if (!jobEl.querySelector(".job-head")) {
    jobEl.innerHTML = `<div class="job-head"></div>
      <div class="job-log" hidden>
        <div class="job-log-bar"><span class="muted">Output</span><span class="spacer"></span>
          <span class="muted copy-note" aria-live="polite"></span>
          <button type="button" class="btn small copy-log">Copy log</button>
          <button type="button" class="btn small save-log">Download</button></div>
        <pre class="mono out log-text" tabindex="0"></pre>
      </div><div class="job-extra"></div>`;
    const pre = jobEl.querySelector(".log-text");
    const note = jobEl.querySelector(".copy-note");
    jobEl.querySelector(".copy-log").addEventListener("click", async () => {
      const ok = await copyText(pre.textContent);
      note.textContent = ok ? "Copied" : "Copy blocked: select the text and press Ctrl+C";
      if (!ok) selectAll(pre);
      setTimeout(() => { note.textContent = ""; }, 3000);
    });
    jobEl.querySelector(".save-log").addEventListener("click", () => {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([pre.textContent], { type: "text/plain" }));
      a.download = jobEl.dataset.filename || "pimon.log";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    });
  }
  jobEl.dataset.filename = filename;
  const head = jobEl.querySelector(".job-head");
  if (head.innerHTML !== headHtml) head.innerHTML = headHtml;
  const wrap = jobEl.querySelector(".job-log");
  const pre = jobEl.querySelector(".log-text");
  wrap.hidden = !log;
  if (log && pre.textContent !== log) {
    const sel = window.getSelection();
    // Don't yank the text out from under an active selection; catch up next tick.
    if (sel && !sel.isCollapsed && pre.contains(sel.anchorNode)) return;
    const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    pre.textContent = log;
    if (stick) pre.scrollTop = pre.scrollHeight;
  }
}

function selectAll(el) {
  const range = document.createRange();
  range.selectNodeContents(el);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(range);
}

// navigator.clipboard only exists on HTTPS or localhost; the hub is usually
// plain HTTP on the LAN, so fall back to the older copy command.
async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* fall through */ }
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}

// ---------------------------------------------------------------- disk images

const img = { store: null, catalogue: null, catOpen: false, upload: null };
const IMG_STATUS = {
  ready: ["good", "Ready"], downloading: ["pending", "Downloading"], checking: ["pending", "Checking"],
  uploading: ["pending", "Uploading"], failed: ["critical", "Failed"],
};
const imgBadge = (r) => {
  const [k, l] = IMG_STATUS[r.status] || ["offline", r.status];
  return badge(k === "pending" ? "warning" : k, isNum(r.progress) ? `${l} ${Math.round(r.progress * 100)}%` : l);
};
const IMG_SOURCE = { catalogue: "Raspberry Pi OS", upload: "uploaded", folder: "your folder" };

function ensureImagesLayout() {
  if ($("#img-root")) return;
  view.innerHTML = `<div id="img-root">
    <section class="panel wide">
      <div class="svc-head"><h2>Disk images</h2><span class="muted img-where"></span><span class="spacer"></span>
        <div class="svc-actions admin-only">
          <button type="button" class="btn img-cat-btn">Add from Raspberry Pi OS…</button>
          <label class="btn img-up-label">Upload…<input type="file" class="img-file" accept=".img,.xz,.gz" hidden></label>
        </div></div>
      <div class="svc-result img-result" role="status" aria-live="polite"></div>
      <div class="img-cat"></div>
      <div class="img-table"></div>
      <p class="muted img-notes"></p>
    </section>
    <section class="panel wide">
      <div class="svc-head"><h2>Profiles</h2><span class="muted">kernel, boot and system settings applied when a disk is written</span><span class="spacer"></span>
        <div class="svc-actions admin-only"><button type="button" class="btn prof-new">New profile…</button></div></div>
      <div class="svc-result prof-result" role="status" aria-live="polite"></div>
      <div class="prof-edit"></div>
      <div class="prof-table"></div>
    </section></div>`;
  const root = $("#img-root");
  root.querySelector(".prof-new").addEventListener("click", () => editProfile(null));
  root.querySelector(".img-cat-btn").addEventListener("click", () => toggleCatalogue());
  root.querySelector(".img-file").addEventListener("change", (ev) => {
    const f = ev.target.files[0];
    ev.target.value = "";
    if (f) uploadImage(f);
  });
}

function setImgResult(kind, msg) {
  const el = $("#img-root .img-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box" }[kind];
  el.innerHTML = msg ? `<div class="${cls}">${kind !== "pending" ? badge(kind, kind === "good" ? "Done" : "Failed") + " " : ""}${esc(msg)}</div>` : "";
}

async function toggleCatalogue() {
  const box = $("#img-root .img-cat");
  img.catOpen = !img.catOpen;
  if (!img.catOpen) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="info-box">Loading the Raspberry Pi OS list…</div>`;
  try {
    img.catalogue = (await api("/api/images/catalogue")).images;
  } catch (err) {
    box.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
    return;
  }
  const have = new Set((img.store?.images || []).filter((r) => r.status !== "failed").map((r) => r.url));
  const rows = img.catalogue.map((e, i) => [
    `<b>${esc(e.name)}</b><div class="muted">${esc(e.description)}</div>`,
    esc(e.release_date || ""),
    `${fmtBytes(e.download_size)} <span class="muted">→ ${fmtBytes(e.image_size)}</span>`,
    esc(e.devices.filter((d) => /^pi[45]/.test(d)).join(", ") || e.devices.join(", ")),
    have.has(e.url) ? `<span class="muted">in the store</span>` : `<button type="button" class="btn img-fetch" data-i="${i}">Add</button>`,
  ]);
  box.innerHTML = `<h3>Raspberry Pi OS <span class="muted">· the list Raspberry Pi Imager uses; checked against its published SHA-256</span></h3>${table(["Image", "Released", "Download → written", "Boards", ""], rows)}`;
  box.querySelectorAll(".img-fetch").forEach((b) => b.addEventListener("click", async () => {
    const e = img.catalogue[Number(b.dataset.i)];
    b.disabled = true;
    try {
      await apiSend("POST", "/api/images/fetch", { url: e.url });
      setImgResult("pending", `Downloading ${e.name}: it shows below, then is checked before it can be written.`);
      img.catOpen = true;
      b.outerHTML = `<span class="muted">in the store</span>`;
      clearTimeout(pollTimer);
      tick();
    } catch (err) {
      b.disabled = false;
      setImgResult("critical", err.message);
    }
  }));
}

function uploadImage(file) {
  if (!/\.img(\.xz|\.gz)?$/.test(file.name)) {
    setImgResult("critical", "Pick a .img, .img.xz or .img.gz file.");
    return;
  }
  const xhr = new XMLHttpRequest();
  img.upload = { name: file.name, done: 0, total: file.size };
  xhr.open("POST", `/api/images/upload?name=${enc(file.name)}`);
  xhr.setRequestHeader("X-Pimon-Request", "1");
  xhr.setRequestHeader("Content-Type", "application/octet-stream");
  xhr.upload.onprogress = (ev) => {
    img.upload.done = ev.loaded;
    setImgResult("pending", `Uploading ${file.name}: ${fmtBytes(ev.loaded)} of ${fmtBytes(file.size)} (${Math.round(ev.loaded / file.size * 100)}%). Keep this page open.`);
  };
  xhr.onload = () => {
    img.upload = null;
    if (xhr.status === 200) setImgResult("good", `Uploaded ${file.name}; it is being checked.`);
    else {
      let msg = `${xhr.status} ${xhr.statusText}`;
      try { msg = JSON.parse(xhr.responseText).detail || msg; } catch { /* not JSON */ }
      setImgResult("critical", `Upload failed: ${msg}`);
    }
    clearTimeout(pollTimer);
    tick();
  };
  xhr.onerror = () => { img.upload = null; setImgResult("critical", "Upload failed: the connection dropped."); };
  xhr.send(file);
  setImgResult("pending", `Uploading ${file.name}…`);
}

async function renderImagesPage() {
  setCrumbs(`<a href="#/">Fleet</a> / images`);
  ensureImagesLayout();
  const d = await api("/api/images");
  img.store = d;
  const root = $("#img-root");
  root.querySelector(".img-where").textContent = `${d.store}${isNum(d.free_bytes) ? ` · ${fmtBytes(d.free_bytes)} free` : ""}`;
  const rows = d.images.map((r) => [
    `<b>${esc(r.name)}</b>${r.error ? `<div class="warn-text">${esc(r.error)}</div>` : ""}`,
    esc(IMG_SOURCE[r.source] || r.source),
    r.image_size ? fmtBytes(r.image_size) : dash,
    imgBadge(r),
    esc(r.release_date || fmtTime(r.added)),
    r.source !== "folder" && isAdmin() ? `<button type="button" class="btn img-del" data-id="${r.id}">Delete</button>` : "",
  ]);
  root.querySelector(".img-table").innerHTML = d.images.length
    ? table(["Image", "From", "Size", "Status", "Released / added", ""], rows)
    : `<div class="muted">No images yet. Add one from the Raspberry Pi OS list, upload one, or list a folder of your own as <span class="mono">image_dirs</span> in hub.yaml.</div>`;
  root.querySelectorAll(".img-del").forEach((b) => b.addEventListener("click", () => confirmClick(b, async () => {
    try { await apiSend("DELETE", `/api/images/${b.dataset.id}`); } catch (err) { setImgResult("critical", err.message); }
    clearTimeout(pollTimer);
    tick();
  })));
  root.querySelector(".img-notes").innerHTML = [
    d.image_dirs.length ? `Also listing ${d.image_dirs.map((x) => `<span class="mono">${esc(x)}</span>`).join(", ")}.` : "",
    d.join_ready ? "" : `Disks that <b>join the cluster</b> need <span class="mono">pimon_repo</span> in hub.yaml (where a new Pi clones pimon from).`,
    "Write an image from a node's page: <b>Write image</b>.",
  ].filter(Boolean).join(" ");
  renderProfiles((await api("/api/images/profiles")).profiles);
}

// ---- profiles

const PROF_PRESETS = {
  "usb-boot": {
    label: "Boot from USB SSD first (Pi 4)",
    note: "Sets the Pi's EEPROM boot order to USB, then SD card. It is applied on the Pi this disk first boots in, so it can later boot an SSD with no card in.",
    spec: {
      commands: ["cfg=$(mktemp) && rpi-eeprom-config >\"$cfg\" && sed -i '/^BOOT_ORDER=/d' \"$cfg\" && echo BOOT_ORDER=0xf14 >>\"$cfg\" && rpi-eeprom-config --apply \"$cfg\""],
      reboot: true,
    },
  },
  "nvme-boot": {
    label: "NVMe SSD, boot from it first (Pi 5)",
    note: "Turns the PCIe slot on at Gen 3 speed and sets the EEPROM boot order to NVMe, then SD, then USB.",
    spec: {
      config_txt: ["[pi5]", "dtparam=pciex1", "dtparam=pciex1_gen=3", "[all]"],
      commands: ["cfg=$(mktemp) && rpi-eeprom-config >\"$cfg\" && sed -i '/^BOOT_ORDER=/d' \"$cfg\" && echo BOOT_ORDER=0xf416 >>\"$cfg\" && rpi-eeprom-config --apply \"$cfg\""],
      reboot: true,
    },
  },
  containers: {
    label: "Containers (k3s / Docker)",
    note: "Memory cgroups on the kernel command line, bridge and overlay modules, IP forwarding.",
    spec: {
      cmdline_add: ["cgroup_memory=1", "cgroup_enable=memory"],
      modules: ["overlay", "br_netfilter"],
      sysctl: { "net.ipv4.ip_forward": "1", "net.bridge.bridge-nf-call-iptables": "1", "net.bridge.bridge-nf-call-ip6tables": "1" },
    },
  },
  overclock: {
    label: "Overclock Pi 4 to 2.0 GHz",
    note: "Needs a heatsink or fan; run an assessment afterwards to check it is stable.",
    spec: { config_txt: ["[pi4]", "over_voltage=6", "arm_freq=2000", "[all]"] },
  },
  headless: {
    label: "Headless server",
    note: "No audio, no Bluetooth; verbose boot messages.",
    spec: { config_txt: ["dtparam=audio=off", "dtoverlay=disable-bt"], cmdline_remove: ["quiet", "splash"] },
  },
  fan: {
    label: "Fan on GPIO 14, on at 60 °C",
    note: "A simple on/off fan driven from GPIO 14 (via a transistor).",
    spec: { config_txt: ["dtoverlay=gpio-fan,gpiopin=14,temp=60000"] },
  },
};

const prof = { list: [], editing: undefined };

function profSummary(spec) {
  const n = (a) => (Array.isArray(a) ? a.length : Object.keys(a || {}).length);
  return [
    n(spec.config_txt) && `config.txt ${n(spec.config_txt)} line${n(spec.config_txt) > 1 ? "s" : ""}`,
    (n(spec.cmdline_add) || n(spec.cmdline_remove)) && "kernel options",
    n(spec.sysctl) && "sysctl",
    (n(spec.modules) || n(spec.blacklist)) && "modules",
    n(spec.packages) && `${n(spec.packages)} package${n(spec.packages) > 1 ? "s" : ""}`,
    n(spec.files) && `${n(spec.files)} file${n(spec.files) > 1 ? "s" : ""}`,
    n(spec.commands) && `${n(spec.commands)} command${n(spec.commands) > 1 ? "s" : ""}`,
    spec.reboot && "reboots",
  ].filter(Boolean).join(" · ") || "nothing yet";
}

function setProfResult(kind, msg) {
  const el = $("#img-root .prof-result");
  if (!el) return;
  const cls = { good: "ok-box", critical: "error-box" }[kind];
  el.innerHTML = msg ? `<div class="${cls}">${esc(msg)}</div>` : "";
}

function renderProfiles(list) {
  prof.list = list;
  const box = $("#img-root .prof-table");
  if (!box) return;
  const rows = list.map((r) => [
    `<b>${esc(r.name)}</b>${r.description ? `<div class="muted">${esc(r.description)}</div>` : ""}`,
    esc(profSummary(r.spec)),
    `${esc(fmtAgo(r.updated))}${r.updated_by ? ` <span class="muted">by ${esc(r.updated_by)}</span>` : ""}`,
    isAdmin() ? `<button type="button" class="btn prof-ed" data-id="${r.id}">Edit</button> <button type="button" class="btn prof-del" data-id="${r.id}">Delete</button>` : "",
  ]);
  box.innerHTML = list.length ? table(["Profile", "Changes", "Updated", ""], rows)
    : `<div class="muted">No profiles yet. A profile is picked when writing a disk; start one from a ready-made set (SSD boot, containers, overclock…) with <b>New profile…</b>.</div>`;
  box.querySelectorAll(".prof-ed").forEach((b) => b.addEventListener("click", () => editProfile(prof.list.find((r) => String(r.id) === b.dataset.id))));
  box.querySelectorAll(".prof-del").forEach((b) => b.addEventListener("click", () => confirmClick(b, async () => {
    try { await apiSend("DELETE", `/api/images/profiles/${b.dataset.id}`); setProfResult("good", "Profile deleted."); } catch (err) { setProfResult("critical", err.message); }
    clearTimeout(pollTimer);
    tick();
  })));
}

const lines = (t) => t.split("\n").map((x) => x.trim()).filter(Boolean);
const words = (t) => t.split(/\s+/).filter(Boolean);

function profFileRow(f = { path: "", mode: "0644", content: "" }) {
  return `<div class="prof-file"><div class="prof-file-head">
      <input type="text" class="pf-path mono" placeholder="/etc/…" value="${esc(f.path)}">
      <input type="text" class="pf-mode mono" size="5" value="${esc(f.mode)}" title="permissions">
      <button type="button" class="btn pf-del">Remove</button></div>
    <textarea class="pf-content mono" rows="4">${esc(f.content)}</textarea></div>`;
}

function editProfile(row) {
  const box = $("#img-root .prof-edit");
  const spec = row?.spec || {};
  prof.editing = row?.id ?? null;
  const sysctl = Object.entries(spec.sysctl || {}).map(([k, v]) => `${k} = ${v}`).join("\n");
  box.innerHTML = `<form class="stz-form prof-form" onsubmit="return false" autocomplete="off">
    <h3>${row ? `Edit ${esc(row.name)}` : "New profile"}</h3>
    <div class="prof-presets muted">Add a ready-made set: ${Object.entries(PROF_PRESETS).map(([k, v]) => `<button type="button" class="btn pf-preset" data-k="${k}" title="${esc(v.note)}">${esc(v.label)}</button>`).join(" ")}</div>
    <div class="stz-grid">
      <div>
        <label>Name <input type="text" class="pf-name" pattern="[A-Za-z0-9_-]{1,64}" value="${esc(row?.name || "")}" placeholder="k3s-ssd"></label>
        <label>Description <input type="text" class="pf-desc" value="${esc(row?.description || "")}"></label>
        <h4>Boot partition <span class="muted">(changed as the disk is written)</span></h4>
        <label>config.txt lines <span class="muted">added in their own block at the end; use [pi4], [pi5], [all] for one board</span>
          <textarea class="pf-config mono" rows="5" placeholder="dtparam=audio=off">${esc((spec.config_txt || []).join("\n"))}</textarea></label>
        <label>Kernel options to add <span class="muted">space separated; key=value replaces the image's value</span>
          <input type="text" class="pf-cadd mono" value="${esc((spec.cmdline_add || []).join(" "))}" placeholder="cgroup_memory=1 cgroup_enable=memory"></label>
        <label>Kernel options to remove <span class="muted">a bare name removes every value of it</span>
          <input type="text" class="pf-crem mono" value="${esc((spec.cmdline_remove || []).join(" "))}" placeholder="quiet splash"></label>
      </div>
      <div>
        <h4>First boot <span class="muted">(once the network is up; logged in /var/log/pimon-firstboot.log)</span></h4>
        <label>sysctl <span class="muted">key = value, one per line</span><textarea class="pf-sysctl mono" rows="3">${esc(sysctl)}</textarea></label>
        <label>Kernel modules to load <input type="text" class="pf-mods mono" value="${esc((spec.modules || []).join(" "))}"></label>
        <label>Kernel modules to block <input type="text" class="pf-black mono" value="${esc((spec.blacklist || []).join(" "))}"></label>
        <label>apt packages <input type="text" class="pf-pkgs mono" value="${esc((spec.packages || []).join(" "))}" placeholder="htop iotop"></label>
        <label>Commands <span class="muted">one per line, run as root with bash, in order</span><textarea class="pf-cmds mono" rows="3">${esc((spec.commands || []).join("\n"))}</textarea></label>
        <label class="pf-inline"><input type="checkbox" class="pf-reboot" ${spec.reboot ? "checked" : ""}> Reboot when done <span class="muted">(needed for modules and the EEPROM boot order)</span></label>
      </div>
    </div>
    <h4>Files <button type="button" class="btn pf-addfile">Add a file</button> <span class="muted">under /etc, /usr/local, /opt, /srv, /home, /root or /var/lib</span></h4>
    <div class="pf-files">${(spec.files || []).map(profFileRow).join("")}</div>
    <div class="stz-run"><button type="button" class="btn primary pf-save">Save</button> <button type="button" class="btn pf-cancel">Cancel</button></div>
  </form>`;
  const form = box.querySelector("form");
  const q = (c) => form.querySelector(c);
  const wireFiles = () => form.querySelectorAll(".pf-del").forEach((b) => { b.onclick = () => b.closest(".prof-file").remove(); });
  wireFiles();
  q(".pf-addfile").addEventListener("click", () => { q(".pf-files").insertAdjacentHTML("beforeend", profFileRow()); wireFiles(); });
  q(".pf-cancel").addEventListener("click", () => { box.innerHTML = ""; prof.editing = undefined; });
  form.querySelectorAll(".pf-preset").forEach((b) => b.addEventListener("click", () => {
    const p = PROF_PRESETS[b.dataset.k].spec;
    const addLines = (c, xs) => { if (xs?.length) q(c).value = [...lines(q(c).value), ...xs].join("\n"); };
    const addWords = (c, xs) => { if (xs?.length) q(c).value = [...new Set([...words(q(c).value), ...xs])].join(" "); };
    addLines(".pf-config", p.config_txt);
    addWords(".pf-cadd", p.cmdline_add);
    addWords(".pf-crem", p.cmdline_remove);
    addLines(".pf-sysctl", Object.entries(p.sysctl || {}).map(([k, v]) => `${k} = ${v}`));
    addWords(".pf-mods", p.modules);
    addLines(".pf-cmds", p.commands);
    if (p.reboot) q(".pf-reboot").checked = true;
    if (!q(".pf-name").value) q(".pf-name").value = b.dataset.k;
    setProfResult("good", `Added: ${PROF_PRESETS[b.dataset.k].label}. ${PROF_PRESETS[b.dataset.k].note}`);
  }));
  q(".pf-save").addEventListener("click", async () => {
    const sysctlObj = {};
    for (const l of lines(q(".pf-sysctl").value)) {
      const i = l.indexOf("=");
      if (i > 0) sysctlObj[l.slice(0, i).trim()] = l.slice(i + 1).trim();
    }
    const body = {
      name: q(".pf-name").value.trim(),
      description: q(".pf-desc").value.trim(),
      spec: {
        config_txt: q(".pf-config").value.split("\n").map((x) => x.trimEnd()).filter((x) => x.trim()),
        cmdline_add: words(q(".pf-cadd").value),
        cmdline_remove: words(q(".pf-crem").value),
        sysctl: sysctlObj,
        modules: words(q(".pf-mods").value),
        blacklist: words(q(".pf-black").value),
        packages: words(q(".pf-pkgs").value),
        files: [...form.querySelectorAll(".prof-file")].map((f) => ({
          path: f.querySelector(".pf-path").value.trim(),
          mode: f.querySelector(".pf-mode").value.trim() || "0644",
          content: f.querySelector(".pf-content").value,
        })).filter((f) => f.path),
        commands: lines(q(".pf-cmds").value),
        reboot: q(".pf-reboot").checked,
      },
    };
    try {
      if (prof.editing) await apiSend("PUT", `/api/images/profiles/${prof.editing}`, body);
      else await apiSend("POST", "/api/images/profiles", body);
      box.innerHTML = "";
      prof.editing = undefined;
      setProfResult("good", `Saved ${body.name}.`);
    } catch (err) {
      setProfResult("critical", err.message);
    }
    clearTimeout(pollTimer);
    tick();
  });
  box.scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---- writing an image on a node

const wr = { node: null, disks: null, status: null, images: null, profiles: [], groups: [], lastJob: null, busy: false };
const WR_KEY = "pimon.write";
const WR_PHASE = { launching: "Starting", writing: "Writing", verifying: "Verifying", "first-boot setup": "First-boot setup", done: "Done", failed: "Failed", stopped: "Stopped" };

function imageCard(node, st) {
  const job = st.job;
  let b = badge("offline", "Idle");
  if (st.running) b = badge("warning", `${WR_PHASE[job?.phase] || "Writing"} ${wrPercent(job)}%`);
  else if (job?.status === "done") b = badge("good", "Last write done");
  else if (job?.status === "failed" || job?.status === "stopped") b = badge("critical", job.status === "failed" ? "Last write failed" : "Last write stopped");
  return `<a class="card svc-card" href="#/node/${enc(node)}/image">
    <div class="card-head"><span class="name">Write image</span><span class="muted">SD card / SSD</span></div>
    <div class="svc-card-row">${b}</div>
    <div class="svc-card-foot muted"><span>${esc(job?.finished ? `${job.image} · ${fmtAgo(job.finished)}` : "Raspberry Pi OS onto a disk attached here")}</span><span class="go">Manage →</span></div>
  </a>`;
}

function wrPercent(job) {
  const size = job?.source?.image_size;
  if (!size) return 0;
  const done = job.phase === "verifying" ? job.verified : job.phase === "writing" ? job.written : size;
  return Math.min(100, Math.floor((done || 0) / size * 100));
}

function ensureWriteLayout(node) {
  if ($("#wr-root")?.dataset.node === node) return;
  const saved = JSON.parse(localStorage.getItem(WR_KEY) || "{}");
  const tz = saved.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/London";
  const user = saved.user || (/^[a-z_][a-z0-9_-]{0,31}$/.test(me.user || "") ? me.user : "");
  view.innerHTML = `<div id="wr-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head"><h2>Write a disk image</h2><span class="muted">on ${esc(node)}</span>
        <span class="wr-status"></span><span class="spacer"></span>
        <div class="svc-actions"><button type="button" class="btn danger wr-stop" hidden>Stop</button></div></div>
      <div class="wr-confirm"></div>
      <div class="svc-result wr-result" role="status" aria-live="polite"></div>
      <div class="wr-live"></div>
      <form class="wr-form stz-form" onsubmit="return false" autocomplete="off">
        <div class="stz-grid">
          <div>
            <h3>1 · Disk <button type="button" class="btn wr-refresh">Refresh</button></h3>
            <div class="wr-disks muted">Looking for disks…</div>
            <h3>2 · Image <a href="#/images" class="muted">manage images →</a></h3>
            <select class="wr-image"></select>
            <label>Profile <span class="muted">boot, kernel and system settings (<a href="#/images">edit profiles</a>)</span><select class="wr-profile"><option value="">(none)</option></select></label>
            <div class="muted wr-prof-note"></div>
            <h3>3 · After writing</h3>
            <fieldset>
              <label><input type="radio" name="mode" value="join" checked> <b>Join the cluster</b> <span class="muted">installs pimon on first boot and joins with a one-use code</span></label>
              <label><input type="radio" name="mode" value="standalone"> <b>Standalone</b> <span class="muted">just the settings below; no pimon</span></label>
            </fieldset>
            <div class="wr-join">
              <label>Group <select class="wr-group"></select></label>
              <label><input type="checkbox" class="wr-assess" checked> Assess it once it joins (full stress test)</label>
              <div class="muted wr-join-note"></div>
            </div>
          </div>
          <div>
            <h3>4 · First-boot settings</h3>
            <label>Hostname <input type="text" class="wr-host" required pattern="[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?" placeholder="pi-node2"></label>
            <label>User <input type="text" class="wr-user" value="${esc(user)}" pattern="[a-z_][a-z0-9_-]{0,31}"></label>
            <label>Password <input type="password" class="wr-pass" minlength="8" placeholder="optional with an SSH key" autocomplete="new-password"></label>
            <label>SSH public keys <span class="muted">one per line</span><textarea class="wr-keys mono" rows="3" placeholder="ssh-ed25519 AAAA… you@laptop">${esc(saved.ssh_keys || "")}</textarea></label>
            <label>Time zone <input type="text" class="wr-tz" value="${esc(tz)}"></label>
            <label>Keyboard <input type="text" class="wr-kb" value="${esc(saved.keyboard || "gb")}" size="6"></label>
            <details class="wr-wifi"><summary>Wi-Fi <span class="muted">(leave closed for Ethernet)</span></summary>
              <label>SSID <input type="text" class="wr-ssid" value="${esc(saved.ssid || "")}"></label>
              <label>Password <input type="password" class="wr-wpass" autocomplete="new-password"></label>
              <label>Country <input type="text" class="wr-wcountry" value="${esc(saved.country || "GB")}" size="3"></label>
            </details>
          </div>
        </div>
        <div class="stz-run"><button type="button" class="btn primary wr-go">Write…</button> <span class="muted wr-hint"></span></div>
      </form>
      <details class="wr-log"><summary>Log</summary><pre class="mono out"></pre></details>
    </section></div>`;
  const root = $("#wr-root");
  root.querySelector(".wr-refresh").addEventListener("click", () => loadDisks(node));
  root.querySelector(".wr-stop").addEventListener("click", (ev) => confirmClick(ev.target, () => writeCall(node, "stop")));
  root.querySelector(".wr-go").addEventListener("click", () => confirmWrite(root, node));
  root.querySelector("form").addEventListener("input", () => updateWriteForm(root));
  root.querySelector("form").addEventListener("change", () => updateWriteForm(root));
  wr.node = node;
  wr.lastJob = null;
  wr.disks = null;
  loadDisks(node);
}

async function loadDisks(node) {
  const box = $("#wr-root .wr-disks");
  if (!box) return;
  box.textContent = "Looking for disks…";
  try {
    wr.disks = (await apiSend("GET", `/api/nodes/${enc(node)}/disks`)).disks;
  } catch (err) {
    box.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
    return;
  }
  const picked = box.querySelector("input:checked")?.value;
  box.classList.remove("muted");
  box.innerHTML = wr.disks.length ? wr.disks.map((d) => {
    const what = [d.vendor, d.model].filter(Boolean).join(" ") || d.name;
    return `<label class="wr-disk ${d.usable ? "" : "dim"}"><input type="radio" name="disk" value="${esc(d.path)}" ${d.usable ? "" : "disabled"} ${picked === d.path ? "checked" : ""}>
      <b class="mono">${esc(d.path)}</b> ${esc(what)} · ${fmtBytes(d.size)}${d.transport ? ` · ${esc(d.transport)}` : ""}${d.partitions.length ? ` <span class="muted">(${d.partitions.length} partition${d.partitions.length > 1 ? "s" : ""}: ${esc(d.partitions.map((p) => p.label || p.fstype || "?").join(", "))})</span>` : ""}
      ${d.usable ? "" : `<div class="muted">${esc(d.reason)}</div>`}</label>`;
  }).join("") : `<div class="muted">No disks found.</div>`;
  if (!wr.disks.some((d) => d.usable)) box.insertAdjacentHTML("beforeend", `<div class="muted">Plug an SD card reader or SSD into this Pi, then Refresh.</div>`);
  updateWriteForm($("#wr-root"));
}

function writePlan(root) {
  const val = (c) => root.querySelector(c).value.trim();
  const mode = root.querySelector("input[name=mode]:checked").value;
  const wifiOpen = root.querySelector(".wr-wifi").open && val(".wr-ssid");
  const settings = {
    hostname: val(".wr-host"), user: val(".wr-user"),
    password: root.querySelector(".wr-pass").value || null,
    ssh_keys: val(".wr-keys").split("\n").map((k) => k.trim()).filter(Boolean),
    timezone: val(".wr-tz"), keyboard: val(".wr-kb"),
    wifi: wifiOpen ? { ssid: val(".wr-ssid"), password: root.querySelector(".wr-wpass").value, country: val(".wr-wcountry").toUpperCase() } : null,
  };
  const diskPath = root.querySelector("input[name=disk]:checked")?.value;
  const disk = wr.disks?.find((d) => d.path === diskPath);
  const image = wr.images?.find((i) => String(i.id) === root.querySelector(".wr-image").value);
  const profile = wr.profiles?.find((r) => String(r.id) === root.querySelector(".wr-profile").value) || null;
  return { mode, settings, disk, image, profile, group: root.querySelector(".wr-group").value || null, assess: root.querySelector(".wr-assess").checked };
}

function updateWriteForm(root) {
  if (!root) return;
  const p = writePlan(root);
  const joinReady = img.store?.join_ready;
  root.querySelector(".wr-join").classList.toggle("dim", p.mode !== "join");
  root.querySelector(".wr-prof-note").textContent = p.profile ? profSummary(p.profile.spec) : "";
  root.querySelector(".wr-join-note").innerHTML = p.mode === "join" && !joinReady
    ? `<span class="warn-text">Set <span class="mono">pimon_repo</span> in hub.yaml first.</span>` : "";
  const problems = [
    !p.disk && "pick a disk",
    !p.image && "pick an image",
    p.disk && p.image && p.disk.size < p.image.image_size && "the image is bigger than the disk",
    !/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(p.settings.hostname) && "a hostname (lower-case letters, digits, -)",
    !/^[a-z_][a-z0-9_-]{0,31}$/.test(p.settings.user) && "a user name",
    !p.settings.password && !p.settings.ssh_keys.length && "a password or an SSH key",
    p.settings.password && p.settings.password.length < 8 && "a password of 8+ characters",
    p.mode === "join" && !joinReady && "pimon_repo in hub.yaml",
  ].filter(Boolean);
  root.querySelector(".wr-hint").textContent = problems.length ? `Needs: ${problems.join(", ")}.` : "";
  root.querySelector(".wr-go").disabled = wr.busy || wr.status?.running || problems.length > 0;
}

function confirmWrite(root, node) {
  const p = writePlan(root);
  const what = [p.disk.vendor, p.disk.model].filter(Boolean).join(" ");
  askConfirm(root.querySelector(".wr-confirm"), {
    title: `Erase ${p.disk.path} on ${node} and write ${p.image.name}?`,
    body: `Everything on ${esc(p.disk.path)} (${esc(what)}, ${fmtBytes(p.disk.size)}) is lost. ` +
      `It then boots as <b>${esc(p.settings.hostname)}</b> with user <b>${esc(p.settings.user)}</b>` +
      (p.profile ? `, set up with profile <b>${esc(p.profile.name)}</b> (${esc(profSummary(p.profile.spec))})` : "") +
      (p.mode === "join" ? `, installs pimon and joins the cluster${p.group ? ` in ${esc(p.group)}` : ""}${p.assess ? ", then gets assessed" : ""}. The one-use join code is stored on the card until first boot.` : ".") +
      " Writing, checking and reading back takes a few minutes per GB.",
    action: "Erase and write",
    danger: true,
  }, () => {
    const s = p.settings;
    localStorage.setItem(`${WR_KEY}.profile`, p.profile ? String(p.profile.id) : "");
    localStorage.setItem(WR_KEY, JSON.stringify({ user: s.user, ssh_keys: s.ssh_keys.join("\n"), timezone: s.timezone, keyboard: s.keyboard, ssid: s.wifi?.ssid || "", country: s.wifi?.country || "GB" }));
    writeCall(node, "start", {
      image_id: p.image.id, disk: p.disk.path, disk_id: p.disk.id, mode: p.mode, settings: s,
      profile_id: p.profile ? p.profile.id : null,
      ...(p.mode === "join" ? { group: p.group, assess: p.assess } : {}),
    });
  });
}

function setWrResult(kind, msg, extra) {
  const el = $("#wr-root .wr-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box" }[kind];
  const out = typeof extra === "string" ? extra : extra?.output;
  el.innerHTML = msg ? `<div class="${cls}">${kind !== "pending" ? badge(kind, kind === "good" ? "Done" : "Failed") + " " : ""}<span class="msg">${esc(msg)}</span>${out ? `<pre class="mono out">${esc(out)}</pre>` : ""}</div>` : "";
}

async function writeCall(node, what, body) {
  wr.busy = true;
  setWrResult("pending", what === "start" ? "Starting the write…" : "Stopping…");
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/image/${what}`, body);
    $("#wr-root .wr-pass").value = "";
    $("#wr-root .wr-wpass").value = "";
    setWrResult("pending", what === "start" ? "Writing. Progress below; the page can be closed, the write carries on." : "Stopping the write…");
  } catch (err) {
    setWrResult("critical", err.message, err.detail);
  } finally {
    wr.busy = false;
    clearTimeout(pollTimer);
    tick();
  }
}

function writeLive(st) {
  const job = st.job;
  if (!job || !job.source) return "";
  const size = job.source.image_size;
  const bar = (label, done) => meter(`${label} ${fmtBytes(done || 0)} of ${fmtBytes(size)}`, size ? (done || 0) / size * 100 : 0);
  const eta = st.running && job.phase === "writing" && job.rate ? ` · about ${fmtDuration((size - (job.written || 0)) / job.rate)} left at ${fmtRate(job.rate)}` : "";
  return `<div class="stz-phase"><b>${esc(job.image)}</b> → <span class="mono">${esc(job.disk?.path)}</span> <span class="muted">(${esc(job.mode)}) · started ${esc(fmtTime(job.started))}${eta}</span></div>
    ${bar("Written", job.written)}${bar("Verified", job.verified)}
    ${job.error ? `<div class="warn-box">${esc(job.error)}</div>` : ""}`;
}

async function renderWritePage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / write image`);
  ensureWriteLayout(node);
  const [st, store, cluster, profiles] = await Promise.all([
    apiSend("GET", `/api/nodes/${enc(node)}/image`),
    api("/api/images"),
    api("/api/cluster").catch(() => ({ groups: [] })),
    api("/api/images/profiles").catch(() => ({ profiles: [] })),
  ]);
  const root = $("#wr-root");
  if (!root || root.dataset.node !== node) return;
  wr.status = st;
  img.store = store;
  if (!st.configured) {
    root.querySelector(".wr-form").innerHTML = `<div class="warn-box">Image writing is turned off in this node's helper.yaml (<span class="mono">imaging: {enabled: false}</span>).</div>`;
    return;
  }
  // Image and group choices: refill only when they change, keeping the pick.
  const ready = store.images.filter((i) => i.status === "ready");
  const sel = root.querySelector(".wr-image");
  const key = ready.map((i) => i.id).join(",");
  if (sel.dataset.key !== key) {
    const was = sel.value;
    sel.innerHTML = ready.length ? ready.map((i) => `<option value="${i.id}" ${String(i.id) === was ? "selected" : ""}>${esc(i.name)} · ${fmtBytes(i.image_size)}</option>`).join("")
      : `<option value="">(no images ready: add one on the Images page)</option>`;
    sel.dataset.key = key;
  }
  wr.images = ready;
  wr.profiles = profiles.profiles;
  const psel = root.querySelector(".wr-profile");
  const pkey = wr.profiles.map((r) => `${r.id}:${r.name}`).join(",");
  if (psel.dataset.key !== pkey) {
    const was = psel.value || localStorage.getItem(`${WR_KEY}.profile`) || "";
    psel.innerHTML = [`<option value="">(none)</option>`, ...wr.profiles.map((r) => `<option value="${r.id}" ${String(r.id) === was ? "selected" : ""}>${esc(r.name)}</option>`)].join("");
    psel.dataset.key = pkey;
  }
  const gsel = root.querySelector(".wr-group");
  const gkey = (cluster.groups || []).join("\u0000");
  if (gsel.dataset.key !== gkey) {
    const was = gsel.value;
    gsel.innerHTML = [`<option value="">(no group)</option>`, ...(cluster.groups || []).map((g) => `<option ${g === was ? "selected" : ""}>${esc(g)}</option>`)].join("");
    gsel.dataset.key = gkey;
  }
  const job = st.job;
  let statusBadge = badge("offline", "Idle");
  if (st.running) statusBadge = badge("warning", `${WR_PHASE[job?.phase] || "Writing"} ${wrPercent(job)}%`);
  else if (job?.status === "done") statusBadge = badge("good", "Last write done");
  else if (job?.status) statusBadge = badge("critical", `Last write ${job.status}`);
  root.querySelector(".wr-status").innerHTML = statusBadge;
  root.querySelector(".wr-stop").hidden = !st.running;
  root.querySelector(".wr-form").classList.toggle("dim", !!st.running);
  root.querySelector(".wr-live").innerHTML = writeLive(st);
  root.querySelector(".wr-log pre").textContent = st.log || "";
  // Tell the person when a write they watched finishes.
  const jobKey = job ? String(job.started) : "";
  if (wr.lastJob === null) wr.lastJob = st.running ? "" : jobKey;
  else if (job && !st.running && wr.lastJob !== jobKey) {
    wr.lastJob = jobKey;
    if (job.status === "done") {
      setWrResult("good", `${job.image} is on ${job.disk.path}, verified. ${job.mode === "join" ? "Move it to the new Pi and power it up: it joins the cluster by itself within a few minutes of booting (see Cluster)." : "Move it to the Pi and power it up."}`);
      loadDisks(node);
    } else {
      setWrResult("critical", job.error || `The write ${job.status}.`);
    }
  }
  updateWriteForm(root);
}

// ---------------------------------------------------------------- Wi-Fi

const wf = { node: null, status: null, fetched: 0, busy: false, built: new Map(), scans: new Map() };
const WF_ROLES = ["client", "ap", "monitor"];
const WF_ROLE_NAME = { client: "Client", ap: "Access point", monitor: "Monitor" };
const WF_SEC = { "wpa-psk": "WPA2/WPA3 personal", sae: "WPA3 only", open: "Open (no password)" };
const WF_AP_SEC = { "wpa-psk": "WPA2 personal", sae: "WPA3 personal", open: "Open (no password)" };
const wfRadioName = (r) => r.usb?.product || r.driver || r.phy;
const wfSetName = (set) => set.map((x) => WF_ROLE_NAME[x]).join(" + ");
const wfChanLabel = (c) => `${c.channel} (${c.freq} MHz)${c.radar ? " · radar" : c.no_ir ? " · listen only" : ""}`;
const wfApChannels = (r, band) => r.channels.filter((c) => c.band === band && !c.disabled && !c.no_ir && !c.radar);

function wifiState(st) {
  const radios = st.radios || [];
  if (!radios.length) return ["offline", "No radios"];
  if (radios.some((r) => r.rfkill?.hard || r.rfkill?.soft)) return ["critical", "Radio blocked"];
  if (!st.country || st.country === "00") return ["warning", "Country not set"];
  const roles = radios.flatMap((r) => Object.entries(r.config || {}));
  if (!roles.length) return ["offline", "Not configured"];
  const down = roles.filter(([role, c]) => role !== "monitor" && !c.active).length;
  if (down) return ["warning", `${plural(down, "role")} down`];
  return ["good", `${plural(roles.length, "role")} up`];
}

function wifiCard(node, st) {
  const [kind, label] = wifiState(st);
  const radios = st.radios || [];
  const line = radios.map((r) => {
    const roles = Object.keys(r.config || {}).map((x) => WF_ROLE_NAME[x]).join(" + ");
    return `${r.primary || r.phy}: ${roles || "idle"}`;
  }).join(" · ");
  return `<a class="card svc-card" href="#/node/${enc(node)}/wifi">
    <div class="card-head"><span class="name">Wi-Fi</span><span class="muted">${esc(plural(radios.length, "radio"))}${st.country ? ` · ${esc(st.country)}` : ""}</span></div>
    <div class="svc-card-row">${badge(kind, label)}</div>
    <div class="svc-card-foot muted"><span>${esc(line || "client, access point, monitor")}</span><span class="go">Manage →</span></div>
  </a>`;
}

function ensureWifiLayout(node) {
  if ($("#wf-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="wf-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head">
        <h2>Wi-Fi</h2><span class="wf-status"></span><span class="spacer"></span>
        <div class="svc-actions"><button type="button" class="btn wf-refresh">Refresh</button></div>
      </div>
      <div class="svc-result wf-result" role="status" aria-live="polite"></div>
      <div class="wf-notes"></div>
      <div class="wf-country"></div>
    </section>
    <div class="wf-radios"></div>
  </div>`;
  Object.assign(wf, { node, status: null, fetched: 0, busy: false, built: new Map(), scans: new Map() });
  const root = $("#wf-root");
  root.querySelector(".wf-refresh").addEventListener("click", () => { wf.fetched = 0; clearTimeout(pollTimer); tick(); });
  root.querySelector(".wf-country").addEventListener("click", (ev) => {
    if (!ev.target.closest(".wf-set-country")) return;
    const code = root.querySelector(".wf-country-input").value.trim().toUpperCase();
    if (!/^[A-Z]{2}$/.test(code)) { setWfResult("warning", "Enter a two-letter country code, e.g. GB."); return; }
    wifiCall(node, "PUT", "wifi/country", { country: code }, `Wi-Fi country set to ${code}.`);
  });
  root.querySelector(".wf-radios").addEventListener("click", (ev) => onWifiClick(node, ev));
  root.querySelector(".wf-radios").addEventListener("input", (ev) => {
    const sec = ev.target.closest(".wf-radio");
    if (sec) updateWifiForm(sec);
  });
}

function setWfResult(kind, msg, extra) {
  const el = $("#wf-root .wf-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box", warning: "warn-box" }[kind];
  const label = { good: "Done", critical: "Failed", warning: "Note" }[kind];
  const blocks = [];
  if (typeof extra === "string") blocks.push(extra);
  else if (extra) {
    if (extra.output) blocks.push(extra.output);
    if (extra.recovery?.errors?.length) blocks.push(`Rollback problems:\n${extra.recovery.errors.join("\n")}`);
  }
  el.innerHTML = `<div class="${cls}">${label ? badge(kind, label) + " " : ""}<span class="msg">${esc(msg)}</span>${blocks.map((b) => `<details open><summary>Output</summary><pre class="mono out">${esc(b)}</pre></details>`).join("")}</div>`;
}

async function wifiCall(node, method, path, body, okMsg) {
  wf.busy = true;
  setWfResult("pending", method === "PUT" && path.startsWith("wifi/radios") ? "Applying… joining a network or starting an access point can take up to a minute." : "Working…");
  try {
    const r = await apiSend(method, `/api/nodes/${enc(node)}/${path}`, body);
    const notes = r?.notes?.length ? ` ${r.notes.map((n) => n[0].toUpperCase() + n.slice(1)).join(". ")}.` : "";
    setWfResult("good", okMsg + notes);
    return r;
  } catch (err) {
    if (err.status === 409 && err.detail?.needs_force) {
      setWfResult("warning", err.message);
      askConfirm($("#wf-root .wf-confirm-" + path.split("/")[2]) || $("#wf-root .wf-notes"), {
        title: "This radio carries the node's network connection",
        body: "If the new settings fail to connect, the node drops off the network until it is fixed on site (pimon rolls back what it can). Go ahead?",
        action: "Apply anyway",
        danger: true,
      }, () => wifiCall(node, method, path, { ...body, force: true }, okMsg));
      return null;
    }
    setWfResult("critical", err.message, err.detail);
    return null;
  } finally {
    wf.busy = false;
    wf.fetched = 0;
    clearTimeout(pollTimer);
    tick();
  }
}

function wifiCountryHtml(st) {
  const c = st.country;
  const notes = [];
  if (!c || c === "00") notes.push(`<div class="warn-box">${badge("warning", "Not set")} No Wi-Fi country is set, so the radios use the restrictive world rules: most 5 GHz channels cannot host an access point. Raspberry Pi OS may also keep Wi-Fi blocked until a country is set.</div>`);
  if (st.boot_country && st.saved_country && st.boot_country !== st.saved_country) {
    notes.push(`<div class="warn-box">The kernel command line sets <b>${esc(st.boot_country)}</b> at boot, which overrides ${esc(st.saved_country)} after a reboot: change <span class="mono">cfg80211.ieee80211_regdom</span> in <span class="mono">/boot/firmware/cmdline.txt</span> (or run <span class="mono">raspi-config</span>).</div>`);
  }
  return `<div class="wf-country-row">
      <span>Regulatory country: <b>${esc(c || "unknown")}</b>${st.boot_country ? ` <span class="muted">(boot: ${esc(st.boot_country)})</span>` : ""}</span>
      <span class="admin-only wf-country-set"><input type="text" class="wf-country-input" maxlength="2" size="3" value="${esc(st.saved_country || st.boot_country || (c && c !== "00" ? c : ""))}" placeholder="GB" autocomplete="off" spellcheck="false">
      <button type="button" class="btn wf-set-country">Set country</button></span>
    </div>${notes.join("")}`;
}

function wifiCapsHtml(r) {
  const bands = ["2.4", "5", "6"].map((b) => {
    const all = r.channels.filter((c) => c.band === b && !c.disabled);
    if (!all.length) return "";
    const ap = all.filter((c) => !c.no_ir && !c.radar).length;
    return `${b} GHz: ${all.length} channels (${ap} usable for an AP)`;
  }).filter(Boolean);
  const usb = r.usb;
  const speed = usb?.speed_mbps;
  const speedText = speed ? (speed >= 5000 ? `USB 3 (${speed / 1000} Gb/s)` : speed >= 480 ? "USB 2 (480 Mb/s)" : `${speed} Mb/s`) : "";
  const rows = [
    ["Hardware", `${esc(usb?.manufacturer ? `${usb.manufacturer} ` : "")}${esc(usb?.product || "")}${usb ? ` <span class="muted mono">${esc(usb.vendor_id)}:${esc(usb.product_id)}</span>` : esc(r.bus || "")}`],
    ["Driver", `<span class="mono">${esc(r.driver || "?")}</span> · ${esc(r.phy)} · <span class="mono">${esc(r.mac)}</span>`],
    ...(usb ? [["USB link", `${esc(speedText)}${speed && speed < 5000 && usb.usb_version && parseFloat(usb.usb_version) >= 3 ? ` <span class="warn-text">a USB 3 device running at USB 2 speed: try a blue (USB 3) port or another cable</span>` : ""}`]] : []),
    ["Bands", esc(bands.join(" · ") || "none enabled")],
    ["Modes", esc([...r.modes, ...r.software_modes.filter((m) => !r.modes.includes(m))].join(", "))],
    ["Can run at once", esc(r.allowed.filter((s) => s.length > 1).map(wfSetName).join("; ") || "one role at a time")
      + (r.multi_channel <= 1 && r.allowed.some((s) => s.length > 1) ? ' <span class="muted">(one channel shared by all roles)</span>' : "")],
    ...(r.rfkill && (r.rfkill.soft || r.rfkill.hard) ? [["Blocked", `<span class="warn-text">${r.rfkill.hard ? "hardware switch" : "software (rfkill); setting the country unblocks it"}</span>`]] : []),
  ];
  return kv(rows.map(([k, v]) => [k, v]));
}

function wifiIfacesHtml(r) {
  if (!r.interfaces.length) return `<div class="muted">No interfaces.</div>`;
  const rows = r.interfaces.map((i) => {
    const role = i.vif ? WF_ROLE_NAME[i.vif] : { managed: "Client", AP: "Access point", monitor: "Monitor" }[i.type] || i.type;
    const chan = i.channel ? `${i.channel} · ${i.freq} MHz${i.width ? ` · ${i.width}` : ""}` : "";
    let live = "";
    if (i.link) live = `${i.link.signal_dbm ?? "?"} dBm${i.link.tx_bitrate_mbps ? ` · ${i.link.tx_bitrate_mbps} Mb/s` : ""}`;
    else if (i.type === "AP") live = plural(i.stations || 0, "client");
    else if (i.type === "managed") live = "not connected";
    return [
      `<span class="mono">${esc(i.name)}</span>${i.default_route ? ` ${badge("warning", "default route")}` : ""}`,
      esc(role || ""),
      esc(i.ssid || i.link?.ssid || ""),
      esc(chan),
      esc(live),
      `<span class="mono">${esc((i.addresses || []).join(" "))}</span>`,
      esc(i.nm_state || (i.type === "monitor" ? "unmanaged" : "")),
    ];
  });
  return table(["Interface", "Role", "Network", "Channel", "Link", "Addresses", "NetworkManager"], rows);
}

function wfOpt(value, label, sel) { return `<option value="${esc(value)}"${String(value) === String(sel) ? " selected" : ""}>${esc(label)}</option>`; }

function wifiFormHtml(r) {
  const c = r.config?.client || {};
  const a = r.config?.ap || {};
  const m = r.config?.monitor || {};
  const has = (x) => !!r.config?.[x];
  const ip4 = c.ipv4 || {};
  const apBand = a.band || (wfApChannels(r, "5").length ? "5" : "2.4");
  const monChans = r.channels.filter((ch) => !ch.disabled);
  return `<form class="wf-form" onsubmit="return false">
    <fieldset class="wf-role" data-role="client">
      <legend><label><input type="checkbox" class="wf-on" ${has("client") ? "checked" : ""}> <b>Client</b> <span class="muted">join a Wi-Fi network</span></label></legend>
      <div class="wf-fields">
        <label>Network (SSID) <input type="text" name="ssid" maxlength="32" value="${esc(c.ssid || "")}" list="wf-ssids-${esc(r.id)}" autocomplete="off" spellcheck="false"></label>
        <datalist id="wf-ssids-${esc(r.id)}"></datalist>
        <label>Security <select name="security">${Object.entries(WF_SEC).map(([k, v]) => wfOpt(k, v, c.security || "wpa-psk")).join("")}</select></label>
        <label class="wf-psk">Passphrase <input type="password" name="psk" maxlength="64" autocomplete="new-password" placeholder="${c.has_psk ? "unchanged" : ""}"></label>
        <label class="wf-inline"><input type="checkbox" name="hidden" ${c.hidden ? "checked" : ""}> Hidden network</label>
        <label>Addressing <select name="ipmethod">${wfOpt("auto", "DHCP", ip4.method || "auto")}${wfOpt("manual", "Static", ip4.method)}</select></label>
        <div class="wf-static">
          <label>Address <input type="text" name="address" placeholder="192.168.1.60/24" value="${esc(ip4.address || "")}"></label>
          <label>Gateway <input type="text" name="gateway" placeholder="192.168.1.1" value="${esc(ip4.gateway || "")}"></label>
          <label>DNS <input type="text" name="dns" placeholder="192.168.1.182" value="${esc((ip4.dns || []).join(", "))}"></label>
        </div>
        <label>Route <select name="route">${wfOpt("backup", "Backup: Ethernet stays preferred", c.route || "backup")}${wfOpt("preferred", "Preferred over Ethernet", c.route)}</select></label>
      </div>
    </fieldset>
    <fieldset class="wf-role" data-role="ap">
      <legend><label><input type="checkbox" class="wf-on" ${has("ap") ? "checked" : ""}> <b>Access point</b> <span class="muted">serve a Wi-Fi network</span></label></legend>
      <div class="wf-fields">
        <label>Network (SSID) <input type="text" name="ssid" maxlength="32" value="${esc(a.ssid || "")}" autocomplete="off" spellcheck="false"></label>
        <label>Security <select name="security">${Object.entries(WF_AP_SEC).map(([k, v]) => wfOpt(k, v, a.security || "wpa-psk")).join("")}</select></label>
        <label class="wf-psk">Passphrase <input type="password" name="psk" maxlength="64" autocomplete="new-password" placeholder="${a.has_psk ? "unchanged" : "8-63 characters"}"></label>
        <label class="wf-inline"><input type="checkbox" name="hidden" ${a.hidden ? "checked" : ""}> Hidden network</label>
        <label>Band <select name="band">${["2.4", "5"].filter((b) => r.channels.some((ch) => ch.band === b)).map((b) => wfOpt(b, `${b} GHz${wfApChannels(r, b).length ? "" : " (no AP channels: set the country)"}`, apBand)).join("")}</select></label>
        <label>Channel <select name="channel" data-sel="${esc(a.channel ?? 0)}"></select></label>
        <div class="muted wf-follow" hidden>With the client on, the access point moves to the client's channel; this one is used only while the client is disconnected.</div>
        <label>Addressing <select name="ipmethod">${wfOpt("shared", "Share this Pi's connection (DHCP + NAT)", a.ipv4?.method || "shared")}${wfOpt("manual", "Static address only", a.ipv4?.method)}</select></label>
        <label>AP address <input type="text" name="address" value="${esc(a.ipv4?.address || "10.42.0.1/24")}"></label>
      </div>
    </fieldset>
    <fieldset class="wf-role" data-role="monitor">
      <legend><label><input type="checkbox" class="wf-on" ${has("monitor") ? "checked" : ""}> <b>Monitor</b> <span class="muted">capture all traffic on a channel (wmn${esc(r.id.slice(-6))})</span></label></legend>
      <div class="wf-fields">
        <label>Channel <select name="channel">${monChans.map((ch) => wfOpt(ch.channel, `${ch.band} GHz · ${wfChanLabel(ch)}`, m.channel ?? monChans[0]?.channel)).join("")}</select></label>
        <label>Width <select name="width">${Object.entries({ 20: "20 MHz", "40+": "40 MHz (above)", "40-": "40 MHz (below)", 80: "80 MHz (5 GHz)" }).map(([k, v]) => wfOpt(k, v, m.width || "20")).join("")}</select></label>
        <div class="muted wf-mon-shared" hidden>Next to other roles the monitor listens on their channel.</div>
      </div>
    </fieldset>
    <div class="wf-allowed muted"></div>
    <div class="wf-confirm wf-confirm-${esc(r.id)}"></div>
    <div class="editor-bar admin-only">
      <button type="button" class="btn primary wf-save">Save and apply</button>
      <button type="button" class="btn wf-reset">Reset form</button>
      <button type="button" class="btn wf-scan">Scan for networks</button>
      <button type="button" class="btn wf-survey" title="Scans every channel three times and picks channels for each role">Survey &amp; auto-pick</button>
    </div>
    <div class="wf-survey-out"></div>
  </form>`;
}

function updateWifiForm(sec) {
  const r = wf.status?.radios.find((x) => x.id === sec.dataset.radio);
  if (!r) return;
  const on = Object.fromEntries(WF_ROLES.map((x) => [x, sec.querySelector(`.wf-role[data-role=${x}] .wf-on`).checked]));
  const key = (set) => JSON.stringify(set);
  const allowed = new Set(r.allowed.map(key));
  for (const role of WF_ROLES) {
    const fs = sec.querySelector(`.wf-role[data-role=${role}]`);
    const box = fs.querySelector(".wf-on");
    const withIt = WF_ROLES.filter((x) => x === role || on[x]);
    const ok = allowed.has(key(withIt));
    box.disabled = !on[role] && !ok;
    fs.title = box.disabled ? `This radio cannot add ${WF_ROLE_NAME[role]} to what is selected` : "";
    fs.classList.toggle("off", !on[role]);
    fs.querySelector(".wf-fields").hidden = !on[role];
  }
  const cfs = sec.querySelector(".wf-role[data-role=client]");
  cfs.querySelector(".wf-static").hidden = cfs.querySelector("[name=ipmethod]").value !== "manual";
  cfs.querySelector(".wf-psk").hidden = cfs.querySelector("[name=security]").value === "open";
  const afs = sec.querySelector(".wf-role[data-role=ap]");
  afs.querySelector(".wf-psk").hidden = afs.querySelector("[name=security]").value === "open";
  const band = afs.querySelector("[name=band]").value;
  const chSel = afs.querySelector("[name=channel]");
  if (chSel.dataset.band !== band) {
    const want = chSel.value || chSel.dataset.sel;
    chSel.innerHTML = wfOpt(0, "Auto", want) + wfApChannels(r, band).map((ch) => wfOpt(ch.channel, wfChanLabel(ch), want)).join("");
    chSel.dataset.band = band;
  }
  afs.querySelector(".wf-follow").hidden = !(on.ap && on.client);
  sec.querySelector(".wf-mon-shared").hidden = !(on.monitor && (on.ap || on.client));
  const set = WF_ROLES.filter((x) => on[x]);
  sec.querySelector(".wf-allowed").textContent = set.length
    ? `Will run: ${wfSetName(set)}.${set.length > 1 && r.multi_channel <= 1 ? " All share one channel." : ""}`
    : "No roles: saving turns pimon's Wi-Fi settings for this radio off.";
  sec.querySelector(".wf-save").disabled = wf.busy;
}

function wifiPayload(sec) {
  const roles = {};
  const val = (fs, n) => fs.querySelector(`[name=${n}]`)?.value.trim() ?? "";
  for (const role of WF_ROLES) {
    const fs = sec.querySelector(`.wf-role[data-role=${role}]`);
    if (!fs.querySelector(".wf-on").checked) { roles[role] = null; continue; }
    if (role === "monitor") {
      roles.monitor = { channel: parseInt(val(fs, "channel"), 10), width: val(fs, "width") };
      continue;
    }
    const cfg = {
      ssid: fs.querySelector("[name=ssid]").value,
      security: val(fs, "security"),
      hidden: fs.querySelector("[name=hidden]").checked,
    };
    const psk = fs.querySelector("[name=psk]").value;
    if (psk && cfg.security !== "open") cfg.psk = psk;
    if (role === "client") {
      const method = val(fs, "ipmethod");
      cfg.ipv4 = method === "manual"
        ? { method, address: val(fs, "address"), gateway: val(fs, "gateway") || null, dns: val(fs, "dns").split(/[\s,]+/).filter(Boolean) }
        : { method };
      cfg.route = val(fs, "route");
    } else {
      cfg.band = val(fs, "band");
      cfg.channel = parseInt(val(fs, "channel"), 10) || 0;
      cfg.ipv4 = { method: val(fs, "ipmethod"), address: val(fs, "address") };
    }
    roles[role] = cfg;
  }
  return roles;
}

function onWifiClick(node, ev) {
  const sec = ev.target.closest(".wf-radio");
  if (!sec) return;
  const rid = sec.dataset.radio;
  const r = wf.status?.radios.find((x) => x.id === rid);
  if (ev.target.closest(".wf-reset")) {
    wf.built.delete(rid);
    renderWifiRadios();
    return;
  }
  if (ev.target.closest(".wf-scan")) { wifiScan(node, sec, rid); return; }
  if (ev.target.closest(".wf-survey")) { wifiSurvey(node, sec, rid); return; }
  if (ev.target.closest(".wf-use-picks")) { useSurveyPicks(sec, rid); return; }
  const pick = ev.target.closest("tr[data-ssid]");
  if (pick) {
    const fs = sec.querySelector(".wf-role[data-role=client]");
    const box = fs.querySelector(".wf-on");
    if (!box.disabled) box.checked = true;
    fs.querySelector("[name=ssid]").value = pick.dataset.ssid;
    const s = pick.dataset.sec;
    fs.querySelector("[name=security]").value = !s ? "open" : /SAE|WPA3/.test(s) && !/WPA2|WPA1/.test(s) ? "sae" : "wpa-psk";
    updateWifiForm(sec);
    fs.querySelector("[name=psk]").focus();
    return;
  }
  if (!ev.target.closest(".wf-save") || !r) return;
  const roles = wifiPayload(sec);
  const set = WF_ROLES.filter((x) => roles[x]);
  const lines = [];
  if (roles.client) lines.push(`join <b>${esc(roles.client.ssid)}</b>${roles.client.route === "preferred" ? " and route traffic over it" : ""}`);
  if (roles.ap) lines.push(`serve <b>${esc(roles.ap.ssid)}</b> on ${roles.ap.band} GHz${roles.ap.ipv4.method === "shared" ? `, sharing this Pi's connection from ${esc(roles.ap.ipv4.address)}` : ""}${roles.ap.security === "open" ? ' <span class="warn-text">with no password</span>' : ""}`);
  if (roles.monitor) lines.push(`monitor channel ${roles.monitor.channel}${set.length > 1 ? " (or the shared channel)" : ""}`);
  askConfirm(sec.querySelector(".wf-confirm"), {
    title: set.length ? `${node}: ${wfSetName(set)} on ${r.primary || r.phy}?` : `Turn off pimon's Wi-Fi roles on ${r.primary || r.phy}?`,
    body: set.length
      ? `${r.primary || r.phy} will ${lines.join("; ")}. If anything fails to come up, the previous settings are restored.`
      : "Its client and access point connections are removed and any monitor interface is deleted.",
    action: set.length ? "Apply" : "Turn off",
    danger: !set.length,
  }, async () => {
    const res = await wifiCall(node, "PUT", `wifi/radios/${rid}`, { roles }, set.length ? `${r.primary || r.phy} is now running ${wfSetName(set)}.` : "Wi-Fi roles turned off.");
    if (res) { wf.built.delete(rid); }
  });
}

async function wifiScan(node, sec, rid) {
  const out = sec.querySelector(".wf-scan-out");
  out.innerHTML = `<div class="info-box">Scanning… (a few seconds)</div>`;
  try {
    const res = await apiSend("POST", `/api/nodes/${enc(node)}/wifi/radios/${rid}/scan`);
    wf.scans.set(rid, res);
  } catch (err) {
    out.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
    return;
  }
  renderWifiScan(sec, rid);
}

function renderWifiScan(sec, rid) {
  const res = wf.scans.get(rid);
  const out = sec.querySelector(".wf-scan-out");
  if (!res || !out) return;
  const nets = res.networks || [];
  sec.querySelector("datalist").innerHTML = [...new Set(nets.map((n) => n.ssid).filter(Boolean))].map((s) => `<option value="${esc(s)}">`).join("");
  // Channel survey: how crowded each channel is, to pick one for an AP.
  const byChan = new Map();
  for (const n of nets) {
    if (!n.channel) continue;
    const e = byChan.get(n.channel) || { channel: n.channel, band: n.band, count: 0, strongest: 0 };
    e.count += 1;
    e.strongest = Math.max(e.strongest, n.signal || 0);
    byChan.set(n.channel, e);
  }
  const survey = [...byChan.values()].sort((x, y) => x.channel - y.channel)
    .map((e) => `<span class="wf-chan" title="${e.count} network(s), strongest ${e.strongest}%">${e.band} GHz ch ${e.channel}: <b>${e.count}</b></span>`).join("");
  const bars = (s) => (s >= 75 ? "▂▄▆█" : s >= 50 ? "▂▄▆_" : s >= 25 ? "▂▄__" : "▂___");
  const rows = nets.map((n) => `<tr data-ssid="${esc(n.ssid)}" data-sec="${esc(n.security)}" class="${n.ssid ? "wf-pick" : ""}" title="${n.ssid ? "Use this network for the client" : "hidden network"}">
      <td>${n.in_use ? "● " : ""}${esc(n.ssid || "(hidden)")}</td><td class="mono">${esc(n.bssid)}</td><td>${esc(n.band || "")} GHz</td><td class="num">${esc(n.channel ?? "")}</td>
      <td><span class="mono">${bars(n.signal || 0)}</span> ${esc(n.signal ?? "")}%</td><td>${n.rate_mbps ? `${esc(n.rate_mbps)} Mb/s` : n.signal_dbm != null ? `${esc(n.signal_dbm)} dBm` : ""}</td><td>${esc(n.security || "open")}</td></tr>`).join("");
  out.innerHTML = `<h3>Networks in range <span class="muted">· scanned ${fmtAgo(res.at)} on ${esc(res.interface)} · click one to join it</span></h3>
    ${survey ? `<div class="wf-survey">${survey}</div>` : ""}
    <div class="table-scroll"><table><thead><tr><th>Network</th><th>BSSID</th><th>Band</th><th class="num">Ch</th><th>Signal</th><th>Rate / level</th><th>Security</th></tr></thead><tbody>${rows || `<tr><td colspan="7" class="muted">Nothing found.</td></tr>`}</tbody></table></div>`;
}

async function wifiSurvey(node, sec, rid) {
  const out = sec.querySelector(".wf-survey-out");
  sec.querySelector(".wf-survey").disabled = true;
  out.innerHTML = `<div class="info-box">Surveying: scanning every channel three times and measuring how busy each one is (about 20–40 seconds)…</div>`;
  try {
    const res = await apiSend("POST", `/api/nodes/${enc(node)}/wifi/radios/${rid}/survey?passes=3`);
    wf.scans.set(rid, res);
    wf.scans.set(`${rid}:survey`, res);
  } catch (err) {
    out.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
    return;
  } finally {
    sec.querySelector(".wf-survey").disabled = false;
  }
  renderWifiScan(sec, rid);
  renderWifiSurvey(sec, rid);
}

function renderWifiSurvey(sec, rid) {
  const res = wf.scans.get(`${rid}:survey`);
  const out = sec.querySelector(".wf-survey-out");
  if (!res || !out) return;
  const rec = res.recommend || {};
  const picks = [];
  if (rec.ap) picks.push(`<li><b>Access point:</b> ${esc(rec.ap.band)} GHz, channel ${esc(rec.ap.channel)} <span class="muted">(${esc(rec.ap.why)}${rec.ap.alternatives?.length ? `; or ${rec.ap.alternatives.map((a) => `${a.band} GHz channel ${a.channel}`).join(", ")}` : ""})</span></li>`);
  if (rec.monitor) picks.push(`<li><b>Monitor:</b> channel ${esc(rec.monitor.channel)} at 20 MHz <span class="muted">(${esc(rec.monitor.why)})</span></li>`);
  const rows = (res.channels || []).filter((c) => c.networks || c.overlapping || c.busy_pct || c.ap_ok).map((c) => {
    const isAp = rec.ap && rec.ap.channel === c.channel && rec.ap.band === c.band;
    const isMon = rec.monitor && rec.monitor.channel === c.channel && rec.monitor.band === c.band;
    return `<tr class="${isAp || isMon ? "wf-picked" : ""}"><td>${esc(c.band)} GHz</td><td class="num">${esc(c.channel)}</td>
      <td class="num">${esc(c.networks)}</td><td class="num">${esc(c.overlapping)}</td><td class="num">${c.strongest_dbm != null ? `${esc(c.strongest_dbm)} dBm` : ""}</td>
      <td class="num">${c.busy_pct != null ? `${esc(c.busy_pct)}%` : ""}</td><td class="num">${c.noise_dbm != null ? `${esc(c.noise_dbm)} dBm` : ""}</td>
      <td>${c.ap_ok ? esc(c.ap_score) : `<span class="muted">${c.radar ? "radar (DFS)" : "listen only"}</span>`}</td>
      <td>${isAp ? badge("good", "AP pick") : ""}${isMon ? badge("good", "Monitor pick") : ""}</td></tr>`;
  }).join("");
  out.innerHTML = `<h3>Survey <span class="muted">· ${esc(res.networks.length)} networks over ${esc(res.passes)} full scans (${esc((res.found_per_pass || []).join(", "))} per scan) in ${esc(res.took_s)} s · ${fmtAgo(res.at)}</span></h3>
    ${picks.length ? `<div class="ok-box"><ul class="wf-picks">${picks.join("")}</ul>
      <button type="button" class="btn primary wf-use-picks">Use these</button> <span class="muted">Fills the form; nothing changes until you save.</span></div>`
      : `<div class="warn-box">No networks heard, so there is nothing to pick from.</div>`}
    <details class="wf-chan-table"><summary>Every channel</summary><div class="table-scroll"><table>
      <thead><tr><th>Band</th><th class="num">Ch</th><th class="num">Networks</th><th class="num">Overlapping</th><th class="num">Strongest</th><th class="num">Busy</th><th class="num">Noise</th><th>AP score <span class="muted">(lower is quieter)</span></th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div></details>`;
}

function useSurveyPicks(sec, rid) {
  const rec = wf.scans.get(`${rid}:survey`)?.recommend || {};
  const done = [];
  if (rec.ap) {
    const fs = sec.querySelector(".wf-role[data-role=ap]");
    fs.querySelector("[name=band]").value = rec.ap.band;
    updateWifiForm(sec); // rebuilds the channel list for the band
    fs.querySelector("[name=channel]").value = String(rec.ap.channel);
    done.push(`access point ${rec.ap.band} GHz channel ${rec.ap.channel}`);
  }
  if (rec.monitor) {
    const fs = sec.querySelector(".wf-role[data-role=monitor]");
    fs.querySelector("[name=channel]").value = String(rec.monitor.channel);
    fs.querySelector("[name=width]").value = rec.monitor.width;
    done.push(`monitor channel ${rec.monitor.channel}`);
  }
  updateWifiForm(sec);
  const both = sec.querySelector(".wf-role[data-role=client] .wf-on").checked && sec.querySelector(".wf-role[data-role=ap] .wf-on").checked;
  setWfResult("pending", `Filled in ${done.join(" and ")}. Tick the roles you want and save.${both ? " With the client on, the AP still follows the client's channel; the pick applies while the client is disconnected." : ""}`);
}

function renderWifiRadios() {
  const st = wf.status;
  const host = $("#wf-root .wf-radios");
  if (!st || !host) return;
  const ids = st.radios.map((r) => r.id);
  // Drop sections for radios that went away (unplugged).
  host.querySelectorAll(".wf-radio").forEach((el) => { if (!ids.includes(el.dataset.radio)) { el.remove(); wf.built.delete(el.dataset.radio); } });
  if (!st.radios.length) {
    host.innerHTML = `<section class="panel wide"><div class="empty">No Wi-Fi radios found on this node.</div></section>`;
    return;
  }
  host.querySelector(".empty")?.closest("section")?.remove();
  for (const r of st.radios) {
    let sec = host.querySelector(`.wf-radio[data-radio="${r.id}"]`);
    if (!sec) {
      sec = document.createElement("section");
      sec.className = "panel wide wf-radio";
      sec.dataset.radio = r.id;
      host.appendChild(sec);
    }
    // Link state (active) changes on its own; only saved settings rebuild the form.
    const cfgKey = JSON.stringify(r.config, (k, v) => (k === "active" ? undefined : v));
    if (wf.built.get(r.id) !== cfgKey) {
      // (Re)build the form only when its saved settings change, so a refresh
      // never wipes what someone is typing.
      sec.innerHTML = `<div class="svc-head"><h2>${esc(wfRadioName(r))}</h2><span class="muted mono">${esc(r.primary || r.phy)}</span><span class="wf-radio-status"></span></div>
        <div class="wf-grid"><div><h3>Radio</h3><div class="wf-caps"></div></div><div><h3>Interfaces</h3><div class="wf-ifaces table-scroll"></div></div></div>
        <h3>Roles</h3>${wifiFormHtml(r)}<div class="wf-scan-out"></div>`;
      wf.built.set(r.id, cfgKey);
      updateWifiForm(sec);
      renderWifiScan(sec, r.id);
      renderWifiSurvey(sec, r.id);
    }
    sec.querySelector(".wf-caps").innerHTML = wifiCapsHtml(r);
    sec.querySelector(".wf-ifaces").innerHTML = wifiIfacesHtml(r);
    const roles = Object.entries(r.config || {});
    sec.querySelector(".wf-radio-status").innerHTML = roles.map(([role, c]) =>
      badge(role === "monitor" || c.active ? "good" : "warning", `${WF_ROLE_NAME[role]}${role === "monitor" ? "" : c.active ? " up" : " down"}`)).join(" ");
    sec.querySelector(".wf-save").disabled = wf.busy;
  }
}

async function renderWifiPage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / Wi-Fi`);
  ensureWifiLayout(node);
  // Status runs iw and nmcli on the node: refresh every 10 s, not every tick.
  if (wf.status && Date.now() - wf.fetched < 10000) return;
  const st = await apiSend("GET", `/api/nodes/${enc(node)}/wifi`);
  if (wf.node !== node) return;
  wf.status = st;
  wf.fetched = Date.now();
  const root = $("#wf-root");
  if (!st.configured) {
    root.querySelector(".wf-notes").innerHTML = `<div class="warn-box">Wi-Fi management is turned off in <span class="mono">/etc/pimon/helper.yaml</span> on ${esc(node)}.</div>`;
    return;
  }
  const [kind, label] = wifiState(st);
  root.querySelector(".wf-status").innerHTML = badge(kind, label);
  const notes = [];
  if (!st.tools.iw) notes.push(`<span class="mono">iw</span> is not installed on ${esc(node)}: <span class="mono">sudo apt-get install -y --no-install-recommends iw</span>`);
  if (!st.networkmanager) notes.push("NetworkManager is not running, so only monitor mode is available.");
  else if (!st.tools.dnsmasq) notes.push(`An access point that shares this Pi's connection needs dnsmasq: <span class="mono">sudo apt-get install -y --no-install-recommends dnsmasq-base</span>`);
  root.querySelector(".wf-notes").innerHTML = notes.map((n) => `<div class="warn-box">${n}</div>`).join("");
  const cbox = root.querySelector(".wf-country");
  const typing = document.activeElement?.classList.contains("wf-country-input");
  if (!typing) cbox.innerHTML = wifiCountryHtml(st);
  renderWifiRadios();
}

// ---------------------------------------------------------------- Kismet

const km = { node: null, status: null, fetched: 0, busy: false, radios: null };
const KM_MODE = { hop: "Hop every channel", band: "Hop one band", lock: "Lock to one channel" };

function kismetState(st) {
  if (!st.configured) return ["offline", "Off"];
  if (!st.installed) return ["warning", "Not installed"];
  if (st.running) return ["good", "Capturing"];
  if (st.error) return ["critical", "Stopped (failed)"];
  return ["offline", "Idle"];
}

function kismetCard(node, st) {
  const [kind, label] = kismetState(st);
  const cap = st.capture;
  return `<a class="card svc-card" href="#/node/${enc(node)}/kismet">
    <div class="card-head"><span class="name">Kismet</span><span class="muted">${esc(st.version || "wireless capture")}</span></div>
    <div class="svc-card-row">${badge(kind, label)}${cap ? `<span class="muted">${esc(cap.interface)} · ${esc(KM_MODE[cap.mode] || cap.mode)}</span>` : ""}</div>
    <div class="svc-card-foot muted"><span>${esc(st.running ? "live Wi-Fi / Bluetooth survey" : "monitor-mode capture dashboard")}</span><span class="go">Manage →</span></div>
  </a>`;
}

function ensureKismetLayout(node) {
  if ($("#km-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="km-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head">
        <h2>Kismet</h2><span class="km-status"></span><span class="spacer"></span>
        <div class="svc-actions admin-only">
          <button type="button" class="btn primary km-start">Start capture…</button>
          <button type="button" class="btn danger km-stop" hidden>Stop capture</button>
        </div>
      </div>
      <div class="km-confirm"></div>
      <div class="svc-result km-result" role="status" aria-live="polite"></div>
      <div class="km-notes"></div>
      <div class="km-install"></div>
      <form class="km-form admin-only" onsubmit="return false" hidden>
        <h3>Capture</h3>
        <label>Radio <select name="radio"></select></label>
        <label>Channels <select name="mode">${Object.entries(KM_MODE).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("")}</select></label>
        <label class="km-band" hidden>Band <select name="band"><option value="2.4">2.4 GHz</option><option value="5">5 GHz</option></select></label>
        <label class="km-channel" hidden>Channel <select name="channel"></select></label>
        <div class="muted km-adapter-note"></div>
      </form>
      <div class="km-frame-wrap"></div>
    </section>
  </div>`;
  Object.assign(km, { node, status: null, fetched: 0, busy: false, radios: null });
  const root = $("#km-root");
  root.querySelector(".km-start").addEventListener("click", () => confirmKismet(root, node));
  root.querySelector(".km-stop").addEventListener("click", () => {
    askConfirm(root.querySelector(".km-confirm"), {
      title: "Stop the Kismet capture?",
      body: "Kismet stops and the adapter is handed back to its Wi-Fi roles. The capture log is kept.",
      action: "Stop capture",
      danger: true,
    }, () => kismetCall(node, "stop"));
  });
  root.querySelector(".km-form").addEventListener("input", (ev) => { if (ev.target.name === "mode" || ev.target.name === "radio" || ev.target.name === "band") updateKismetForm(root); });
  root.querySelector(".km-install").addEventListener("click", (ev) => {
    if (!ev.target.closest(".km-do-install")) return;
    askConfirm(root.querySelector(".km-confirm"), {
      title: `Install Kismet on ${node}?`,
      body: "Adds the kismetwireless.net apt repository and installs Kismet (a few minutes). It downloads packages over the internet.",
      action: "Install Kismet",
    }, () => kismetCall(node, "install"));
  });
}

function setKmResult(kind, msg, extra) {
  const el = $("#km-root .km-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box", warning: "warn-box" }[kind];
  const label = { good: "Done", critical: "Failed", warning: "Note" }[kind];
  const out = typeof extra === "string" ? extra : extra?.output;
  el.innerHTML = `<div class="${cls}">${label ? badge(kind, label) + " " : ""}<span class="msg">${esc(msg)}</span>${out ? `<details open><summary>Output</summary><pre class="mono out">${esc(out)}</pre></details>` : ""}</div>`;
}

function kmMonitorRadios() {
  // Radios whose driver can do monitor mode (Kismet needs it).
  return (km.radios || []).filter((r) => (r.allowed || []).some((set) => set.includes("monitor")));
}

function updateKismetForm(root) {
  const radios = kmMonitorRadios();
  const rsel = root.querySelector("[name=radio]");
  if (rsel.dataset.n !== String(radios.length)) {
    rsel.innerHTML = radios.map((r) => `<option value="${esc(r.id)}">${esc(r.usb?.product || r.driver || r.phy)} (${esc(r.primary || r.phy)})</option>`).join("");
    rsel.dataset.n = String(radios.length);
  }
  const mode = root.querySelector("[name=mode]").value;
  root.querySelector(".km-band").hidden = mode !== "band";
  root.querySelector(".km-channel").hidden = mode !== "lock";
  const r = radios.find((x) => x.id === rsel.value) || radios[0];
  if (mode === "lock" && r) {
    const csel = root.querySelector("[name=channel]");
    const want = csel.value;
    csel.innerHTML = (r.channels || []).filter((c) => !c.disabled).map((c) => `<option value="${c.channel}"${String(c.channel) === want ? " selected" : ""}>${c.band} GHz · ch ${c.channel}</option>`).join("");
  }
  const defRoute = r && (r.interfaces || []).some((i) => i.default_route);
  root.querySelector(".km-adapter-note").innerHTML = r
    ? `Kismet takes over <b>${esc(r.primary || r.phy)}</b> for the capture and hands it back when you stop.${defRoute ? ' <span class="warn-text">This radio carries the node\'s default route: capturing will cut its network connection until you stop.</span>' : ""}`
    : "No radio on this node can do monitor mode.";
  root.querySelector(".km-start").disabled = km.busy || !r;
}

function confirmKismet(root, node) {
  const r = kmMonitorRadios().find((x) => x.id === root.querySelector("[name=radio]").value);
  if (!r) { setKmResult("warning", "No radio here can do monitor mode."); return; }
  const mode = root.querySelector("[name=mode]").value;
  const body = { radio: r.id, mode };
  if (mode === "band") body.band = root.querySelector("[name=band]").value;
  if (mode === "lock") body.channel = parseInt(root.querySelector("[name=channel]").value, 10);
  const where = mode === "band" ? `across the ${body.band} GHz band` : mode === "lock" ? `on channel ${body.channel}` : "across every channel";
  askConfirm(root.querySelector(".km-confirm"), {
    title: `Start Kismet on ${r.primary || r.phy}?`,
    body: `Kismet takes over the adapter and captures ${where}. Its Wi-Fi roles are paused until you stop, and the capture UI opens below (admins only, through the front door).`,
    action: "Start capture",
  }, () => kismetCall(node, "start", body));
}

const KM_PENDING = {
  start: "Starting Kismet and taking over the adapter…",
  stop: "Stopping Kismet and releasing the adapter…",
  install: "Starting the install: adding the apt repo and fetching Kismet…",
};

async function kismetCall(node, what, body) {
  km.busy = true;
  setKmResult("pending", KM_PENDING[what]);
  try {
    const r = await apiSend("POST", `/api/nodes/${enc(node)}/kismet/${what}`, body);
    const notes = r?.notes?.length ? ` ${r.notes.join(". ")}.` : "";
    const msg = {
      start: "Kismet is up. The dashboard appears below; set its login on first use.",
      stop: `Kismet stopped; the adapter is back on its Wi-Fi roles.${notes}`,
      install: "Installing Kismet. This takes a few minutes; the log below updates as it runs.",
    }[what];
    setKmResult(what === "install" ? "pending" : "good", msg);
  } catch (err) {
    setKmResult("critical", err.message, err.detail);
  } finally {
    km.busy = false;
    km.fetched = 0;
    clearTimeout(pollTimer);
    tick();
  }
}

function renderKismetInstall(root, node, st) {
  const el = root.querySelector(".km-install");
  const job = st.install;
  if (st.installed) { el.innerHTML = ""; return; }
  const running = job?.running;
  const failed = job && !running && job.status === "failed";
  const bits = [];
  if (!st.can_install) {
    bits.push(`<div class="warn-box">Kismet's apt repo has no build for this node's architecture (it ships amd64 and arm64 only). A 64-bit OS on the Pi, or a source build, is needed.</div>`);
  } else {
    bits.push(`<div class="info-box">Kismet isn't installed on ${esc(node)} yet.
      <button type="button" class="btn primary km-do-install admin-only" ${running || km.busy ? "disabled" : ""}>${running ? "Installing…" : failed ? "Retry install" : "Install Kismet"}</button>
      <span class="muted">Adds the kismetwireless.net apt repo and installs it. Captures run through pimon afterwards.</span></div>`);
  }
  if (job && (running || job.log)) {
    bits.push(`<div class="${failed ? "error-box" : running ? "info-box" : "ok-box"}">
      ${running ? badge("warning", "Installing") + ` ${esc(job.step || "")}` : failed ? badge("critical", "Failed") + ` ${esc(job.error || "")}` : badge("good", "Installed")}
      ${job.log ? `<details ${running || failed ? "open" : ""}><summary>Log</summary><pre class="mono out">${esc(job.log)}</pre></details>` : ""}</div>`);
  }
  el.innerHTML = bits.join("");
  if (running) pollInterval = 3000;
}

async function renderKismetPage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / Kismet`);
  ensureKismetLayout(node);
  // While an install runs, poll faster; otherwise the usual 8 s cache.
  const installing = km.status?.install?.running;
  if (km.status && !installing && Date.now() - km.fetched < 8000) return;
  const [st, wifi] = await Promise.all([
    apiSend("GET", `/api/nodes/${enc(node)}/kismet`),
    apiSend("GET", `/api/nodes/${enc(node)}/wifi`).catch(() => null),
  ]);
  if (km.node !== node) return;
  km.status = st;
  km.radios = wifi?.radios || [];
  km.fetched = Date.now();
  const root = $("#km-root");
  const [kind, label] = kismetState(st);
  root.querySelector(".km-status").innerHTML = badge(kind, label);
  const notes = [];
  if (!st.configured) notes.push(`Kismet is turned off in <span class="mono">/etc/pimon/helper.yaml</span> on ${esc(node)}.`);
  root.querySelector(".km-notes").innerHTML = notes.map((n) => `<div class="warn-box">${n}</div>`).join("");
  if (st.configured) renderKismetInstall(root, node, st);
  else root.querySelector(".km-install").innerHTML = "";
  if (st.error && !st.running) setKmResult("critical", "Kismet stopped unexpectedly. Its last log:", st.error);

  root.querySelector(".km-stop").hidden = !st.running;
  const form = root.querySelector(".km-form");
  form.hidden = !st.configured || !st.installed || st.running;
  root.querySelector(".km-start").hidden = st.running || !st.installed;
  if (!form.hidden) updateKismetForm(root);

  // The capture UI, embedded through the front door (same origin).
  const wrap = root.querySelector(".km-frame-wrap");
  if (st.running) {
    if (!wrap.querySelector("iframe")) {
      wrap.innerHTML = `<h3>Capture dashboard <span class="muted">· served at <a href="${esc(st.url)}" target="_blank" rel="noopener">${esc(st.url)}</a> · set the Kismet login on first use</span></h3>
        <div class="muted km-frame-hint">If the panel below stays blank, the front door isn't proxying <span class="mono">${esc(st.url)}</span> yet — run <span class="mono">deploy/frontdoor.sh … --kismet</span> on the host, then reload. Opening the link above in a new tab confirms Kismet itself is up.</div>
        <iframe class="km-frame" src="${esc(st.url)}" title="Kismet"></iframe>`;
    }
  } else {
    wrap.innerHTML = "";
  }
}

// ---------------------------------------------------------------- Wireless tools

const wt = { node: null, status: null, fetched: 0, busy: false };

function wtoolsState(st) {
  if (!st.configured) return ["offline", "Off"];
  const n = (st.tools || []).filter((t) => t.installed).length;
  const total = (st.tools || []).length;
  if (st.job?.running) return ["warning", "Working…"];
  if (n === 0) return ["offline", "None installed"];
  if (n === total) return ["good", "All installed"];
  return ["good", `${n}/${total} installed`];
}

function wtoolsCard(node, st) {
  const [kind, label] = wtoolsState(st);
  const n = (st.tools || []).filter((t) => t.installed).length;
  return `<a class="card svc-card" href="#/node/${enc(node)}/wtools">
    <div class="card-head"><span class="name">Wireless tools</span><span class="muted">capture &amp; analysis</span></div>
    <div class="svc-card-row">${badge(kind, label)}<span class="muted">${n} present</span></div>
    <div class="svc-card-foot muted"><span>tcpdump · tshark · aircrack-ng · hcx*</span><span class="go">Manage →</span></div>
  </a>`;
}

async function wtoolsCall(node, action, tools) {
  wt.busy = true;
  setWtResult("pending", `Starting ${action} of ${tools.join(", ")}…`);
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/wtools/${action}`, { tools });
    setWtResult("pending", `Running ${action} of ${tools.join(", ")}. The log below updates as it runs.`);
  } catch (err) {
    setWtResult("critical", err.message, err.detail);
  } finally {
    wt.busy = false;
    wt.fetched = 0;
    clearTimeout(pollTimer);
    tick();
  }
}

function setWtResult(kind, msg, extra) {
  const el = $("#wt-root .wt-result");
  if (!el) return;
  el.className = `svc-result wt-result ${kind}`;
  el.innerHTML = esc(msg) + (extra ? `<pre class="mono out">${esc(typeof extra === "string" ? extra : JSON.stringify(extra, null, 1))}</pre>` : "");
}

function ensureWToolsLayout(node) {
  if ($("#wt-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="wt-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head"><h2>Wireless tools</h2><span class="wt-status"></span></div>
      <p class="muted">Capture and analysis packages for the AWUS adapter on ${esc(node)}. They share the radio with Kismet — only one can own monitor mode at a time. The dual-use tools (aircrack-ng, hcx*) are for assessing networks you operate.</p>
      <div class="wt-confirm"></div>
      <div class="svc-result wt-result" role="status" aria-live="polite"></div>
      <div class="wt-notes"></div>
      <div class="wt-list"></div>
      <div class="wt-job"></div>
    </section>
  </div>`;
  Object.assign(wt, { node, status: null, fetched: 0, busy: false });
  const root = $("#wt-root");
  root.querySelector(".wt-list").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-act]");
    if (!btn || wt.busy) return;
    const key = btn.dataset.tool;
    const action = btn.dataset.act;
    const tool = (wt.status?.tools || []).find((t) => t.key === key);
    if (!tool) return;
    if (action === "remove") {
      askConfirm(root.querySelector(".wt-confirm"), {
        title: `Remove ${tool.label} from ${node}?`,
        body: `Runs <span class="mono">apt-get remove ${esc(tool.package)}</span>.`,
        action: "Remove", danger: true,
      }, () => wtoolsCall(node, "remove", [key]));
    } else {
      askConfirm(root.querySelector(".wt-confirm"), {
        title: `Install ${tool.label} on ${node}?`,
        body: `Runs <span class="mono">apt-get install ${esc(tool.package)}</span> over the internet.${tool.dual_use ? " This is a dual-use tool, for networks you operate." : ""}`,
        action: "Install",
      }, () => wtoolsCall(node, "install", [key]));
    }
  });
}

async function renderWToolsPage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / Wireless tools`);
  ensureWToolsLayout(node);
  const working = wt.status?.job?.running;
  if (wt.status && !working && Date.now() - wt.fetched < 8000) return;
  const st = await apiSend("GET", `/api/nodes/${enc(node)}/wtools`);
  if (wt.node !== node) return;
  wt.status = st;
  wt.fetched = Date.now();
  const root = $("#wt-root");
  const [kind, label] = wtoolsState(st);
  root.querySelector(".wt-status").innerHTML = badge(kind, label);
  root.querySelector(".wt-notes").innerHTML = st.can_manage
    ? ""
    : `<div class="warn-box"><span class="mono">apt-get</span> isn't available on ${esc(node)}, so these can't be managed from here.</div>`;

  const busy = st.job?.running || wt.busy;
  root.querySelector(".wt-list").innerHTML = `<table class="wt-table"><tbody>${(st.tools || []).map((t) => `
    <tr>
      <td>${badge(t.installed ? "good" : "offline", t.installed ? "Installed" : "Absent")}</td>
      <td><b>${esc(t.label)}</b>${t.dual_use ? ' <span class="chip">dual-use</span>' : ""}<div class="muted">${esc(t.description)}</div>${t.installed && t.version ? `<div class="muted mono">${esc(t.version)}</div>` : ""}</td>
      <td class="wt-act">${st.can_manage ? (t.installed
        ? `<button type="button" class="btn danger" data-act="remove" data-tool="${esc(t.key)}" ${busy ? "disabled" : ""}>Remove</button>`
        : `<button type="button" class="btn primary" data-act="install" data-tool="${esc(t.key)}" ${busy ? "disabled" : ""}>Install</button>`) : ""}</td>
    </tr>`).join("")}</tbody></table>`;

  const job = st.job;
  root.querySelector(".wt-job").innerHTML = job && (job.running || job.log)
    ? `<div class="${job.status === "failed" && !job.running ? "error-box" : job.running ? "info-box" : "ok-box"}">
        ${job.running ? badge("warning", "Working") + ` ${esc(job.action)} ${esc((job.tools || []).join(", "))} · ${esc(job.step || "")}`
          : job.status === "failed" ? badge("critical", "Failed") + ` ${esc(job.error || "")}` : badge("good", "Done")}
        ${job.log ? `<details ${job.running || job.status === "failed" ? "open" : ""}><summary>Log</summary><pre class="mono out">${esc(job.log)}</pre></details>` : ""}
      </div>`
    : "";
  if (job?.running) pollInterval = 3000;
}

// ---------------------------------------------------------------- Packet capture

const cap = { node: null, status: null, radios: null, fetched: 0, busy: false };

function captureState(st) {
  if (!st.configured) return ["offline", "Off"];
  if (st.running) return ["good", "Capturing"];
  if (st.process_ended) return ["warning", "Finished (stop to release)"];
  if (!st.can_capture) return ["warning", "No tools"];
  return ["offline", "Idle"];
}

function captureCard(node, st) {
  const [kind, label] = captureState(st);
  const n = (st.files || []).length;
  return `<a class="card svc-card" href="#/node/${enc(node)}/capture">
    <div class="card-head"><span class="name">Packet capture</span><span class="muted">tcpdump / tshark</span></div>
    <div class="svc-card-row">${badge(kind, label)}<span class="muted">${n} file${n === 1 ? "" : "s"}</span></div>
    <div class="svc-card-foot muted"><span>monitor-mode pcap to download</span><span class="go">Manage →</span></div>
  </a>`;
}

function capMonitorRadios() {
  return (cap.radios || []).filter((r) => (r.allowed || []).some((s) => s.includes("monitor")));
}

async function captureCall(node, what, body) {
  cap.busy = true;
  const pending = { start: "Taking over the adapter and starting the capture…", stop: "Stopping the capture and releasing the adapter…", analyze: `Analysing ${body?.name} for handshakes…`, delete: "Deleting…" };
  setCapResult("pending", pending[what] || "Working…");
  try {
    const r = await apiSend("POST", `/api/nodes/${enc(node)}/capture/${what}`, body);
    const notes = r?.notes?.length ? ` ${r.notes.join(". ")}.` : "";
    if (what === "analyze") {
      const msg = r.found ? `Found handshake material in ${r.analyzed} → ${r.produced} (download it for hashcat).` : `No WPA handshake or PMKID found in ${r.analyzed}.`;
      setCapResult(r.found ? "good" : "warning", msg, r.summary || undefined);
    } else {
      setCapResult("good", what === "start" ? "Capturing. Stop it to finish the file and hand the adapter back." : what === "stop" ? `Capture stopped; the adapter is back on its Wi-Fi roles.${notes}` : "Done.");
    }
  } catch (err) {
    setCapResult("critical", err.message, err.detail);
  } finally {
    cap.busy = false;
    cap.fetched = 0;
    clearTimeout(pollTimer);
    tick();
  }
}

async function downloadCapture(node, name, btn) {
  // Fetch the pcap as a blob over the app's authenticated path and save it,
  // rather than navigating a plain link: behind Authelia a link can bounce to
  // the login portal and "download" that instead, and this surfaces real
  // HTTP errors (403 for non-admins, 404) in the result line.
  if (btn) { btn.disabled = true; btn.textContent = "Downloading…"; }
  setCapResult("pending", `Downloading ${name}…`);
  try {
    const resp = await fetch(`/api/nodes/${enc(node)}/capture/files/${enc(name)}`, { headers: { Accept: "application/vnd.tcpdump.pcap" } });
    checkUiBuild(resp);
    if (!resp.ok) {
      reauthIfLapsed(resp);
      let detail = null;
      try { detail = (await resp.json())?.detail; } catch { /* binary/empty */ }
      throw new Error(detail || `download failed (HTTP ${resp.status})`);
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    setCapResult("good", `Downloaded ${name} (${fmtBytes(blob.size)}).`);
  } catch (err) {
    setCapResult("critical", err.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Download"; }
  }
}

function setCapResult(kind, msg, extra) {
  const el = $("#cap-root .cap-result");
  if (!el) return;
  el.className = `svc-result cap-result ${kind}`;
  el.innerHTML = esc(msg) + (extra ? `<pre class="mono out">${esc(typeof extra === "string" ? extra : JSON.stringify(extra, null, 1))}</pre>` : "");
}

// ---- Packet inspector: tshark-dissected view of a saved capture ----------

const INSPECT_QUICK = [
  { label: "All", filter: "" },
  { label: "Beacons", filter: "wlan.fc.type_subtype==0x08" },
  { label: "Probes", filter: "wlan.fc.type_subtype==0x04 || wlan.fc.type_subtype==0x05" },
  { label: "Data", filter: "wlan.fc.type==2" },
  { label: "EAPOL", filter: "eapol" },
  { label: "ARP", filter: "arp" },
];

function openInspector(node, name, filter) {
  // With an explicit filter (opened from the map), (re)apply it; otherwise a
  // click on an already-open inspector toggles it shut.
  if (cap.insp && cap.insp.name === name) {
    if (filter === undefined) { cap.insp = null; renderInspect(node); return; }
    cap.insp.filter = filter; cap.insp.offset = 1; cap.insp.detail = null;
    renderInspect(node); inspectList(node);
    $("#cap-root .cap-inspect")?.scrollIntoView({ behavior: "smooth", block: "start" });
    return;
  }
  cap.insp = { name, offset: 1, limit: 200, filter: filter || "", list: null, detail: null, busy: false, err: null };
  renderInspect(node);
  inspectList(node);
  if (filter) $("#cap-root .cap-inspect")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

async function inspectCall(node, body) {
  return apiSend("POST", `/api/nodes/${enc(node)}/capture/inspect`, { name: cap.insp.name, ...body });
}

async function inspectList(node) {
  const i = cap.insp; if (!i) return;
  i.busy = true; i.detail = null; i.err = null; renderInspect(node);
  try {
    i.list = await inspectCall(node, { offset: i.offset, limit: i.limit, filter: i.filter || null });
  } catch (err) {
    i.err = err.message; i.list = null;
  } finally {
    i.busy = false; renderInspect(node);
  }
}

async function inspectPacket(node, no) {
  const i = cap.insp; if (!i) return;
  i.busy = true; i.err = null; renderInspect(node);
  try {
    i.detail = await inspectCall(node, { packet: no });
  } catch (err) {
    i.err = err.message; i.detail = null;
  } finally {
    i.busy = false; renderInspect(node);
  }
}

function renderInspect(node) {
  const el = $("#cap-root .cap-inspect");
  if (!el) return;
  const i = cap.insp;
  if (!i) { el.innerHTML = ""; return; }
  const l = i.list;
  const pageInfo = l ? `${l.offset}–${Math.min(l.offset + l.limit - 1, l.total)} of ${l.total}${l.truncated ? "+" : ""}` : "";
  el.innerHTML = `<div class="insp">
    <div class="insp-head">
      <h3>Inspect · <span class="mono">${esc(i.name)}</span></h3>
      <span class="spacer"></span>
      <button type="button" class="btn insp-close">Close</button>
    </div>
    <div class="insp-quick">${INSPECT_QUICK.map((q) => `<button type="button" class="btn${i.filter === q.filter ? " on" : ""}" data-qf="${esc(q.filter)}" ${i.busy ? "disabled" : ""}>${esc(q.label)}</button>`).join("")}</div>
    <form class="insp-filter" onsubmit="return false">
      <label>Display filter <input name="filter" placeholder="e.g. wlan.fc.type_subtype==0x08 or eapol or arp" value="${esc(i.filter)}" ${i.busy ? "disabled" : ""}></label>
      <button type="button" class="btn insp-apply" ${i.busy ? "disabled" : ""}>Apply</button>
      ${i.filter ? `<button type="button" class="btn insp-clear" ${i.busy ? "disabled" : ""}>Clear</button>` : ""}
    </form>
    ${i.err ? `<div class="svc-result critical">${esc(i.err)}</div>` : ""}
    ${l ? `<div class="insp-pager">
      <button type="button" class="btn insp-prev" ${l.offset <= 1 || i.busy ? "disabled" : ""}>← Prev</button>
      <span class="muted">${pageInfo}</span>
      <button type="button" class="btn insp-next" ${l.offset + l.limit > l.total || i.busy ? "disabled" : ""}>Next →</button>
      ${l.truncated ? `<span class="muted">· first ${l.total} frames only</span>` : ""}
    </div>
    ${l.packets.length ? `<table class="insp-table"><thead><tr><th>#</th><th>Time</th><th>Source</th><th>Destination</th><th>Proto</th><th>Len</th><th>Info</th></tr></thead><tbody>${l.packets.map((p) => `
      <tr class="insp-row${i.detail && i.detail.packet === p.no ? " sel" : ""}" data-no="${p.no}">
        <td class="mono">${p.no}</td><td class="mono">${esc(p.time)}</td>
        <td class="mono">${esc(p.src)}</td><td class="mono">${esc(p.dst)}</td>
        <td>${esc(p.proto)}</td><td class="mono">${p.len}</td><td class="insp-info">${esc(p.info)}</td>
      </tr>`).join("")}</tbody></table>` : `<p class="muted">No packets match.</p>`}` : (i.busy ? `<p class="muted">Reading…</p>` : "")}
    ${i.detail ? `<div class="insp-detail"><h4>Packet ${i.detail.packet}</h4><pre class="mono out">${esc(i.detail.text)}</pre></div>` : ""}
  </div>`;
  el.querySelector(".insp-close").onclick = () => { cap.insp = null; renderInspect(node); };
  const apply = () => { i.filter = el.querySelector("[name=filter]").value.trim(); i.offset = 1; inspectList(node); };
  el.querySelector(".insp-apply").onclick = apply;
  el.querySelector("[name=filter]").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); apply(); } });
  el.querySelector(".insp-clear")?.addEventListener("click", () => { i.filter = ""; i.offset = 1; inspectList(node); });
  el.querySelector(".insp-quick").addEventListener("click", (ev) => {
    const q = ev.target.closest("button[data-qf]"); if (!q || i.busy) return;
    i.filter = q.dataset.qf; i.offset = 1; inspectList(node);
  });
  el.querySelector(".insp-prev")?.addEventListener("click", () => { i.offset = Math.max(1, i.offset - i.limit); inspectList(node); });
  el.querySelector(".insp-next")?.addEventListener("click", () => { i.offset = i.offset + i.limit; inspectList(node); });
  el.querySelector(".insp-table")?.addEventListener("click", (ev) => {
    const row = ev.target.closest(".insp-row"); if (row && !i.busy) inspectPacket(node, Number(row.dataset.no));
  });
}

// ---- Relationship map: force-directed graph of a capture -----------------

const GMAP_W = 1000, GMAP_H = 620;
const GMAP_KINDS = [
  { kind: "connected", label: "Connected (data)" },
  { kind: "attempt", label: "Connect attempt" },
  { kind: "probe", label: "Probing for SSID" },
  { kind: "deauth", label: "Deauth / disassoc" },
];

async function openMap(node, name) {
  if (cap.map && cap.map.source === "capture" && cap.map.name === name) { closeMap(node); return; }
  stopLiveMap();
  cap.map = { source: "capture", name, data: null, pos: null, sel: null, salt: 0, view: "graph", zoom: { s: 1, tx: 0, ty: 0 }, busy: true, err: null };
  renderMap(node);
  try {
    cap.map.data = await apiSend("POST", `/api/nodes/${enc(node)}/capture/graph`, { name });
    cap.map.view = cap.map.data.gps?.available ? "geo" : "graph";
  } catch (err) {
    cap.map.err = err.message;
  } finally {
    cap.map.busy = false; renderMap(node);
  }
}

let liveTimer = null;
function stopLiveMap() { if (liveTimer) { clearTimeout(liveTimer); liveTimer = null; } }
let authTimer = null;
function stopAuthMonitor() { if (authTimer) { clearTimeout(authTimer); authTimer = null; } }
function closeMap(node) { stopLiveMap(); cap.map = null; renderMap(node); }

async function openLiveMap(node) {
  if (cap.map && cap.map.source === "live") { closeMap(node); return; }
  stopLiveMap();
  cap.map = { source: "live", name: "Kismet (live)", data: null, pos: null, sel: null, salt: 0, view: "graph", zoom: { s: 1, tx: 0, ty: 0 }, busy: true, err: null };
  renderMap(node);
  liveTick(node, true);
}

async function liveTick(node, first) {
  if (!cap.map || cap.map.source !== "live" || !$("#cap-root")) { stopLiveMap(); return; }
  try {
    const data = await apiGet(`/api/nodes/${enc(node)}/kismet/graph`);
    // Keep existing node positions so the graph doesn't jump each refresh.
    cap.map.warm = cap.map.pos;
    cap.map.pos = null;
    cap.map.data = data;
    cap.map.err = null;
    if (first) cap.map.view = data.gps?.available ? "geo" : "graph";
  } catch (err) {
    cap.map.err = err.message;
    if (first) cap.map.data = null;
  } finally {
    cap.map.busy = false;
    renderMap(node);
    if (cap.map && cap.map.source === "live") liveTimer = setTimeout(() => liveTick(node, false), 5000);
  }
}

function gmapLayout(nodes, edges, salt = 0, warm = null) {
  let seed = (nodes.length * 7 + 13 + salt * 2654435761) & 0x7fffffff;
  const rand = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; };
  const pos = {};
  let warmed = 0;
  nodes.forEach((nd, i) => {
    if (warm && warm[nd.id]) { pos[nd.id] = { x: warm[nd.id].x, y: warm[nd.id].y }; warmed++; return; }
    const a = i * 2.399;
    pos[nd.id] = { x: GMAP_W / 2 + Math.cos(a) * (40 + rand() * 300), y: GMAP_H / 2 + Math.sin(a) * (40 + rand() * 190) };
  });
  const ids = new Set(nodes.map((nd) => nd.id));
  const E = edges.filter((e) => ids.has(e.src) && ids.has(e.dst));
  const n = nodes.length;
  const k = Math.sqrt((GMAP_W * GMAP_H) / Math.max(1, n)) * 0.82;
  // Fewer passes when most nodes kept their place (a live refresh): just relax.
  const full = Math.max(60, Math.min(300, Math.floor(40000 / Math.max(1, n))));
  const iters = warmed > n * 0.6 ? Math.min(full, 50) : full;
  for (let it = 0; it < iters; it++) {
    const disp = {};
    nodes.forEach((nd) => { disp[nd.id] = { x: 0, y: 0 }; });
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        const a = pos[nodes[i].id], b = pos[nodes[j].id];
        let dx = a.x - b.x, dy = a.y - b.y; const dd = Math.hypot(dx, dy) || 0.01;
        const f = (k * k) / dd, ux = dx / dd, uy = dy / dd;
        disp[nodes[i].id].x += ux * f; disp[nodes[i].id].y += uy * f;
        disp[nodes[j].id].x -= ux * f; disp[nodes[j].id].y -= uy * f;
      }
    }
    E.forEach((e) => {
      const a = pos[e.src], b = pos[e.dst];
      let dx = a.x - b.x, dy = a.y - b.y; const dd = Math.hypot(dx, dy) || 0.01;
      const f = (dd * dd) / k, ux = dx / dd, uy = dy / dd;
      disp[e.src].x -= ux * f; disp[e.src].y -= uy * f;
      disp[e.dst].x += ux * f; disp[e.dst].y += uy * f;
    });
    const t = Math.max(2, 32 * (1 - it / iters));
    nodes.forEach((nd) => {
      const dp = disp[nd.id], p = pos[nd.id], dd = Math.hypot(dp.x, dp.y) || 0.01;
      p.x += (dp.x / dd) * Math.min(dd, t); p.y += (dp.y / dd) * Math.min(dd, t);
      p.x = Math.max(24, Math.min(GMAP_W - 24, p.x)); p.y = Math.max(24, Math.min(GMAP_H - 24, p.y));
    });
  }
  return pos;
}

function gmapRadius(nd, maxP) {
  if (nd.type === "self") return 11;
  return 6 + 12 * Math.sqrt((nd.packets || 1) / Math.max(1, maxP));
}

function gmapNodeTitle(nd, unit = "frames") {
  const bits = [nd.type.toUpperCase(), nd.label || nd.id];
  if (nd.type !== "ssid") bits.push(nd.id);
  if (nd.rssi != null) bits.push(`${nd.rssi} dBm`);
  if (nd.lat != null) bits.push(`${nd.lat.toFixed(5)}, ${nd.lon.toFixed(5)}`);
  bits.push(`${nd.packets} ${unit}`);
  return bits.join(" · ");
}

function gmapShortLabel(nd) {
  let s;
  if (nd.type === "self") s = nd.label || "Us";
  else if (nd.type === "ap") s = nd.label || nd.id.slice(-8);
  else if (nd.type === "ssid") s = nd.label;
  else s = nd.id.slice(-8);
  return s.length > 20 ? s.slice(0, 19) + "…" : s;
}

// A tshark display filter for the packets involving a selected map node, or
// null when it can't be expressed safely (the backend also re-validates).
function gmapNodeFilter(nd) {
  if (nd.type === "ssid") {
    const name = nd.label;
    return /^[A-Za-z0-9 ._-]{1,32}$/.test(name) ? `wlan.ssid=="${name}"` : null;
  }
  return /^[0-9a-f:]{17}$/.test(nd.id) ? `wlan.addr==${nd.id}` : null;
}

function gmapGeo(nodes) {
  const pts = nodes.filter((n) => n.lat != null);
  const geo = {};
  if (!pts.length) return geo;
  let minLa = Infinity, maxLa = -Infinity, minLo = Infinity, maxLo = -Infinity;
  pts.forEach((n) => { minLa = Math.min(minLa, n.lat); maxLa = Math.max(maxLa, n.lat); minLo = Math.min(minLo, n.lon); maxLo = Math.max(maxLo, n.lon); });
  const pad = 70, w = GMAP_W - 2 * pad, h = GMAP_H - 2 * pad;
  const dLa = (maxLa - minLa) || 1e-6, dLo = (maxLo - minLo) || 1e-6;
  pts.forEach((n) => {
    geo[n.id] = { x: pad + ((n.lon - minLo) / dLo) * w, y: pad + (1 - (n.lat - minLa) / dLa) * h };
  });
  return geo;
}

function renderMap(node) {
  const el = $("#cap-root .cap-map");
  if (!el) return;
  const m = cap.map;
  if (!m) { el.innerHTML = ""; return; }
  const d = m.data;
  const hasGeo = !!(d && d.gps && d.gps.available);
  const live = m.source === "live";
  const title = live ? `<h3>Live map <span class="chip live">● Kismet</span></h3>` : `<h3>Map · <span class="mono">${esc(m.name)}</span></h3>`;
  const head = `<div class="gmap-head">${title}<span class="spacer"></span>
    ${hasGeo ? `<button type="button" class="btn gmap-view">${m.view === "geo" ? "Graph view" : "Geo view"}</button>` : ""}
    <button type="button" class="btn gmap-relayout" ${m.busy || !d ? "disabled" : ""}>Re-layout</button>
    <button type="button" class="btn gmap-close">Close</button></div>`;
  if (m.busy && !d) { el.innerHTML = `<div class="gmap">${head}<p class="muted">${live ? "Querying Kismet…" : "Building map…"}</p></div>`; wireMapHead(node, el); return; }
  if (m.err && !d) { el.innerHTML = `<div class="gmap">${head}<div class="svc-result critical">${esc(m.err)}</div></div>`; wireMapHead(node, el); return; }
  if (!d.nodes.length) { el.innerHTML = `<div class="gmap">${head}<p class="muted">${live ? "Kismet is not seeing any Wi-Fi devices yet." : "No 802.11 devices found in this capture."}</p></div>`; wireMapHead(node, el); return; }
  if (!m.pos) m.pos = gmapLayout(d.nodes, d.edges, m.salt, m.warm);
  const geo = m.view === "geo" && hasGeo ? gmapGeo(d.nodes) : {};
  const place = (id) => geo[id] || m.pos[id];
  const maxP = Math.max(...d.nodes.map((nd) => nd.packets || 1));
  const rad = {}; d.nodes.forEach((nd) => { rad[nd.id] = gmapRadius(nd, maxP); });
  const sel = m.sel;
  const inc = new Set();
  if (sel) d.edges.forEach((e) => { if (e.src === sel || e.dst === sel) { inc.add(e.src); inc.add(e.dst); } });
  const dim = (id) => sel && id !== sel && !inc.has(id);
  const unit = d.live ? "packets" : "frames";

  // Which nodes get a text label: keep it sparse so labels don't pile up. With
  // a selection, only the selected node and its neighbours; otherwise the named
  // things (APs, SSIDs), and if there are a lot, just the busiest.
  const labelled = new Set();
  if (sel) { labelled.add(sel); inc.forEach((id) => labelled.add(id)); }
  else {
    const named = d.nodes.filter((nd) => nd.type !== "client");
    (named.length > 24 ? named.slice(0, 24) : named).forEach((nd) => labelled.add(nd.id));
  }
  d.nodes.forEach((nd) => { if (nd.type === "self") labelled.add(nd.id); });  // always show "Us"

  const lines = d.edges.map((e) => {
    const a = place(e.src), b = place(e.dst); if (!a || !b) return "";
    const dx = b.x - a.x, dy = b.y - a.y, dd = Math.hypot(dx, dy) || 1;
    const ex = b.x - (dx / dd) * (rad[e.dst] + 6), ey = b.y - (dy / dd) * (rad[e.dst] + 6);
    const off = sel && e.src !== sel && e.dst !== sel ? " off" : "";
    return `<line class="gedge ${e.kind}${off}" x1="${a.x.toFixed(1)}" y1="${a.y.toFixed(1)}" x2="${ex.toFixed(1)}" y2="${ey.toFixed(1)}" marker-end="url(#ga-${e.kind})"><title>${esc(e.src)} → ${esc(e.dst)} · ${e.kind} · ${e.packets} ${unit}</title></line>`;
  }).join("");

  const dots = d.nodes.map((nd) => {
    const p = place(nd.id); const r = rad[nd.id];
    const label = labelled.has(nd.id) ? `<text class="glabel" x="${p.x.toFixed(1)}" y="${(p.y - r - 4).toFixed(1)}">${esc(gmapShortLabel(nd))}</text>` : "";
    return `<g class="gnode ${nd.type}${nd.id === sel ? " sel" : ""}${dim(nd.id) ? " off" : ""}" data-id="${esc(nd.id)}">
      <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${r.toFixed(1)}"><title>${esc(gmapNodeTitle(nd, unit))}</title></circle>${label}</g>`;
  }).join("");

  const geoNote = hasGeo ? (m.view === "geo" ? "· geographic view (Kismet GPS)" : "· GPS available — switch to geo view") : "· no GPS fix yet — logical layout (add a USB GPS → gpsd)";
  const selNode = sel ? d.nodes.find((nd) => nd.id === sel) : null;

  // The full target list beside the map: everything the map shows, grouped
  // Us → APs → clients → SSIDs and busiest-first within each. A row selects
  // its node on the map and (for a capture) opens that device's full details.
  const tOrder = { self: 0, ap: 1, client: 2, ssid: 3 };
  const targets = d.nodes.slice().sort((a, b) => (tOrder[a.type] - tOrder[b.type]) || ((b.packets || 0) - (a.packets || 0)));
  const targetRows = targets.map((nd) => {
    const isMac = nd.type !== "ssid";
    const nm = nd.label || (isMac ? nd.id.slice(-8) : "(any)");
    const meta = [nd.rssi != null ? `${nd.rssi} dBm` : "", `${nd.packets || 0} ${unit}`].filter(Boolean).join(" · ");
    const own = isMac ? ownedChip(nd.id, nd.label ? [nd.label] : []) : ownedChip("", [nd.label || ""]);
    return `<button type="button" class="gtarget ${nd.type}${nd.id === sel ? " sel" : ""}${own ? " owned" : ""}" data-id="${esc(nd.id)}">
      <span class="gk ${nd.type}">${nd.type === "self" ? "Us" : nd.type.toUpperCase()}</span>
      <span class="gt-name">${esc(nm)}${own}</span>
      ${isMac ? `<span class="gt-mac mono">${esc(nd.id)}</span>` : ""}
      <span class="gt-meta muted">${esc(meta)}</span>
    </button>`;
  }).join("");
  el.innerHTML = `<div class="gmap">${head}
    <div class="gmap-meta muted">${d.counts.ap} APs · ${d.counts.client} clients · ${d.counts.ssid} probed SSIDs · ${d.frames} ${unit}${d.truncated ? " · busiest only (truncated)" : ""}${live ? " · refreshing every 5s" : ""}</div>
    <div class="gmap-legend">
      <span class="gk self">Us</span><span class="gk ap">AP</span><span class="gk client">Client</span><span class="gk ssid">SSID</span>
      ${GMAP_KINDS.map((x) => `<span class="gk-edge ${x.kind}">${x.label}</span>`).join("")}
      <span class="muted">· arrows point origination → destination ${geoNote}</span>
    </div>
    ${selNode ? `<div class="gmap-sel">Selected: <b>${esc(selNode.label || selNode.id)}</b> <span class="muted">(${gmapNodeTitle(selNode, unit)})</span>
      ${!live && /^[0-9a-f:]{17}$/.test(selNode.id) ? `<button type="button" class="btn gmap-devinfo">Device details</button>` : ""}
      ${!live && gmapNodeFilter(selNode) ? `<button type="button" class="btn gmap-packets">Show packets from this device</button>` : ""}
      <button type="button" class="btn gmap-clearsel">Clear</button></div>` : ""}
    <div class="gmap-body">
      <div class="gmap-stage">
        <div class="gmap-zoomctl">
          <button type="button" class="btn gmap-zin" title="Zoom in">+</button>
          <button type="button" class="btn gmap-zout" title="Zoom out">−</button>
          <button type="button" class="btn gmap-zreset" title="Reset view">⤢</button>
        </div>
        <svg class="gmap-svg" viewBox="0 0 ${GMAP_W} ${GMAP_H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="relationship map">
          <defs>${GMAP_KINDS.map((x) => `<marker id="ga-${x.kind}" class="garrow ${x.kind}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z"/></marker>`).join("")}</defs>
          <g class="gmap-vp" transform="translate(${m.zoom.tx.toFixed(2)},${m.zoom.ty.toFixed(2)}) scale(${m.zoom.s.toFixed(4)})">${lines}${dots}</g>
        </svg>
      </div>
      <aside class="gmap-targets">
        <div class="gt-head">Targets <span class="muted">(${targets.length})</span></div>
        ${targetRows}
        ${!live ? `<div class="gt-tip muted">Click a target for its full details.</div>` : ""}
      </aside>
    </div>
  </div>`;
  wireMapHead(node, el);
  wireMapZoomPan(node, el, m);
  el.querySelector(".gmap-clearsel")?.addEventListener("click", () => { m.sel = null; renderMap(node); });
  el.querySelector(".gmap-packets")?.addEventListener("click", () => {
    const nd = selNode && gmapNodeFilter(selNode);
    if (nd) openInspector(node, m.name, nd);
  });
  el.querySelector(".gmap-devinfo")?.addEventListener("click", () => {
    if (selNode) focusDevice(node, m.name, selNode.id);
  });
  el.querySelector(".gmap-targets")?.addEventListener("click", (ev) => {
    const b = ev.target.closest(".gtarget"); if (!b) return;
    const id = b.dataset.id;
    m.sel = id; renderMap(node);
    if (live) return;  // live map has no saved capture to detail against
    const nd = d.nodes.find((n) => n.id === id);
    if (!nd) return;
    if (/^[0-9a-f:]{17}$/.test(nd.id)) focusDevice(node, m.name, nd.id);
    else { const f = gmapNodeFilter(nd); if (f) openInspector(node, m.name, f); }
  });
}

// Open the Devices panel for a capture and jump to one device's full detail,
// opening it if closed and expanding (and scrolling to) that MAC's row.
async function focusDevice(node, name, mac) {
  if (!(cap.devs && cap.devs.name === name)) {
    cap.devs = { name, data: null, busy: true, err: null, open: new Set([mac]), probe: null };
    renderDevices(node);
    try {
      cap.devs.data = await apiSend("POST", `/api/nodes/${enc(node)}/capture/devices`, { name });
    } catch (err) {
      cap.devs.err = err.message;
    } finally {
      cap.devs.busy = false; renderDevices(node);
    }
  } else {
    cap.devs.open.add(mac); renderDevices(node);
  }
  const row = $(`#cap-root .cap-devices .dev-row[data-row="${mac}"]`);
  if (row) row.scrollIntoView({ behavior: "smooth", block: "center" });
  else $("#cap-root .cap-devices")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function gmapSvgPoint(svg, clientX, clientY) {
  const p = svg.createSVGPoint(); p.x = clientX; p.y = clientY;
  const ctm = svg.getScreenCTM();
  if (!ctm) return { x: 0, y: 0 };
  const q = p.matrixTransform(ctm.inverse());
  return { x: q.x, y: q.y };
}

function wireMapZoomPan(node, el, m) {
  const svg = el.querySelector(".gmap-svg");
  const vp = el.querySelector(".gmap-vp");
  if (!svg || !vp) return;
  const apply = () => { vp.setAttribute("transform", `translate(${m.zoom.tx},${m.zoom.ty}) scale(${m.zoom.s})`); };
  const zoomAt = (vb, factor) => {
    const ns = Math.max(0.3, Math.min(8, m.zoom.s * factor));
    m.zoom.tx = vb.x - (vb.x - m.zoom.tx) * (ns / m.zoom.s);
    m.zoom.ty = vb.y - (vb.y - m.zoom.ty) * (ns / m.zoom.s);
    m.zoom.s = ns; apply();
  };
  svg.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    zoomAt(gmapSvgPoint(svg, ev.clientX, ev.clientY), ev.deltaY < 0 ? 1.12 : 1 / 1.12);
  }, { passive: false });

  let last = null, moved = false;
  svg.addEventListener("pointerdown", (ev) => {
    last = gmapSvgPoint(svg, ev.clientX, ev.clientY); moved = false;
    svg.setPointerCapture(ev.pointerId); svg.classList.add("panning");
  });
  svg.addEventListener("pointermove", (ev) => {
    if (!last) return;
    const now = gmapSvgPoint(svg, ev.clientX, ev.clientY);
    const dx = now.x - last.x, dy = now.y - last.y;
    if (!moved && Math.hypot(dx, dy) < 3) return;
    moved = true;
    m.zoom.tx += dx; m.zoom.ty += dy; last = now; apply();
  });
  const endPan = (ev) => {
    if (!last) return;
    last = null; svg.classList.remove("panning");
    if (svg.hasPointerCapture?.(ev.pointerId)) svg.releasePointerCapture(ev.pointerId);
    if (!moved) {
      // Pointer capture makes ev.target the <svg>, so find the node under the
      // cursor by hit-test instead.
      const g = document.elementFromPoint(ev.clientX, ev.clientY)?.closest(".gnode");
      m.sel = g ? g.dataset.id : null; renderMap(node);
    }
  };
  svg.addEventListener("pointerup", endPan);
  svg.addEventListener("pointercancel", () => { last = null; svg.classList.remove("panning"); });

  el.querySelector(".gmap-zin")?.addEventListener("click", () => zoomAt({ x: GMAP_W / 2, y: GMAP_H / 2 }, 1.25));
  el.querySelector(".gmap-zout")?.addEventListener("click", () => zoomAt({ x: GMAP_W / 2, y: GMAP_H / 2 }, 1 / 1.25));
  el.querySelector(".gmap-zreset")?.addEventListener("click", () => { m.zoom = { s: 1, tx: 0, ty: 0 }; apply(); });
}

function wireMapHead(node, el) {
  el.querySelector(".gmap-close").onclick = () => closeMap(node);
  const re = el.querySelector(".gmap-relayout");
  if (re) re.onclick = () => { if (cap.map) { cap.map.salt++; cap.map.pos = null; cap.map.warm = null; renderMap(node); } };
  const vw = el.querySelector(".gmap-view");
  if (vw) vw.onclick = () => { if (cap.map) { cap.map.view = cap.map.view === "geo" ? "graph" : "geo"; renderMap(node); } };
}

// ---- Owned devices & networks (ownership designation) ---------------------

// The owned entry matching a device by its MAC or any of its SSIDs, or null.
function ownedEntry(mac, ssids) {
  const list = cap.owned || [];
  const m = (mac || "").toLowerCase();
  const names = ssids || [];
  return list.find((o) => (o.kind === "mac" && o.value === m) || (o.kind === "ssid" && names.includes(o.value))) || null;
}

function ownedChip(mac, ssids) {
  const o = ownedEntry(mac, ssids);
  return o ? `<span class="chip owned" title="${esc(o.label || "designated as yours")}">Owned</span>` : "";
}

async function refreshOwned(node) {
  const box = $("#cap-root .cap-owned-list");
  try {
    const r = await apiGet(`/api/nodes/${enc(node)}/capture/owned`);
    cap.owned = r.owned || [];
  } catch {
    cap.owned = [];
  }
  if (box) {
    box.innerHTML = cap.owned.length
      ? cap.owned.map((o) => `<span class="chip owned">${esc(o.label || o.value)} <span class="muted">(${o.kind === "mac" ? "device" : "network"})</span> <button type="button" class="chip-x" data-okind="${o.kind}" data-orm="${esc(o.value)}" title="Remove">×</button></span>`).join("")
      : `<span class="muted">Nothing marked owned yet.</span>`;
  }
  // Re-render any open panels so their Owned badges update.
  if (cap.devs) renderDevices(node);
  if (cap.map) renderMap(node);
}

function setOwnedResult(kind, msg) {
  const el = $("#cap-root .cap-owned-result");
  if (el) { el.className = `svc-result cap-owned-result ${kind}`; el.textContent = msg || ""; }
}

async function ownedAdd(node) {
  const kind = $("#cap-root [name=okind]").value;
  const value = $("#cap-root [name=ovalue]").value.trim();
  const label = $("#cap-root [name=olabel]").value.trim();
  if (!value) { setOwnedResult("warning", "Enter a MAC address or SSID."); return; }
  setOwnedResult("pending", "Saving…");
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/capture/owned`, { kind, value, label });
    $("#cap-root [name=ovalue]").value = ""; $("#cap-root [name=olabel]").value = "";
    setOwnedResult("good", `Marked ${value} as owned.`);
    refreshOwned(node);
  } catch (err) {
    setOwnedResult("critical", err.message);
  }
}

async function ownedRemove(node, kind, value) {
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/capture/owned/remove`, { kind, value });
    setOwnedResult("good", `Unmarked ${value}.`);
    refreshOwned(node);
  } catch (err) {
    setOwnedResult("critical", err.message);
  }
}

// Toggle a device's owned status by MAC, from the Devices panel.
async function toggleOwned(node, mac, label) {
  const o = ownedEntry(mac, []);
  try {
    if (o && o.kind === "mac") {
      await apiSend("POST", `/api/nodes/${enc(node)}/capture/owned/remove`, { kind: "mac", value: mac });
    } else {
      await apiSend("POST", `/api/nodes/${enc(node)}/capture/owned`, { kind: "mac", value: mac, label: label || "" });
    }
    refreshOwned(node);
  } catch (err) {
    setCapResult("critical", err.message);
  }
}

// ---- WPA decryption keys --------------------------------------------------

async function refreshKeys(node) {
  const box = $("#cap-root .cap-keys-list");
  if (!box) return;
  try {
    const r = await apiGet(`/api/nodes/${enc(node)}/capture/keys`);
    const keys = r.keys || [];
    box.innerHTML = keys.length
      ? keys.map((k) => `<span class="chip keychip">${esc(k.ssid)} <button type="button" class="chip-x" data-krm="${esc(k.ssid)}" title="Remove">×</button></span>`).join("")
      : `<span class="muted">No keys stored — captures are read without decryption.</span>`;
  } catch (err) {
    box.innerHTML = `<span class="muted">${esc(err.message)}</span>`;
  }
}

function setKeysResult(kind, msg) {
  const el = $("#cap-root .cap-keys-result");
  if (el) { el.className = `svc-result cap-keys-result ${kind}`; el.textContent = msg || ""; }
}

async function keysAdd(node) {
  const ssid = $("#cap-root [name=kssid]").value.trim();
  const passEl = $("#cap-root [name=kpass]");
  const passphrase = passEl.value;
  if (ssid.length < 1 || passphrase.length < 8) { setKeysResult("warning", "Enter an SSID and a WPA2 passphrase (8–63 characters)."); return; }
  setKeysResult("pending", "Storing key…");
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/capture/keys`, { ssid, passphrase });
    passEl.value = ""; $("#cap-root [name=kssid]").value = "";
    setKeysResult("good", `Key stored for ${ssid}. Re-open Inspect/Devices to decode with it.`);
    refreshKeys(node);
  } catch (err) {
    setKeysResult("critical", err.message);
  }
}

async function keysRemove(node, ssid) {
  setKeysResult("pending", "Removing…");
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/capture/keys/remove`, { ssid });
    setKeysResult("good", `Removed the key for ${ssid}.`);
    refreshKeys(node);
  } catch (err) {
    setKeysResult("critical", err.message);
  }
}

// ---- Devices: what the captured stations/APs claim to be -----------------

// ---- Auth events: the join sequence (auth/assoc/EAPOL), live-monitorable ---

async function openAuth(node, name) {
  if (cap.auth && cap.auth.name === name) { stopAuthMonitor(); cap.auth = null; renderAuth(node); return; }
  stopAuthMonitor();
  cap.auth = { name, data: null, busy: true, err: null, live: false };
  renderAuth(node);
  authFetch(node, true);
}

async function authFetch(node, first) {
  const a = cap.auth; if (!a) return;
  if (first) { a.busy = true; renderAuth(node); }
  try {
    a.data = await apiSend("POST", `/api/nodes/${enc(node)}/capture/auth`, { name: a.name });
    a.err = null;
  } catch (err) {
    a.err = err.message; a.errout = err.detail?.output || null; if (first) a.data = null;
  } finally {
    if (cap.auth !== a) return;  // closed/replaced while we were fetching
    a.busy = false;
    // Live monitor: keep refreshing while this is the file still recording.
    const st = cap.status;
    a.live = !!(st && st.running && st.capture && st.capture.file === a.name && !a.err);
    renderAuth(node);
    stopAuthMonitor();
    if (a.live) authTimer = setTimeout(() => authFetch(node, false), 4000);
  }
}

function authKindTag(k) {
  const cls = /Deauth|Disassoc/.test(k) ? "deauth" : /EAPOL/.test(k) ? "eapol" : /Auth/.test(k) ? "auth" : "assoc";
  return `<span class="auth-k ${cls}">${esc(k)}</span>`;
}

function authShowFrame(node, name, no) {
  if (!(cap.insp && cap.insp.name === name)) cap.insp = { name, offset: 1, limit: 200, filter: "", list: null, detail: null, busy: false, err: null };
  renderInspect(node);
  inspectPacket(node, no);
  $("#cap-root .cap-inspect")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderAuth(node) {
  const el = $("#cap-root .cap-auth");
  if (!el) return;
  const a = cap.auth;
  if (!a) { el.innerHTML = ""; stopAuthMonitor(); return; }
  const head = `<div class="gmap-head"><h3>Auth events · <span class="mono">${esc(a.name)}</span>${a.live ? ' <span class="chip live">● monitoring</span>' : ""}</h3><span class="spacer"></span><button type="button" class="btn auth-refresh" ${a.busy ? "disabled" : ""}>Refresh</button><button type="button" class="btn auth-close">Close</button></div>`;
  if (a.busy && !a.data) { el.innerHTML = `<div class="gmap">${head}<p class="muted">Reading auth / handshake frames…</p></div>`; wireAuth(node, el); return; }
  if (a.err && !a.data) { el.innerHTML = `<div class="gmap">${head}<div class="svc-result critical">${esc(a.err)}${a.errout ? `<details open><summary>tshark output</summary><pre class="mono out">${esc(a.errout)}</pre></details>` : ""}</div></div>`; wireAuth(node, el); return; }
  const d = a.data || { events: [], count: 0 };
  const rows = d.events.map((e) => `<tr class="auth-row" data-no="${e.no}">
      <td class="mono">${e.no}</td><td class="mono">${esc(e.time)}</td>
      <td>${authKindTag(e.kind)}</td>
      <td class="mono">${esc(e.sta || "—")}</td><td class="mono">${esc(e.ap || "—")}</td>
      <td>${esc(e.ssid || "")}</td><td class="mono">${e.channel ?? "—"}</td>
    </tr>`).join("");
  el.innerHTML = `<div class="gmap">${head}
    <div class="info-box">These are the join frames <b>on the capture's channel only</b>. A device's authentication shows up only if we were listening on its AP's channel at that moment — use <b>Scan channels</b> to find the AP's channel, capture there, then toggle the device's Wi-Fi. EAPOL M1–M4 is the WPA 4-way handshake.</div>
    <div class="gmap-meta muted">${d.count} event${d.count === 1 ? "" : "s"}${d.truncated ? ` (first ${d.count} shown)` : ""} · click a row for its frame${a.live ? " · refreshing every 4s" : ""}</div>
    ${d.events.length ? `<table class="wt-table auth-table"><thead><tr><th>#</th><th>Time</th><th>Event</th><th>Station</th><th>AP (BSSID)</th><th>SSID</th><th>Ch</th></tr></thead><tbody>${rows}</tbody></table>` : `<p class="muted">No authentication, (re)association, deauth or EAPOL frames${a.live ? " yet" : ""} in this capture.</p>`}
  </div>`;
  wireAuth(node, el);
}

function wireAuth(node, el) {
  el.querySelector(".auth-close").onclick = () => { stopAuthMonitor(); cap.auth = null; renderAuth(node); };
  el.querySelector(".auth-refresh").onclick = () => { if (!cap.auth?.busy) authFetch(node, true); };
  el.querySelector(".auth-table tbody")?.addEventListener("click", (ev) => {
    const row = ev.target.closest(".auth-row");
    if (row && cap.auth) authShowFrame(node, cap.auth.name, Number(row.dataset.no));
  });
}

async function openDevices(node, name) {
  if (cap.devs && cap.devs.name === name) { cap.devs = null; renderDevices(node); return; }
  cap.devs = { name, data: null, busy: true, err: null, open: new Set(), probe: null };
  renderDevices(node);
  try {
    cap.devs.data = await apiSend("POST", `/api/nodes/${enc(node)}/capture/devices`, { name });
  } catch (err) {
    cap.devs.err = err.message;
  } finally {
    cap.devs.busy = false; renderDevices(node);
  }
}

function devWps(w) {
  if (!w) return "";
  const bits = [w.manufacturer, w.model_name, w.model_number].filter(Boolean);
  const s = bits.join(" ") || w.device_name || "";
  return s;
}

function devName(d) {
  // Best human-readable identity claim for a device.
  const mdns = (d.mdns && d.mdns.length) ? d.mdns[0].replace(/\.local$/i, "") : "";
  return d.hostname || d.netbios || mdns || (d.wps && d.wps.device_name) || devWps(d.wps) || "";
}

function devDetailRows(x) {
  // Every field we have for a device, nothing elided.
  const r = [];
  const add = (k, v) => { if (v !== undefined && v !== null && v !== "" && !(Array.isArray(v) && !v.length)) r.push([k, v]); };
  add("Likely device / purpose", x.kind);
  add("MAC", x.mac + (x.random ? "  (randomised / locally-administered)" : ""));
  if (x.random) add("Vendor (OUI)", "— (randomised MAC)");
  else if (x.vendor) add("Vendor (OUI)", `${x.vendor}  — the Wi-Fi chipset maker, not necessarily the brand`);
  add("Role", x.role === "ap" ? "Access point" : "Client / station");
  add("Wi-Fi generation", x.wifi_gen);
  if (x.role === "ap") { add("Security", x.security); add("WPS enabled", x.wps_enabled ? "yes" : "no"); }
  const w = x.wps || {};
  add("WPS device name", w.device_name); add("WPS manufacturer", w.manufacturer);
  add("WPS model name", w.model_name); add("WPS model number", w.model_number);
  add("WPS serial", w.serial);
  add("Advertises SSID", x.advertised.join(", "));
  add("Probes for SSIDs", x.probed.join(", "));
  add("DHCP hostname", x.hostname); add("DHCP vendor class", x.vendor_class);
  add("NetBIOS name", x.netbios);
  add("mDNS / Bonjour", x.mdns.join(", "));
  add("HTTP user-agent", x.user_agent); add("SSDP / UPnP server", x.ssdp);
  add("Frames seen", x.packets);
  return r.map(([k, v]) => `<div class="dev-kv"><span class="dev-k">${esc(k)}</span><span class="dev-v mono">${esc(String(v))}</span></div>`).join("");
}

function renderDevices(node) {
  const el = $("#cap-root .cap-devices");
  if (!el) return;
  const s = cap.devs;
  if (!s) { el.innerHTML = ""; return; }
  const head = `<div class="gmap-head"><h3>Devices · <span class="mono">${esc(s.name)}</span></h3><span class="spacer"></span><button type="button" class="btn devs-close">Close</button></div>`;
  if (s.busy) { el.innerHTML = `<div class="gmap">${head}<p class="muted">Reading device identities…</p></div>`; el.querySelector(".devs-close").onclick = () => { cap.devs = null; renderDevices(node); }; return; }
  if (s.err) { el.innerHTML = `<div class="gmap">${head}<div class="svc-result critical">${esc(s.err)}</div></div>`; el.querySelector(".devs-close").onclick = () => { cap.devs = null; renderDevices(node); }; return; }
  const d = s.data;
  const rows = d.devices.map((x) => {
    const open = s.open.has(x.mac);
    const vendor = x.random ? '<span class="chip">randomised</span>' : esc(x.vendor || "—");
    const claim = devName(x);
    const net = x.role === "ap" ? (x.advertised.map(esc).join(", ") || "<span class='muted'>(hidden)</span>") : (x.probed.length ? `${x.probed.length}: ${x.probed.slice(0, 3).map(esc).join(", ")}${x.probed.length > 3 ? "…" : ""}` : "<span class='muted'>—</span>");
    const sec = x.role === "ap" ? `<span class="chip">${esc(x.security || "?")}</span>${x.wps_enabled ? ' <span class="chip">WPS</span>' : ""}` : "";
    const owned = ownedEntry(x.mac, x.advertised);
    const ownBtn = (owned && owned.kind === "ssid")
      ? ""  // owned via its network; manage that in the Owned section
      : `<button type="button" class="btn${owned ? " on" : ""}" data-own="${esc(x.mac)}" data-ownlabel="${esc(claim || x.kind || "")}" title="Designate this device as yours">${owned ? "✓ Owned" : "Mark owned"}</button>`;
    return `<tr class="dev-row${owned ? " owned" : ""}" data-row="${esc(x.mac)}">
      <td><button type="button" class="dev-caret" aria-label="details">${open ? "▾" : "▸"}</button></td>
      <td><span class="mono">${esc(x.mac)}</span>${x.self ? ' <span class="chip" style="color:var(--g-self);border-color:var(--g-self)">Us</span>' : ""}${ownedChip(x.mac, x.advertised)}<div class="muted">${vendor}</div></td>
      <td>${x.role === "ap" ? "AP" : "client"}<div class="muted">${esc(x.wifi_gen)}</div></td>
      <td>${claim ? esc(claim) : '<span class="muted">—</span>'}${x.kind ? `<div class="dev-kind">${esc(x.kind)}</div>` : ""}</td>
      <td>${x.role === "ap" ? "advertises" : "probes for"}: ${net}${sec ? `<div>${sec}</div>` : ""}</td>
      <td class="wt-act">${ownBtn}${x.role === "ap" && x.security === "open" ? `<button type="button" class="btn" data-probe="${esc(x.mac)}" data-ssid="${esc(x.advertised[0] || "")}" title="Join this open network and ask the device what it is (active)">Probe (active)</button>` : ""}<button type="button" class="btn" data-dpk="${esc(x.mac)}">Packets</button></td>
    </tr>${open ? `<tr class="dev-detail"><td></td><td colspan="5">${devDetailRows(x)}</td></tr>` : ""}`;
  }).join("");
  el.innerHTML = `<div class="gmap">${head}
    <div class="cap-confirm devs-confirm"></div>
    <div class="gmap-meta muted">${d.count} devices${d.truncated ? " (busiest shown)" : ""} · click a row for everything captured about it</div>
    <div class="info-box">${d.open_net_data ? "Open-network payloads were present: DHCP / NetBIOS / mDNS / user-agent decoded where seen." : "Encrypted network: only unencrypted management-frame data is shown (hostnames and payload identity are not readable without the key)."} Randomised MACs are flagged; the Wi-Fi generation / WPS fingerprint still identifies them.</div>
    ${renderProbe()}
    <table class="wt-table devs-table"><thead><tr><th></th><th>Device</th><th>Type</th><th>Claims to be</th><th>Networks / security</th><th></th></tr></thead>
    <tbody>${rows || `<tr><td colspan="6" class="muted">No Wi-Fi devices found.</td></tr>`}</tbody></table>
  </div>`;
  el.querySelector(".devs-close").onclick = () => { cap.devs = null; renderDevices(node); };
  el.querySelector(".devs-probe-close")?.addEventListener("click", () => { s.probe = null; renderDevices(node); });
  el.querySelector(".devs-table")?.addEventListener("click", (ev) => {
    const ob = ev.target.closest("button[data-own]");
    if (ob) { toggleOwned(node, ob.dataset.own, ob.dataset.ownlabel); return; }
    const pb = ev.target.closest("button[data-probe]");
    if (pb) { probeDevice(node, pb.dataset.ssid, pb.dataset.probe, false); return; }
    const pk = ev.target.closest("button[data-dpk]");
    if (pk) { openInspector(node, s.name, `wlan.addr==${pk.dataset.dpk}`); return; }
    const row = ev.target.closest(".dev-row");
    if (row) { const mac = row.dataset.row; s.open.has(mac) ? s.open.delete(mac) : s.open.add(mac); renderDevices(node); }
  });
}

// ---- Active device probe: join an open network and ask the device ---------

function probeRadio() {
  // Prefer the radio chosen in the capture form, else the first on the node.
  return $("#cap-root [name=radio]")?.value || (cap.radios || [])[0]?.id || "";
}

async function probeDevice(node, ssid, bssid, force) {
  const radio = probeRadio();
  if (!radio) { setCapResult("warning", "No Wi-Fi radio on this node to probe with."); return; }
  if (!ssid) { setCapResult("warning", "That AP has no advertised SSID to join."); return; }
  const run = () => doProbe(node, radio, ssid, bssid, force);
  if (force) { run(); return; }
  askConfirm($("#cap-root .devs-confirm"), {
    title: `Actively probe “${ssid}”?`,
    body: `This is not passive: the radio will <b>join the open network ${esc(ssid)}</b>, get an address, and query the device (HTTP, UPnP/SSDP, mDNS) to identify it, then disconnect. Only do this for a device you are entitled to probe.`,
    action: "Join and probe", danger: true,
  }, run);
}

async function doProbe(node, radio, ssid, bssid, force) {
  const s = cap.devs; if (!s) return;
  s.probe = { ssid, busy: true, err: null, data: null };
  renderDevices(node);
  try {
    s.probe.data = await apiSend("POST", `/api/nodes/${enc(node)}/wifi/radios/${enc(radio)}/probe`, { ssid, bssid: bssid || null, force });
  } catch (err) {
    if (err.status === 409 && err.detail?.needs_force) {
      s.probe = null;
      askConfirm($("#cap-root .devs-confirm"), {
        title: "Probe the node's own uplink radio?",
        body: `${esc(err.message)}`,
        action: "Probe anyway", danger: true,
      }, () => doProbe(node, radio, ssid, bssid, true));
      return;
    }
    s.probe.err = err.message;
  } finally {
    if (s.probe) s.probe.busy = false;
    renderDevices(node);
  }
}

function renderProbe() {
  const p = cap.devs?.probe;
  if (!p) return "";
  const head = `<div class="probe-head"><b>Active probe · ${esc(p.ssid)}</b><span class="spacer"></span><button type="button" class="btn devs-probe-close">Close</button></div>`;
  if (p.busy) return `<div class="probe-box">${head}<p class="muted">Joining ${esc(p.ssid)} and querying the device…</p></div>`;
  if (p.err) return `<div class="probe-box">${head}<div class="svc-result critical">${esc(p.err)}</div></div>`;
  const d = p.data || {};
  if (!d.connected) return `<div class="probe-box">${head}<div class="svc-result warning">Could not join ${esc(p.ssid)}.</div></div>`;
  const f = d.findings || {};
  const kv = (k, v) => v ? `<div class="dev-kv"><span class="dev-k">${esc(k)}</span><span class="dev-v mono">${esc(String(v))}</span></div>` : "";
  const http = f.http ? `<div class="probe-sec"><h4>HTTP (${esc(f.http.url || "")})</h4>${kv("Status", f.http.status)}${kv("Server", f.http.server)}${kv("Page title", f.http.title)}</div>` : "";
  const upnp = (f.upnp || []).length ? `<div class="probe-sec"><h4>UPnP / SSDP</h4>${f.upnp.map((u) => `<div class="probe-dev">${kv("Name", u.friendly_name)}${kv("Manufacturer", u.manufacturer)}${kv("Model", [u.model_name, u.model_number].filter(Boolean).join(" "))}${kv("Description", u.model_description)}${kv("Type", u.device_type)}${kv("Serial", u.serial)}</div>`).join("")}</div>` : "";
  const mdns = (f.mdns || []).length ? `<div class="probe-sec"><h4>mDNS / Bonjour</h4>${f.mdns.map((m) => `<div class="dev-kv"><span class="dev-k mono">${esc(m.type)}</span><span class="dev-v">${esc(m.name)}${m.model ? ` — ${esc(m.model)}` : ""}</span></div>`).join("")}</div>` : "";
  const body = http + upnp + mdns || `<p class="muted">Joined ${esc(p.ssid)} (gateway ${esc(d.gateway || "?")}), but the device returned no HTTP banner, UPnP description or mDNS records.</p>`;
  return `<div class="probe-box">${head}<div class="muted">Joined as ${esc(d.our_ip || "?")}, device at ${esc(d.gateway || "?")}.</div>${body}</div>`;
}

function ensureCaptureLayout(node) {
  if ($("#cap-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="cap-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head"><h2>Packet capture</h2><span class="cap-status"></span><span class="spacer"></span>
        <div class="svc-actions admin-only"><button type="button" class="btn cap-livemap">Live map (Kismet)</button><button type="button" class="btn danger cap-stop" hidden>Stop capture</button></div>
      </div>
      <div class="cap-confirm"></div>
      <div class="svc-result cap-result" role="status" aria-live="polite"></div>
      <div class="cap-notes"></div>
      <form class="cap-form admin-only" onsubmit="return false" hidden>
        <h3>New capture</h3>
        <label>Tool <select name="tool"></select></label>
        <label>Radio <select name="radio"></select></label>
        <label class="cap-chanlabel">Channel <select name="channel"></select></label>
        <label class="cap-hoplabel"><input type="checkbox" name="hop"> Hop channels</label>
        <label class="cap-bandlabel" hidden>Band <select name="band"><option value="all">2.4 + 5 GHz</option><option value="2.4">2.4 GHz</option><option value="5">5 GHz</option></select></label>
        <button type="button" class="btn cap-scan" title="Scan for nearby access points and count them per channel">Scan channels</button>
        <button type="button" class="btn primary cap-start">Start capture…</button>
        <div class="muted cap-adapter-note"></div>
        <p class="muted cap-handshake-tip">To recover a WPA2 key (or decrypt with a stored key), the capture must contain a client's <b>4-way handshake</b> (EAPOL M1–M4) plus the auth/association frames. These only appear when a device <b>joins</b> the network, so lock to the AP's channel and capture for a few minutes while a device connects or reconnects. A short capture with no join catches none — tcpdump's short runs are the usual cause of "missing frames".</p>
      </form>
      <div class="cap-keys admin-only">
        <h3>Decryption keys</h3>
        <p class="muted">WPA2 passphrases for networks <b>you operate</b>. tshark uses them to decrypt that traffic in Inspect / Devices / Map, so hostnames and payload identity appear. Decryption needs the client's 4-way handshake present in the capture. Stored as a derived key, never the passphrase; WPA3 is not covered by this path.</p>
        <div class="cap-keys-list"></div>
        <form class="cap-keys-add" onsubmit="return false">
          <label>SSID <input name="kssid" maxlength="32" autocomplete="off"></label>
          <label>Passphrase <input name="kpass" type="password" minlength="8" maxlength="63" autocomplete="off"></label>
          <button type="button" class="btn cap-keys-save">Add key</button>
        </form>
        <div class="svc-result cap-keys-result" role="status" aria-live="polite"></div>
      </div>
      <div class="cap-owned admin-only">
        <h3>Owned devices &amp; networks</h3>
        <p class="muted">Designate the devices, access points and SSIDs that are <b>yours</b>. They're tagged <b>Owned</b> across the Devices panel and the map, so you know what is safe to dig into (read, hex dumps, active probe). Add a device by MAC or a whole network by SSID.</p>
        <div class="cap-owned-list"></div>
        <form class="cap-owned-add" onsubmit="return false">
          <label>Type <select name="okind"><option value="mac">Device (MAC)</option><option value="ssid">Network (SSID)</option></select></label>
          <label>Value <input name="ovalue" maxlength="32" autocomplete="off" placeholder="aa:bb:cc:dd:ee:ff or SSID"></label>
          <label>Label <input name="olabel" maxlength="64" autocomplete="off" placeholder="e.g. My doorbell"></label>
          <button type="button" class="btn cap-owned-save">Mark owned</button>
        </form>
        <div class="svc-result cap-owned-result" role="status" aria-live="polite"></div>
      </div>
      <h3>Capture files</h3>
      <div class="cap-files"></div>
      <div class="cap-auth"></div>
      <div class="cap-devices"></div>
      <div class="cap-map"></div>
      <div class="cap-inspect"></div>
    </section>
  </div>`;
  Object.assign(cap, { node, status: null, radios: null, fetched: 0, busy: false, insp: null, map: null, devs: null, auth: null, owned: [], chanCounts: null });
  const root = $("#cap-root");
  root.querySelector(".cap-start").addEventListener("click", () => confirmCapture(root, node));
  root.querySelector(".cap-scan").addEventListener("click", () => scanChannels(root, node));
  root.querySelector(".cap-livemap").addEventListener("click", () => openLiveMap(node));
  root.querySelector(".cap-keys-save").addEventListener("click", () => keysAdd(node));
  root.querySelector(".cap-keys-list").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-krm]");
    if (b) keysRemove(node, b.dataset.krm);
  });
  refreshKeys(node);
  root.querySelector(".cap-owned-save").addEventListener("click", () => ownedAdd(node));
  root.querySelector(".cap-owned-list").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-orm]");
    if (b) ownedRemove(node, b.dataset.okind, b.dataset.orm);
  });
  refreshOwned(node);
  root.querySelector(".cap-stop").addEventListener("click", () => {
    askConfirm(root.querySelector(".cap-confirm"), {
      title: "Stop the capture?",
      body: "The file is finished and the adapter is handed back to its Wi-Fi roles.",
      action: "Stop capture", danger: true,
    }, () => captureCall(node, "stop"));
  });
  root.querySelector("[name=radio]").addEventListener("change", () => fillCaptureChannels(root));
  root.querySelector("[name=hop]").addEventListener("change", (ev) => {
    const hop = ev.target.checked;
    root.querySelector(".cap-bandlabel").hidden = !hop;
    // When hopping, the single channel is only a starting point — de-emphasise.
    root.querySelector(".cap-chanlabel").classList.toggle("muted", hop);
  });
  root.querySelector(".cap-files").addEventListener("click", (ev) => {
    const dl = ev.target.closest("button[data-dl]");
    if (dl) { downloadCapture(node, dl.dataset.dl, dl); return; }
    const an = ev.target.closest("button[data-analyze]");
    if (an) { if (!cap.busy) captureCall(node, "analyze", { name: an.dataset.analyze }); return; }
    const dv = ev.target.closest("button[data-devices]");
    if (dv) { openDevices(node, dv.dataset.devices); return; }
    const mp = ev.target.closest("button[data-map]");
    if (mp) { openMap(node, mp.dataset.map); return; }
    const ins = ev.target.closest("button[data-inspect]");
    if (ins) { openInspector(node, ins.dataset.inspect); return; }
    const au = ev.target.closest("button[data-auth]");
    if (au) { openAuth(node, au.dataset.auth); return; }
    const del = ev.target.closest("button[data-del]");
    if (!del || cap.busy) return;
    const name = del.dataset.del;
    askConfirm(root.querySelector(".cap-confirm"), {
      title: "Delete this capture file?",
      body: `<span class="mono">${esc(name)}</span> is removed from ${esc(node)}.`,
      action: "Delete", danger: true,
    }, () => captureCall(node, "delete", { name }));
  });
}

function fillCaptureChannels(root) {
  const radios = capMonitorRadios();
  const r = radios.find((x) => x.id === root.querySelector("[name=radio]").value) || radios[0];
  const csel = root.querySelector("[name=channel]");
  const want = csel.value;
  // Per-channel AP counts from a scan, but only while they match this radio.
  const counts = (cap.chanCounts && cap.chanCounts.radio === r?.id) ? cap.chanCounts.counts : null;
  let chans = (r?.channels || []).filter((c) => !c.disabled);
  if (counts) {
    // Surface the busy channels (where the devices are) to the top.
    chans = chans.slice().sort((a, b) => (counts[b.channel] || 0) - (counts[a.channel] || 0) || a.channel - b.channel);
  }
  csel.innerHTML = chans.map((c) => {
    const n = counts ? (counts[c.channel] || 0) : null;
    const tail = n === null ? "" : ` · ${n} network${n === 1 ? "" : "s"}`;
    return `<option value="${c.channel}"${String(c.channel) === want ? " selected" : ""}>${c.band} GHz · ch ${c.channel}${tail}</option>`;
  }).join("");
  const defRoute = r && (r.interfaces || []).some((i) => i.default_route);
  root.querySelector(".cap-adapter-note").innerHTML = r
    ? `Capture takes over <b>${esc(r.primary || r.phy)}</b> in monitor mode on one channel and hands it back when you stop.${defRoute ? ' <span class="warn-text">This radio carries the node\'s default route: capturing will cut its network until you stop.</span>' : ""}`
    : "No monitor-capable radio on this node.";
}

async function scanChannels(root, node) {
  const radio = root.querySelector("[name=radio]").value;
  if (!radio) { setCapResult("warning", "Pick a radio to scan first."); return; }
  const btn = root.querySelector(".cap-scan");
  const label = btn.textContent;
  btn.disabled = true; btn.textContent = "Scanning…";
  setCapResult("pending", "Scanning for nearby access points (this takes a few seconds)…");
  try {
    const r = await apiSend("POST", `/api/nodes/${enc(node)}/wifi/radios/${enc(radio)}/scan`, {});
    const counts = {};
    for (const net of r.networks || []) {
      if (net.channel != null) counts[net.channel] = (counts[net.channel] || 0) + 1;
    }
    cap.chanCounts = { radio, counts, at: Date.now() };
    fillCaptureChannels(root);
    const total = (r.networks || []).length;
    setCapResult("good", total
      ? `Found ${total} access point${total === 1 ? "" : "s"}. Channels now show their count, busiest first — a busier channel is where more devices are.`
      : "No access points seen on this scan. Try again, or the band may be quiet right now.");
  } catch (err) {
    // Scanning needs the radio's primary in managed/idle mode. If it is an AP
    // or in monitor, offer to turn those roles off right here and rescan.
    if (err.status === 409 && capRadioConflictRoles(radio).length) {
      offerFreeRadio(root, node, radio);
    } else {
      setCapResult("critical", err.message, err.detail);
    }
  } finally {
    btn.disabled = false; btn.textContent = label;
  }
}

// The roles on a radio that block a scan (AP or monitor), from the last status.
function capRadioConflictRoles(radio) {
  const r = (cap.radios || []).find((x) => x.id === radio);
  return Object.keys(r?.config || {}).filter((x) => x === "ap" || x === "monitor");
}

function offerFreeRadio(root, node, radio) {
  const block = capRadioConflictRoles(radio);
  const keepClient = !!(cap.radios || []).find((x) => x.id === radio)?.config?.client;
  const names = block.map((x) => (x === "ap" ? "access point" : "monitor")).join(" and ");
  const el = $("#cap-root .cap-result");
  if (!el) return;
  el.className = "svc-result cap-result warning";
  el.innerHTML = `<div>Scanning needs this radio in client/idle mode, but it is running <b>${esc(names)}</b>. Turn ${block.length > 1 ? "those roles" : "that role"} off to scan?${keepClient ? " Its client connection stays up." : ""}</div>
    <div class="cap-scan-fix">
      <button type="button" class="btn primary cap-free">Turn off ${esc(names)} &amp; scan</button>
      <a class="btn" href="#/node/${enc(node)}/wifi">Manage Wi-Fi roles…</a>
    </div>`;
  el.querySelector(".cap-free").addEventListener("click", () => freeRadioAndScan(root, node, radio, false));
}

async function freeRadioAndScan(root, node, radio, force) {
  const r = (cap.radios || []).find((x) => x.id === radio);
  const block = capRadioConflictRoles(radio);
  // Keep the client role as-is (psk null leaves the stored one in place); drop
  // the AP/monitor roles by leaving them out of the payload.
  const roles = {};
  const c = r?.config?.client;
  if (c) {
    roles.client = {
      ssid: c.ssid, security: c.security || "wpa-psk", hidden: !!c.hidden,
      psk: null, ipv4: c.ipv4 || { method: "auto" }, route: c.route || "backup",
    };
  }
  const names = block.map((x) => (x === "ap" ? "access point" : "monitor")).join(" and ");
  setCapResult("pending", `Turning off ${names} on ${r?.primary || radio}…`);
  try {
    await apiSend("PUT", `/api/nodes/${enc(node)}/wifi/radios/${enc(radio)}`, { roles, force });
  } catch (err) {
    if (err.status === 409 && err.detail?.needs_force) {
      askConfirm(root.querySelector(".cap-confirm"), {
        title: `Free ${r?.primary || radio} for scanning?`,
        body: `${err.message} This radio will briefly leave its network while scanning.`,
        action: "Turn off and scan", danger: true,
      }, () => freeRadioAndScan(root, node, radio, true));
      return;
    }
    setCapResult("critical", err.message, err.detail);
    return;
  }
  // Roles changed: refresh status so the radio list and config are current,
  // then scan on the now-managed interface.
  cap.fetched = 0;
  await renderCapturePage(node);
  const fresh = $("#cap-root");
  if (cap.node !== node || !fresh) return;
  const rsel = fresh.querySelector("[name=radio]");
  if (rsel) { rsel.value = radio; fillCaptureChannels(fresh); }
  scanChannels(fresh, node);
}

function confirmCapture(root, node) {
  const tool = root.querySelector("[name=tool]").value;
  const radio = root.querySelector("[name=radio]").value;
  const channel = parseInt(root.querySelector("[name=channel]").value, 10);
  const hop = root.querySelector("[name=hop]").checked;
  const band = root.querySelector("[name=band]").value;
  if (!radio) { setCapResult("warning", "Pick a radio first."); return; }
  if (!hop && !channel) { setCapResult("warning", "Pick a channel, or turn on Hop channels."); return; }
  const bandLabel = { all: "2.4 + 5 GHz", "2.4": "2.4 GHz", "5": "5 GHz" }[band];
  const where = hop
    ? `hopping across <b>${bandLabel}</b> channels (~250 ms each)`
    : `in monitor mode on <b>channel ${channel}</b>`;
  const body = { tool, radio, hop, band };
  if (channel) body.channel = channel;
  askConfirm(root.querySelector(".cap-confirm"), {
    title: `Start a ${tool} capture?`,
    body: `Takes over the adapter ${where}. ${hop ? "Hopping catches joins on any channel but only briefly dwells on each, so a given handshake can be missed — lock to a channel if you know it. " : ""}Kismet and the Wi-Fi roles on it pause until you stop.`,
    action: "Start capture",
  }, () => captureCall(node, "start", body));
}

async function renderCapturePage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / Packet capture`);
  ensureCaptureLayout(node);
  if (cap.status && !cap.status.running && Date.now() - cap.fetched < 8000) return;
  const [st, wifi] = await Promise.all([
    apiSend("GET", `/api/nodes/${enc(node)}/capture`),
    apiSend("GET", `/api/nodes/${enc(node)}/wifi`).catch(() => null),
  ]);
  if (cap.node !== node) return;
  cap.status = st;
  cap.radios = wifi?.radios || [];
  cap.fetched = Date.now();
  const root = $("#cap-root");
  const [kind, label] = captureState(st);
  root.querySelector(".cap-status").innerHTML = badge(kind, label);
  const notes = [];
  if (!st.can_capture) notes.push(`Neither tcpdump nor tshark is installed on ${esc(node)}. Add one from the <a href="#/node/${enc(node)}/wtools">Wireless tools</a> card first.`);
  if (st.process_ended) notes.push(`The capture process has ended but the adapter is still held — click <b>Stop capture</b> to release it and finish the file.`);
  if (!capMonitorRadios().length && st.can_capture) notes.push(`No monitor-capable radio is available on ${esc(node)} right now.`);
  root.querySelector(".cap-notes").innerHTML = notes.map((n) => `<div class="warn-box">${n}</div>`).join("");

  root.querySelector(".cap-stop").hidden = !st.running && !st.process_ended;
  const form = root.querySelector(".cap-form");
  const canStart = st.can_capture && !st.running && !st.process_ended && capMonitorRadios().length;
  form.hidden = !canStart;
  if (canStart) {
    const tsel = root.querySelector("[name=tool]");
    // tshark first/default: it writes pcapng (richer format, recommended for
    // handshake analysis); tcpdump writes the older, limited pcap.
    const label = { tshark: "tshark (pcapng, recommended)", tcpdump: "tcpdump (pcap)" };
    tsel.innerHTML = ["tshark", "tcpdump"].filter((t) => st.tools[t]).map((t) => `<option value="${t}">${label[t]}</option>`).join("");
    const rsel = root.querySelector("[name=radio]");
    const radios = capMonitorRadios();
    rsel.innerHTML = radios.map((r) => `<option value="${esc(r.id)}">${esc(r.usb?.product || r.driver || r.phy)} (${esc(r.primary || r.phy)})</option>`).join("");
    fillCaptureChannels(root);
  }

  const cur = st.capture;
  root.querySelector(".cap-files").innerHTML = `${cur && st.running ? `<div class="info-box">${badge("warning", "Recording")} <span class="mono">${esc(cur.file)}</span> · ${esc(cur.tool)} on ${esc(cur.interface)} · ${cur.hop ? `hopping ${esc({ all: "2.4 + 5 GHz", "2.4": "2.4 GHz", "5": "5 GHz" }[cur.band] || "channels")} (${(cur.hop_channels || []).length} channels)` : `ch ${esc(String(cur.channel))}`} ${st.can_inspect ? `<button type="button" class="btn admin-only" data-auth="${esc(cur.file)}">Auth monitor</button>` : ""}</div>` : ""}
    ${(st.files || []).length ? `<table class="wt-table"><tbody>${st.files.map((f) => `
      <tr>
        <td><span class="mono">${esc(f.name)}</span>${f.kind === "hashes" ? ' <span class="chip">hashcat</span>' : ""}</td>
        <td class="muted">${fmtBytes(f.size)}</td>
        <td class="muted">${esc(new Date(f.mtime * 1000).toLocaleString())}</td>
        <td class="wt-act">${f.kind === "capture" && st.can_inspect ? `<button type="button" class="btn admin-only" data-devices="${esc(f.name)}">Devices</button>` : ""}
          ${f.kind === "capture" && st.can_map ? `<button type="button" class="btn admin-only" data-map="${esc(f.name)}">Map</button>` : ""}
          ${f.kind === "capture" && st.can_inspect ? `<button type="button" class="btn admin-only" data-auth="${esc(f.name)}">Auth</button>` : ""}
          ${f.kind === "capture" && st.can_inspect ? `<button type="button" class="btn admin-only" data-inspect="${esc(f.name)}">Inspect</button>` : ""}
          ${f.kind === "capture" && st.can_analyze ? `<button type="button" class="btn admin-only" data-analyze="${esc(f.name)}" ${cap.busy ? "disabled" : ""}>Analyze</button>` : ""}
          <button type="button" class="btn" data-dl="${esc(f.name)}">Download</button>
          <button type="button" class="btn danger admin-only" data-del="${esc(f.name)}" ${cap.busy ? "disabled" : ""}>Delete</button></td>
      </tr>`).join("")}</tbody></table>` : `<p class="muted">No capture files yet.</p>`}
    ${(st.files || []).some((f) => f.kind === "capture") && !st.can_analyze ? `<p class="muted">Install <b>hcxtools</b> from the <a href="#/node/${enc(node)}/wtools">Wireless tools</a> card to extract handshakes/PMKIDs from a capture into a hashcat-ready file.</p>` : ""}`;
  // The inspector lives in a sibling element and renders itself on open and on
  // each action, so poll-driven re-renders here leave it (and any typing) be.
  pollInterval = st.running ? 3000 : 5000;
}

// ---------------------------------------------------------------- Router (USP)

const rtr = { node: null, status: null, config: null, wifi: null, clients: null, pf: null, firewall: null, backups: null, usage: null, activity: null, blocks: null, speed: null, detailMac: null, detail: null, usageMinutes: 1440, fetched: 0, busy: false };

function routerState(st) {
  if (!st || !st.configured) return ["offline", "Not set up"];
  if (!st.reachable) return ["critical", "Unreachable"];
  return ["good", "Online"];
}

function routerCard(node, st) {
  const [kind, label] = routerState(st);
  const sub = st.configured && st.reachable ? (st.model || "BT/EE Smart Hub") : "USP / TR-369";
  return `<a class="card svc-card" href="#/node/${enc(node)}/router">
    <div class="card-head"><span class="name">Router</span><span class="muted">BT/EE Smart Hub</span></div>
    <div class="svc-card-row">${badge(kind, label)}<span class="muted">${esc(sub)}</span></div>
    <div class="svc-card-foot muted"><span>manage the broadband router</span><span class="go">Manage →</span></div>
  </a>`;
}

function ensureRouterLayout(node) {
  if ($("#rtr-root")?.dataset.node === node) return;
  view.innerHTML = `<div id="rtr-root" data-node="${esc(node)}">
    <section class="panel wide">
      <div class="svc-head"><h2>Router</h2><span class="rtr-status"></span><span class="spacer"></span>
        <div class="svc-actions admin-only"><button type="button" class="btn danger rtr-reboot" hidden>Reboot router…</button></div>
      </div>
      <div class="rtr-confirm"></div>
      <div class="svc-result rtr-result" role="status" aria-live="polite"></div>
      <div class="rtr-notes"></div>
      <div class="rtr-info"></div>
      <details class="rtr-config-box admin-only"><summary>Connection &amp; credentials</summary>
        <p class="muted">The router's admin credentials are held on <span class="mono">${esc(node)}</span> by the root helper (0600, the password is never sent back to the browser). Leave the password blank to keep the stored one. All settings are editable, so the router can be re-pointed if the kit moves.</p>
        <form class="rtr-config" onsubmit="return false">
          <label>Host / IP <input name="host" maxlength="255" autocomplete="off"></label>
          <label>Port <input name="port" type="number" min="1" max="65535"></label>
          <label>WebSocket path <input name="ws_path" maxlength="128" autocomplete="off"></label>
          <label>Username <input name="user" maxlength="64" autocomplete="off"></label>
          <label>Scope <select name="scope"><option value="admin">admin (read/write)</option><option value="open">open (read-mostly)</option></select></label>
          <label>Hub serial <input name="serial" maxlength="64" autocomplete="off" placeholder=":119746:2632003198 (USP form: colons, even if the hub shows +)"></label>
          <label>USP endpoint id <input name="agent_id" maxlength="128" autocomplete="off" placeholder="blank = derive from serial"></label>
          <label>Admin password <input name="password" type="password" maxlength="128" autocomplete="off" placeholder="unchanged"></label>
          <div class="rtr-config-actions"><button type="button" class="btn primary rtr-save">Save connection</button><button type="button" class="btn danger rtr-forget" hidden>Forget router</button></div>
        </form>
      </details>
      <div class="rtr-wifi admin-only"></div>
      <div class="rtr-clients"></div>
      <div class="rtr-schedules admin-only"></div>
      <div class="rtr-speed admin-only"></div>
      <div class="rtr-usage admin-only"></div>
      <div class="rtr-pf admin-only"></div>
      <div class="rtr-firewall admin-only"></div>
      <div class="rtr-backups admin-only"></div>
    </section>
  </div>`;
  Object.assign(rtr, { node, status: null, config: null, wifi: null, clients: null, pf: null, firewall: null, backups: null, usage: null, activity: null, blocks: null, speed: null, detailMac: null, detail: null, usageMinutes: rtr.usageMinutes || 1440, fetched: 0, busy: false });
  const root = $("#rtr-root");
  root.querySelector(".rtr-save").addEventListener("click", () => routerSaveConfig(node));
  root.querySelector(".rtr-forget").addEventListener("click", () => routerForget(node));
  root.querySelector(".rtr-reboot").addEventListener("click", () => routerReboot(node));
  root.querySelector(".rtr-wifi").addEventListener("click", (ev) => routerWifiClick(node, ev));
  root.querySelector(".rtr-pf").addEventListener("click", (ev) => routerPfClick(node, ev));
  root.querySelector(".rtr-clients").addEventListener("click", (ev) => routerClientsClick(node, ev));
  root.querySelector(".rtr-clients").addEventListener("change", (ev) => routerClientsChange(node, ev));
  root.querySelector(".rtr-schedules").addEventListener("click", (ev) => routerSchedulesClick(node, ev));
  root.querySelector(".rtr-speed").addEventListener("click", (ev) => routerSpeedClick(node, ev));
  root.querySelector(".rtr-firewall").addEventListener("click", (ev) => routerFwClick(node, ev));
  root.querySelector(".rtr-backups").addEventListener("click", (ev) => routerBackupsClick(node, ev));
}

function setRtrResult(kind, msg, extra) {
  const el = $("#rtr-root .rtr-result");
  if (!el) return;
  el.className = `svc-result rtr-result ${kind}`;
  el.innerHTML = msg ? `${esc(msg)}${extra ? `<pre class="mono out">${esc(typeof extra === "string" ? extra : JSON.stringify(extra))}</pre>` : ""}` : "";
}

async function renderRouterPage(node) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/node/${enc(node)}">${esc(node)}</a> / Router`);
  ensureRouterLayout(node);
  if (rtr.status && !rtr.busy && Date.now() - rtr.fetched < 8000) return;
  const [st, cfg] = await Promise.all([
    apiGet(`/api/nodes/${enc(node)}/router`),
    apiGet(`/api/nodes/${enc(node)}/router/config`).catch(() => null),
  ]);
  if (rtr.node !== node) return;
  rtr.status = st;
  rtr.config = cfg;
  if (st.configured && st.reachable) {
    const [wifi, clients, pf, firewall, backups, usage] = await Promise.all([
      apiGet(`/api/nodes/${enc(node)}/router/wifi`).catch(() => null),
      apiGet(`/api/nodes/${enc(node)}/router/clients`).catch(() => null),
      apiGet(`/api/nodes/${enc(node)}/router/portmappings`).catch(() => null),
      apiGet(`/api/nodes/${enc(node)}/router/firewall`).catch(() => null),
      apiGet(`/api/nodes/${enc(node)}/router/backups`).catch(() => null),
      apiGet(`/api/nodes/${enc(node)}/router/usage?minutes=${rtr.usageMinutes}`).catch(() => null),
    ]);
    const [activity, blocks, speed] = await Promise.all([
      apiGet(`/api/nodes/${enc(node)}/router/activity?minutes=${rtr.usageMinutes}`).catch(() => null),
      apiGet(`/api/nodes/${enc(node)}/router/blocks`).catch(() => null),
      apiGet(`/api/nodes/${enc(node)}/router/speedtests?limit=20`).catch(() => null),
    ]);
    if (rtr.node !== node) return;
    rtr.wifi = wifi; rtr.clients = clients; rtr.pf = pf;
    rtr.firewall = firewall; rtr.backups = backups; rtr.usage = usage; rtr.activity = activity; rtr.blocks = blocks; rtr.speed = speed;
  } else {
    rtr.wifi = rtr.clients = rtr.pf = rtr.firewall = rtr.backups = rtr.usage = rtr.activity = rtr.blocks = rtr.speed = null;
  }
  rtr.fetched = Date.now();
  renderRouter(node);
  pollInterval = 15000;
}

function renderRouter(node) {
  const root = $("#rtr-root");
  if (!root) return;
  const st = rtr.status || {};
  const [kind, label] = routerState(st);
  root.querySelector(".rtr-status").innerHTML = badge(kind, label);
  root.querySelector(".rtr-reboot").hidden = !(st.configured && st.reachable);
  root.querySelector(".rtr-forget").hidden = !(rtr.config && rtr.config.configured);

  const notes = [];
  if (!st.configured) notes.push(`This router has no credentials yet. Open <b>Connection &amp; credentials</b> below and enter the hub serial, USP endpoint id and admin password.`);
  else if (!st.reachable) notes.push(`Configured, but the router did not answer${st.error ? `: <span class="mono">${esc(st.error)}</span>` : "."} Check it is reachable from ${esc(node)} and that the endpoint id is right.`);
  root.querySelector(".rtr-notes").innerHTML = notes.map((n) => `<div class="warn-box">${n}</div>`).join("");

  // Device info
  root.querySelector(".rtr-info").innerHTML = (st.configured && st.reachable)
    ? `<div class="info-box rtr-devinfo">${[
        ["Model", st.model], ["Firmware", st.software_version], ["Serial", st.serial],
        ["Uptime", st.uptime_s ? fmtDuration(st.uptime_s) : ""],
      ].filter(([, v]) => v).map(([k, v]) => `<span><span class="muted">${k}</span> ${esc(String(v))}</span>`).join("")}</div>`
    : "";

  // Connection form — don't clobber values while the user is editing it.
  const form = root.querySelector(".rtr-config");
  if (rtr.config && !form.contains(document.activeElement)) {
    const c = rtr.config;
    form.host.value = c.host || ""; form.port.value = c.port || 443;
    form.ws_path.value = c.ws_path || "/ws"; form.user.value = c.user || "admin";
    form.scope.value = c.scope || "admin"; form.serial.value = c.serial || "";
    form.agent_id.value = c.agent_id || "";
    form.password.placeholder = c.has_password ? "unchanged" : "required";
  }

  renderRouterWifi(root);
  renderRouterClients(root);
  renderRouterSchedules(root);
  renderRouterSpeed(root);
  renderRouterUsage(root);
  renderRouterPf(root);
  renderRouterFirewall(root);
  renderRouterBackups(root);
}

function renderRouterWifi(root) {
  const w = rtr.wifi;
  if (!w) { root.querySelector(".rtr-wifi").innerHTML = ""; return; }
  const radios = (w.radios || []).map((r) =>
    `<tr><td>${esc(r.name)}</td><td class="muted">${esc(r.band || "")}${r.channel ? ` · ch ${esc(r.channel)}` : ""}</td>
      <td>${badge(r.enabled ? "good" : "offline", r.enabled ? "on" : "off")}</td>
      <td class="wt-act"><button type="button" class="btn" data-radio="${r.index}" data-on="${r.enabled ? 0 : 1}">${r.enabled ? "Turn off" : "Turn on"}</button></td></tr>`).join("");
  const ssids = (w.ssids || []).map((s) =>
    `<tr><td><span class="mono">${esc(s.ssid || "(hidden)")}</span>${s.band ? ` <span class="chip">${esc(s.band)}</span>` : ""}</td>
      <td>${badge(s.enabled ? "good" : "offline", s.enabled ? "on" : "off")}</td>
      <td class="wt-act"><button type="button" class="btn" data-ssid="${s.index}" data-on="${s.enabled ? 0 : 1}">${s.enabled ? "Turn off" : "Turn on"}</button>
        <button type="button" class="btn" data-rename="${s.index}" data-cur="${esc(s.ssid || "")}">Rename</button>
        <button type="button" class="btn" data-pass="${s.index}">Set password</button></td></tr>`).join("");
  root.querySelector(".rtr-wifi").innerHTML = `<h3>Wi-Fi</h3>
    <div class="rtr-confirm-wifi"></div>
    ${radios ? `<table class="wt-table"><thead><tr><th>Radio</th><th></th><th></th><th></th></tr></thead><tbody>${radios}</tbody></table>` : ""}
    ${ssids ? `<table class="wt-table"><thead><tr><th>Network (SSID)</th><th></th><th></th></tr></thead><tbody>${ssids}</tbody></table>` : `<p class="muted">No SSIDs reported.</p>`}`;
}

function renderRouterClients(root) {
  const c = rtr.clients;
  if (!c) { root.querySelector(".rtr-clients").innerHTML = ""; return; }
  const admin = isAdmin();
  const rows = (c.clients || []).map((h) => {
    let act = "";
    if (admin) {
      if (h.blocked) {
        act = `<button type="button" class="btn" data-block="${esc(h.mac)}" data-on="0">Unblock</button>`;
      } else if (h.paused_until) {
        act = `<button type="button" class="btn" data-resume="${esc(h.mac)}">Resume</button>`;
      } else {
        act = `<button type="button" class="btn danger" data-block="${esc(h.mac)}" data-on="1">Block</button>
          <select class="rtr-pause-sel" data-pause="${esc(h.mac)}" title="Pause internet for a while"><option value="">Pause…</option>${RTR_PAUSE_DURATIONS.map(([m, l]) => `<option value="${m}">${l}</option>`).join("")}</select>`;
      }
      act = `<td class="wt-act">${act}</td>`;
    }
    let tag = "";
    if (h.blocked) tag = ` ${badge("critical", "blocked")}`;
    else if (h.paused_until) tag = ` ${badge("warn", `paused to ${fmtClock(h.paused_until)}`)}`;
    else if (h.block_reason === "schedule") tag = ` ${badge("warn", "scheduled")}`;
    const off = h.blocked || h.paused_until || h.block_reason === "schedule";
    return `<tr class="${h.active ? "" : "muted"}${off ? " rtr-blocked" : ""}">
      <td>${esc(h.hostname)}${tag}</td>
      <td class="mono">${esc(h.mac)}</td>
      <td class="mono">${esc(h.ip || "")}</td>
      <td>${badge(h.active ? "good" : "offline", h.active ? "active" : "idle")}</td>
      <td class="muted">${esc(h.interface || "")}</td>${act}</tr>`;
  }).join("");
  const reapply = admin ? `<button type="button" class="btn rtr-reapply" title="Refresh the block rules against each device's current IP (after a DHCP or privacy-address change)">Re-apply blocks</button>` : "";
  root.querySelector(".rtr-clients").innerHTML = `<h3>Connected devices <span class="muted">(${c.count || 0}${c.blocked_count ? `, ${c.blocked_count} blocked` : ""})</span> ${reapply}</h3>
    <div class="rtr-confirm-cl"></div>
    ${rows ? `<table class="wt-table"><thead><tr><th>Name</th><th>MAC</th><th>IP</th><th></th><th>Via</th>${admin ? "<th></th>" : ""}</tr></thead><tbody>${rows}</tbody></table>` : `<p class="muted">No devices reported.</p>`}`;
  const re = root.querySelector(".rtr-reapply");
  if (re) re.addEventListener("click", () => routerReapply(root.dataset.node || rtr.node));
}

function renderRouterSchedules(root) {
  const el = root.querySelector(".rtr-schedules");
  if (!el) return;
  if (!isAdmin() || !rtr.blocks) { el.innerHTML = ""; return; }
  const names = {};
  for (const h of (rtr.clients?.clients || [])) names[h.mac] = h.hostname;
  const scheds = rtr.blocks.schedules || [];
  const rows = scheds.map((s) => `<tr class="${s.enabled ? "" : "muted"}">
      <td>${esc(names[s.mac] || s.mac)}<br><span class="mono muted">${esc(s.mac)}</span></td>
      <td>${esc(fmtDays(s.days))}</td>
      <td class="mono">${fmtMins(s.start_min)}–${fmtMins(s.end_min)}</td>
      <td>${esc(s.label || "")}</td>
      <td>${s.enabled ? badge("good", "on") : badge("offline", "off")}</td>
      <td class="wt-act">
        <button type="button" class="btn" data-sched-enable="${esc(s.id)}" data-on="${s.enabled ? 0 : 1}">${s.enabled ? "Disable" : "Enable"}</button>
        <button type="button" class="btn danger" data-sched-del="${esc(s.id)}">Remove</button>
      </td></tr>`).join("");
  const opts = (rtr.clients?.clients || [])
    .slice().sort((a, b) => (a.hostname || "").localeCompare(b.hostname || ""))
    .map((h) => `<option value="${esc(h.mac)}">${esc(h.hostname || h.mac)}</option>`).join("");
  const dayboxes = RTR_DAYS.map((d, i) => `<label class="rtr-day"><input type="checkbox" name="day" value="${i}"> ${d}</label>`).join("");
  el.innerHTML = `<h3>Access schedules <span class="muted">(recurring internet blocks)</span></h3>
    <p class="muted rtr-sched-hint">The hub re-applies schedules every few minutes, so a window opens and closes on its own — no need to keep this page open.</p>
    ${rows ? `<table class="wt-table rtr-sched-table"><thead><tr><th>Device</th><th>Days</th><th>Window</th><th>Label</th><th></th><th></th></tr></thead><tbody>${rows}</tbody></table>` : `<p class="muted">No schedules yet.</p>`}
    <div class="rtr-confirm-sched"></div>
    <form class="rtr-sched-add" autocomplete="off">
      <label>Device <select name="mac">${opts || "<option value=''>(no devices)</option>"}</select></label>
      <div class="rtr-days">${dayboxes} <span class="muted">(none = every day)</span></div>
      <label>From <input name="start" type="time" value="22:00" required></label>
      <label>To <input name="end" type="time" value="07:00" required></label>
      <label>Label <input name="label" maxlength="60" placeholder="e.g. bedtime"></label>
      <button type="button" class="btn primary rtr-sched-save">Add schedule</button>
    </form>`;
  const save = el.querySelector(".rtr-sched-save");
  if (save) save.addEventListener("click", () => routerScheduleAdd(root.dataset.node || rtr.node));
}

function speedStat(s, unit) {
  if (!s) return "";
  return `<span class="muted">avg</span> ${s.avg}${unit} <span class="muted">(${s.min}–${s.max})</span>`;
}

function renderRouterSpeed(root) {
  const el = root.querySelector(".rtr-speed");
  if (!el) return;
  if (!isAdmin()) { el.innerHTML = ""; return; }
  const sp = rtr.speed, latest = sp?.latest, stats = sp?.stats || {};
  const run = `<button type="button" class="btn primary rtr-speed-run">Run speed test</button>`;
  let body;
  if (!latest) {
    body = `<p class="muted">No speed test run yet. A test downloads ~20 MB and uploads ~8 MB from this Pi to Cloudflare and measures the link — it uses that much of your bandwidth each run.</p>`;
  } else {
    const fail = latest.ok ? "" : ` ${badge("critical", "failed")}`;
    const tiles = `<div class="rtr-speed-tiles">
      <div class="rtr-speed-tile"><span class="rtr-speed-big">${latest.down_mbps ?? "–"}</span><span class="muted">Mbps ↓ down</span></div>
      <div class="rtr-speed-tile"><span class="rtr-speed-big">${latest.up_mbps ?? "–"}</span><span class="muted">Mbps ↑ up</span></div>
      <div class="rtr-speed-tile"><span class="rtr-speed-big">${latest.latency_ms ?? "–"}</span><span class="muted">ms latency${latest.jitter_ms != null ? ` ±${latest.jitter_ms}` : ""}</span></div>
    </div>`;
    const meta = `<p class="muted rtr-speed-meta">Last run ${fmtClock(latest.ts, true)}${latest.server ? ` · via ${esc(latest.server)}` : ""}${fail}</p>`;
    const statline = (stats.down_mbps || stats.up_mbps)
      ? `<p class="rtr-speed-stats muted">Over the last ${(sp.runs || []).filter((r) => r.ok).length} runs — ↓ ${speedStat(stats.down_mbps, "")} · ↑ ${speedStat(stats.up_mbps, "")} Mbps · latency ${speedStat(stats.latency_ms, "")} ms</p>`
      : "";
    const recent = (sp.runs || []).slice(0, 8).map((r) =>
      `<tr class="${r.ok ? "" : "muted"}"><td>${fmtClock(r.ts, true)}</td><td>${r.ok ? r.down_mbps : "–"}</td><td>${r.ok ? r.up_mbps : "–"}</td><td>${r.latency_ms ?? "–"}</td><td class="muted">${esc(r.server || "")}</td></tr>`).join("");
    const table = recent
      ? `<details class="rtr-speed-hist"><summary>History (${(sp.runs || []).length})</summary>
          <table class="wt-table"><thead><tr><th>When</th><th>↓ Mbps</th><th>↑ Mbps</th><th>ms</th><th>PoP</th></tr></thead><tbody>${recent}</tbody></table></details>`
      : "";
    body = `${tiles}${meta}${statline}${table}`;
  }
  el.innerHTML = `<h3>Internet speed ${run}</h3><div class="rtr-speed-body">${body}</div>`;
}

const RTR_USAGE_RANGES = [[60, "1h"], [1440, "24h"], [10080, "7d"], [43200, "30d"]];
const RTR_PAUSE_DURATIONS = [[15, "15 min"], [60, "1 hour"], [180, "3 hours"], [480, "8 hours"]];
const RTR_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function fmtMins(min) {  // minutes-from-midnight -> HH:MM
  return `${String(Math.floor(min / 60)).padStart(2, "0")}:${String(min % 60).padStart(2, "0")}`;
}
function fmtDays(days) {
  if (!days) return "every day";
  const set = days.split(",").filter((d) => d !== "").map(Number);
  if (set.length === 7) return "every day";
  return set.sort((a, b) => a - b).map((d) => RTR_DAYS[d]).join(" ");
}

// --- tiny inline SVG charts (self-contained; no canvas/chartState) ---------
function svgBars(values) {
  const w = 540, h = 96, pad = 18, base = h - 16;
  const max = Math.max(1, ...values);
  const bw = (w - pad * 2) / values.length;
  const bars = values.map((v, i) => {
    const bh = Math.round((base - 6) * (v / max));
    const peak = v === max && v > 0;
    return `<rect x="${(pad + i * bw).toFixed(1)}" y="${base - bh}" width="${Math.max(1, bw - 1.5).toFixed(1)}" height="${bh}" class="svg-bar${peak ? " peak" : ""}"><title>${String(i).padStart(2, "0")}:00 — ${fmtBytes(v)}</title></rect>`;
  }).join("");
  const ax = [0, 6, 12, 18].map((hh) =>
    `<text x="${(pad + hh * bw).toFixed(1)}" y="${h - 2}" class="svg-axis">${hh}:00</text>`).join("");
  return `<svg viewBox="0 0 ${w} ${h}" class="svg-chart" role="img" aria-label="activity by hour">${bars}${ax}</svg>`;
}

function svgLine(series) {
  const rx = series.rx || [], tx = series.tx || [];
  const all = [...rx, ...tx];
  if (!all.length) return `<p class="muted">No throughput samples in this window yet.</p>`;
  const w = 540, h = 130, pad = 26;
  const ts = all.map((p) => p[0]), vs = all.map((p) => p[1]);
  const t0 = Math.min(...ts), t1 = Math.max(...ts), vmax = Math.max(1, ...vs);
  const X = (t) => pad + (w - pad * 2) * ((t - t0) / ((t1 - t0) || 1));
  const Y = (v) => (h - 18) - (h - 34) * (v / vmax);
  const poly = (pts, cls) => pts.length ? `<polyline class="${cls}" points="${pts.map((p) => `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join(" ")}"/>` : "";
  const span = Math.round((t1 - t0) / 60);
  return `<svg viewBox="0 0 ${w} ${h}" class="svg-chart" role="img" aria-label="throughput over time">
    ${poly(rx, "svg-rx")}${poly(tx, "svg-tx")}
    <text x="${pad}" y="12" class="svg-axis">${fmtBytes(vmax)}/s peak</text>
    <text x="${w - pad}" y="${h - 2}" class="svg-axis" text-anchor="end">now</text>
    <text x="${pad}" y="${h - 2}" class="svg-axis">−${span < 90 ? span + "m" : Math.round(span / 60) + "h"}</text>
  </svg>`;
}

function renderRouterUsage(root) {
  const u = rtr.usage, act = rtr.activity;
  const el = root.querySelector(".rtr-usage");
  if (!el) return;
  const ranges = RTR_USAGE_RANGES.map(([m, l]) =>
    `<button type="button" class="btn ${rtr.usageMinutes === m ? "on" : ""}" data-usage-range="${m}">${l}</button>`).join("");
  if (!u) {
    el.innerHTML = `<h3>Data usage <span class="rtr-usage-ranges">${ranges}</span></h3><p class="muted">No usage recorded yet — the hub samples the router every few minutes, so totals appear once a couple of polls have run.</p>`;
    el.querySelectorAll("button[data-usage-range]").forEach((b) =>
      b.addEventListener("click", () => routerUsageRange(root.dataset.node || rtr.node, Number(b.dataset.usageRange))));
    return;
  }
  const net = u.network || { rx: 0, tx: 0 };
  const rows = (u.clients || []).filter((c) => c.total > 0).map((c) =>
    `<tr class="rtr-use-row ${c.mac === rtr.detailMac ? "sel" : ""}" data-usemac="${esc(c.mac)}">
      <td>${esc(c.name || "(unknown)")}</td><td class="mono">${esc(c.mac)}</td>
      <td>${fmtBytes(c.rx)}</td><td>${fmtBytes(c.tx)}</td><td><b>${fmtBytes(c.total)}</b></td></tr>`).join("");
  // Activity-by-hour + overnight ranking from the activity endpoint.
  const hourly = act?.hourly || [];
  const hasHourly = hourly.some((v) => v > 0);
  const overnight = (act?.daynight || []).filter((c) => c.night > 0).slice(0, 5);
  const overRows = overnight.map((c) =>
    `<li>${esc(c.name || c.mac)} <span class="muted">${fmtBytes(c.night)}</span></li>`).join("");
  const detail = rtr.detailMac
    ? `<div class="rtr-use-detail"><div class="rtr-use-detail-head"><b>${esc((u.clients.find((c) => c.mac === rtr.detailMac) || {}).name || rtr.detailMac)}</b> throughput <span class="svg-key"><i class="svg-rx"></i> down <i class="svg-tx"></i> up</span> <button type="button" class="btn rtr-use-close">Close</button></div>${rtr.detail ? svgLine(rtr.detail.series || {}) : `<p class="muted">Loading…</p>`}</div>`
    : "";
  el.innerHTML = `<h3>Data usage <span class="rtr-usage-ranges">${ranges}</span></h3>
    <div class="info-box rtr-usage-net">
      <span><span class="muted">Whole network</span> <b>${fmtBytes(net.rx + net.tx)}</b></span>
      <span><span class="muted">↓ download</span> ${fmtBytes(net.rx)}</span>
      <span><span class="muted">↑ upload</span> ${fmtBytes(net.tx)}</span>
    </div>
    ${hasHourly ? `<div class="rtr-activity"><h4>Activity by hour <span class="muted">(local time)</span></h4>${svgBars(hourly)}</div>` : ""}
    ${rows ? `<table class="wt-table rtr-use-table"><thead><tr><th>Device</th><th>MAC</th><th>↓ Download</th><th>↑ Upload</th><th>Total</th></tr></thead><tbody>${rows}</tbody></table>
      <p class="muted rtr-use-hint">Click a device for its throughput over time.</p>` : `<p class="muted">No traffic in this window.</p>`}
    ${detail}
    ${overRows ? `<div class="rtr-overnight"><h4>Overnight top users <span class="muted">(23:00–07:00)</span></h4><ol class="rtr-overnight-list">${overRows}</ol></div>` : ""}`;
  el.querySelectorAll("button[data-usage-range]").forEach((b) =>
    b.addEventListener("click", () => routerUsageRange(root.dataset.node || rtr.node, Number(b.dataset.usageRange))));
  el.querySelectorAll("tr[data-usemac]").forEach((r) =>
    r.addEventListener("click", () => routerUsageDetail(root.dataset.node || rtr.node, r.dataset.usemac)));
  const close = el.querySelector(".rtr-use-close");
  if (close) close.addEventListener("click", () => { rtr.detailMac = null; rtr.detail = null; renderRouterUsage(root); });
}

async function routerUsageRange(node, minutes) {
  rtr.usageMinutes = minutes;
  const root = $("#rtr-root");
  rtr.usage = null; rtr.activity = null; rtr.detailMac = null; rtr.detail = null;
  renderRouterUsage(root);  // show the empty state immediately
  try {
    const [usage, activity] = await Promise.all([
      apiGet(`/api/nodes/${enc(node)}/router/usage?minutes=${minutes}`),
      apiGet(`/api/nodes/${enc(node)}/router/activity?minutes=${minutes}`).catch(() => null),
    ]);
    rtr.usage = usage; rtr.activity = activity;
  } catch { rtr.usage = null; }
  if (rtr.node === node) renderRouterUsage(root);
}

async function routerUsageDetail(node, mac) {
  if (rtr.detailMac === mac) { rtr.detailMac = null; rtr.detail = null; renderRouterUsage($("#rtr-root")); return; }
  rtr.detailMac = mac; rtr.detail = null;
  const root = $("#rtr-root");
  renderRouterUsage(root);  // shows "Loading…"
  try {
    rtr.detail = await apiGet(`/api/nodes/${enc(node)}/router/usage/${enc(mac)}?minutes=${rtr.usageMinutes}`);
  } catch { rtr.detail = null; }
  if (rtr.node === node && rtr.detailMac === mac) renderRouterUsage(root);
}

function renderRouterPf(root) {
  const p = rtr.pf;
  if (!p) { root.querySelector(".rtr-pf").innerHTML = ""; return; }
  const rows = (p.portmappings || []).map((m) =>
    `<tr><td>${esc(m.external_port)}</td><td>${esc(m.internal_client)}:${esc(m.internal_port)}</td>
      <td>${esc(m.protocol)}</td><td class="muted">${esc(m.description || "")}</td>
      <td>${badge(m.enabled ? "good" : "offline", m.enabled ? "on" : "off")}</td>
      <td class="wt-act"><button type="button" class="btn danger" data-pfdel="${m.index}">Remove</button></td></tr>`).join("");
  root.querySelector(".rtr-pf").innerHTML = `<h3>Port forwarding</h3>
    <div class="rtr-confirm-pf"></div>
    ${rows ? `<table class="wt-table"><thead><tr><th>External</th><th>→ Internal</th><th>Proto</th><th>Description</th><th></th><th></th></tr></thead><tbody>${rows}</tbody></table>` : `<p class="muted">No port forwards.</p>`}
    <form class="rtr-pf-add" onsubmit="return false">
      <label>External port <input name="ext" type="number" min="1" max="65535"></label>
      <label>Internal IP <input name="ip" maxlength="15" placeholder="192.168.1.x"></label>
      <label>Internal port <input name="iport" type="number" min="1" max="65535"></label>
      <label>Protocol <select name="proto"><option>TCP</option><option>UDP</option></select></label>
      <label>Description <input name="desc" maxlength="64"></label>
      <button type="button" class="btn rtr-pf-save">Add forward</button>
    </form>`;
  root.querySelector(".rtr-pf-save").addEventListener("click", () => routerPfAdd(root.dataset.node || rtr.node));
}

const RTR_RULE_KIND = { access: ["warning", "block"], custom: ["good", "custom"], system: ["offline", "system"] };
const IP_PROTO = { 1: "ICMP", 2: "IGMP", 6: "TCP", 17: "UDP", 41: "IPv6", 47: "GRE", 50: "ESP", 51: "AH", 58: "ICMPv6", 132: "SCTP", 255: "any" };
function fwProto(p) {
  if (p === "" || p == null || p === "-1" || p === "0" || Number(p) === 255) return "any";
  return IP_PROTO[Number(p)] || `proto ${p}`;
}
function fwPort(p) { return (p === "" || p == null || p === "-1" || p === "0") ? "" : `:${p}`; }
function fwMatch(r) {
  const left = [r.src_iface_name || r.SourceInterface, r.SourceIP].filter(Boolean).join(" ");
  const right = [r.dst_iface_name || r.DestInterface, r.DestIP, fwPort(r.DestPort)].filter(Boolean).join(" ");
  if (!left && !right) return "any";
  return `${left || "*"} → ${right || "*"}`;
}

function renderRouterFirewall(root) {
  const fw = rtr.firewall;
  if (!fw) { root.querySelector(".rtr-firewall").innerHTML = ""; return; }
  const sec = fw.security || {};
  const secBtn = (key, label, on) =>
    `<label class="rtr-sec"><span>${label}</span> ${badge(on ? "good" : "offline", on ? "on" : "off")}
      <button type="button" class="btn" data-sec="${key}" data-on="${on ? 0 : 1}">${on ? "Turn off" : "Turn on"}</button></label>`;
  const rulesFor = (ch) => (ch.rules || []).map((r) => {
    const [bk, bl] = RTR_RULE_KIND[r.kind] || RTR_RULE_KIND.system;
    const sys = r.kind === "system";
    return `<tr class="${sys ? "muted" : ""}">
      <td>${esc(r.idx)}</td>
      <td>${esc(r.Target || "")}</td>
      <td class="muted">${esc(fwProto(r.Protocol))}</td>
      <td class="mono rtr-fw-where">${esc(fwMatch(r))}</td>
      <td>${esc(r.Description || "")} ${badge(bk, bl)}</td>
      <td>${badge(r.Enable === "1" || r.Enable === 1 ? "good" : "offline", (r.Enable === "1" || r.Enable === 1) ? "on" : "off")}</td>
      <td class="wt-act">
        <button type="button" class="btn" data-fwtoggle="${ch.idx}:${r.idx}" data-on="${(r.Enable === "1" || r.Enable === 1) ? 0 : 1}" data-sys="${sys ? 1 : 0}">${(r.Enable === "1" || r.Enable === 1) ? "Disable" : "Enable"}</button>
        <button type="button" class="btn danger" data-fwdel="${ch.idx}:${r.idx}" data-sys="${sys ? 1 : 0}" data-desc="${esc(r.Description || r.Target || "")}">Remove</button>
      </td></tr>`;
  }).join("");
  const chains = (fw.chains || []).map((ch) =>
    `<div class="rtr-fw-chain"><h4>Chain ${ch.idx}${ch.creator ? ` <span class="muted">(${esc(ch.creator)})</span>` : ""}</h4>
      <table class="wt-table"><thead><tr><th>#</th><th>Target</th><th>Proto</th><th>Match</th><th>Description</th><th></th><th></th></tr></thead>
      <tbody>${rulesFor(ch) || `<tr><td colspan="7" class="muted">No rules.</td></tr>`}</tbody></table></div>`).join("");
  root.querySelector(".rtr-firewall").innerHTML = `<h3>Firewall</h3>
    <div class="rtr-confirm-fw"></div>
    <div class="rtr-fw-security info-box">${secBtn("synflood", "SYN-flood protection", !!sec.synflood)}${secBtn("portclamping", "Port clamping", !!sec.portclamping)}</div>
    ${chains}
    <form class="rtr-fw-add" onsubmit="return false">
      <h4>Add a rule</h4>
      <label>Chain <input name="chain" type="number" min="1" max="64" value="${(fw.chains && fw.chains[0]) ? fw.chains[0].idx : 1}"></label>
      <label>Action <select name="target"><option>Drop</option><option>Accept</option><option>Reject</option></select></label>
      <label>Protocol <select name="proto"><option value="">any</option><option value="6">TCP</option><option value="17">UDP</option><option value="1">ICMP</option></select></label>
      <label>Source IP <input name="srcip" maxlength="45" placeholder="optional"></label>
      <label>Dest IP <input name="dstip" maxlength="45" placeholder="optional"></label>
      <label>Dest port <input name="dport" maxlength="11" placeholder="optional"></label>
      <label>Description <input name="desc" maxlength="50" placeholder="what this rule is for"></label>
      <button type="button" class="btn rtr-fw-add-save">Add rule</button>
    </form>`;
  root.querySelector(".rtr-fw-add-save").addEventListener("click", () => routerFwRuleAdd(root.dataset.node || rtr.node));
}

function renderRouterBackups(root) {
  const b = rtr.backups;
  if (!b) { root.querySelector(".rtr-backups").innerHTML = ""; return; }
  const rows = (b.backups || []).map((s) =>
    `<tr><td class="mono">${esc(s.file)}</td><td>${esc(s.created || "")}</td>
      <td class="muted">${esc(s.firmware || "")}</td><td>${esc(s.param_count || 0)} params</td>
      <td>${fmtBytes(s.size || 0)}</td>
      <td class="wt-act"><button type="button" class="btn" data-restore="${esc(s.file)}">Restore firewall…</button></td></tr>`).join("");
  root.querySelector(".rtr-backups").innerHTML = `<h3>Configuration snapshots</h3>
    <div class="rtr-confirm-bk"></div>
    <p class="muted">A snapshot is a complete, root-only record of the hub's configuration (kept on ${esc(rtr.node)}, never sent to the browser). Restore puts the firewall back to a snapshot — it previews the exact changes first.</p>
    <div class="rtr-bk-plan"></div>
    <button type="button" class="btn rtr-bk-create">Create snapshot now</button>
    ${rows ? `<table class="wt-table"><thead><tr><th>File</th><th>Created</th><th>Firmware</th><th>Size</th><th></th><th></th></tr></thead><tbody>${rows}</tbody></table>` : `<p class="muted">No snapshots yet.</p>`}`;
  root.querySelector(".rtr-bk-create").addEventListener("click", () => routerBackupCreate(root.dataset.node || rtr.node));
}

// -- actions ---------------------------------------------------------------
async function routerSaveConfig(node) {
  const f = $("#rtr-root .rtr-config");
  const body = {
    host: f.host.value.trim(), port: Number(f.port.value) || 443,
    ws_path: f.ws_path.value.trim() || "/ws", user: f.user.value.trim() || "admin",
    scope: f.scope.value, serial: f.serial.value.trim(),
    agent_id: f.agent_id.value.trim(), password: f.password.value,
  };
  if (!body.serial) { setRtrResult("warning", "Enter the hub serial."); return; }
  setRtrResult("pending", "Saving the router connection…");
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/router/config`, body);
    f.password.value = "";
    setRtrResult("good", "Saved. Checking the router…");
    rtr.fetched = 0; await renderRouterPage(node);
  } catch (err) { setRtrResult("critical", err.message, err.detail?.output); }
}

function routerForget(node) {
  askConfirm($("#rtr-root .rtr-confirm"), {
    title: "Forget this router?",
    body: "The stored credentials (including the admin password) are deleted from this node.",
    action: "Forget router", danger: true,
  }, async () => {
    try {
      await apiSend("POST", `/api/nodes/${enc(node)}/router/config/clear`);
      setRtrResult("good", "Router forgotten.");
      rtr.fetched = 0; await renderRouterPage(node);
    } catch (err) { setRtrResult("critical", err.message); }
  });
}

function routerReboot(node) {
  askConfirm($("#rtr-root .rtr-confirm"), {
    title: "Reboot the router?",
    body: "Everyone's internet and Wi-Fi drops for a minute or two while it restarts.",
    action: "Reboot router", danger: true,
  }, () => routerDo(node, "/router/reboot", null, "Asking the router to reboot…"));
}

async function routerDo(node, path, body, pending) {
  rtr.busy = true;
  setRtrResult("pending", pending || "Working…");
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}${path}`, body);
    setRtrResult("good", "Done.");
    rtr.busy = false; rtr.fetched = 0; await renderRouterPage(node);
  } catch (err) {
    rtr.busy = false;
    setRtrResult("critical", err.message, err.detail?.output);
  }
}

function routerWifiClick(node, ev) {
  const radio = ev.target.closest("button[data-radio]");
  if (radio) { routerDo(node, "/router/radio", { index: Number(radio.dataset.radio), enabled: radio.dataset.on === "1" }, "Changing the radio…"); return; }
  const ssid = ev.target.closest("button[data-ssid]");
  if (ssid) { routerDo(node, "/router/ssid", { index: Number(ssid.dataset.ssid), enabled: ssid.dataset.on === "1" }, "Changing the SSID…"); return; }
  const rn = ev.target.closest("button[data-rename]");
  if (rn) {
    const name = prompt("New network name (SSID):", rn.dataset.cur || "");
    if (name && name.trim()) routerDo(node, "/router/ssid-name", { index: Number(rn.dataset.rename), name: name.trim() }, "Renaming the network…");
    return;
  }
  const pass = ev.target.closest("button[data-pass]");
  if (pass) {
    const p = prompt("New Wi-Fi password (8–63 characters):", "");
    if (p) {
      if (p.length < 8 || p.length > 63) { setRtrResult("warning", "Password must be 8–63 characters."); return; }
      routerDo(node, "/router/passphrase", { index: Number(pass.dataset.pass), passphrase: p }, "Setting the Wi-Fi password…");
    }
  }
}

function routerPfClick(node, ev) {
  const del = ev.target.closest("button[data-pfdel]");
  if (!del) return;
  askConfirm($("#rtr-root .rtr-confirm-pf") || $("#rtr-root .rtr-confirm"), {
    title: "Remove this port forward?",
    body: "Inbound traffic on that external port will no longer be forwarded.",
    action: "Remove forward", danger: true,
  }, () => routerDo(node, "/router/portmapping/delete", { index: Number(del.dataset.pfdel) }, "Removing the port forward…"));
}

function routerPfAdd(node) {
  const f = $("#rtr-root .rtr-pf-add");
  const body = {
    external_port: Number(f.ext.value), internal_ip: f.ip.value.trim(),
    internal_port: Number(f.iport.value), protocol: f.proto.value,
    description: f.desc.value.trim(),
  };
  if (!body.external_port || !body.internal_ip || !body.internal_port) {
    setRtrResult("warning", "External port, internal IP and internal port are required."); return;
  }
  routerDo(node, "/router/portmapping", body, "Adding the port forward…");
}

// -- blocking, pauses & schedules ------------------------------------------
function routerClientsClick(node, ev) {
  const resume = ev.target.closest("button[data-resume]");
  if (resume) {
    routerDo(node, "/router/unblock", { mac: resume.dataset.resume }, "Resuming internet…");
    return;
  }
  const b = ev.target.closest("button[data-block]");
  if (!b) return;
  const mac = b.dataset.block;
  if (b.dataset.on === "1") {
    askConfirm($("#rtr-root .rtr-confirm-cl"), {
      title: "Block this device's internet?",
      body: `<span class="mono">${esc(mac)}</span> will be dropped at the router (LAN→WAN) on its current IPv4 and IPv6 addresses, and its IPv4 pinned so the block holds across DHCP renewals. It can still reach the local network.`,
      action: "Block device", danger: true,
    }, () => routerDo(node, "/router/block", { mac }, "Blocking the device…"));
  } else {
    routerDo(node, "/router/unblock", { mac }, "Unblocking the device…");
  }
}

function routerClientsChange(node, ev) {
  const sel = ev.target.closest("select[data-pause]");
  if (!sel || !sel.value) return;
  const mac = sel.dataset.pause, minutes = Number(sel.value);
  sel.value = "";  // reset the picker
  routerDo(node, "/router/pause", { mac, minutes }, "Pausing internet…");
}

function routerReapply(node) {
  routerDo(node, "/router/reconcile", null, "Re-applying device blocks…");
}

function routerSchedulesClick(node, ev) {
  const en = ev.target.closest("button[data-sched-enable]");
  if (en) {
    routerDo(node, "/router/schedule/enable", { id: en.dataset.schedEnable, enabled: en.dataset.on === "1" }, "Updating the schedule…");
    return;
  }
  const del = ev.target.closest("button[data-sched-del]");
  if (del) {
    askConfirm($("#rtr-root .rtr-confirm-sched"), {
      title: "Remove this access schedule?",
      body: "The recurring block is deleted. If the window is active now, the device's internet is restored at the next re-apply.",
      action: "Remove schedule", danger: true,
    }, () => routerDo(node, "/router/schedule/delete", { id: del.dataset.schedDel }, "Removing the schedule…"));
  }
}

function routerSpeedClick(node, ev) {
  if (!ev.target.closest(".rtr-speed-run")) return;
  routerDo(node, "/router/speedtest", {}, "Running the speed test — this takes up to a minute and uses some bandwidth…");
}

function routerScheduleAdd(node) {
  const form = $("#rtr-root .rtr-sched-add");
  if (!form) return;
  const mac = form.mac.value;
  if (!mac) { setRtrResult("critical", "Pick a device for the schedule."); return; }
  const days = [...form.querySelectorAll("input[name=day]:checked")].map((c) => c.value).join(",");
  const start = form.start.value, end = form.end.value;
  if (!start || !end || start === end) { setRtrResult("critical", "Set a start and end time that differ."); return; }
  routerDo(node, "/router/schedule", { mac, days, start, end, label: form.label.value || "" }, "Adding the schedule…");
}

// -- firewall --------------------------------------------------------------
function routerFwClick(node, ev) {
  const sec = ev.target.closest("button[data-sec]");
  if (sec) {
    routerDo(node, "/router/firewall/security", { [sec.dataset.sec]: sec.dataset.on === "1" }, "Changing firewall protection…");
    return;
  }
  const tog = ev.target.closest("button[data-fwtoggle]");
  if (tog) {
    const [chain, index] = tog.dataset.fwtoggle.split(":").map(Number);
    const body = { chain, index, params: { Enable: tog.dataset.on === "1" ? "1" : "0" } };
    const act = () => routerDo(node, "/router/firewall/rule/set", body, "Updating the rule…");
    if (tog.dataset.sys === "1") {
      askConfirm($("#rtr-root .rtr-confirm-fw"), {
        title: "Change a system firewall rule?",
        body: "This is a hub default / UPnP rule, not one pimon created. Changing it can affect connectivity.",
        action: "Change it", danger: true,
      }, act);
    } else { act(); }
    return;
  }
  const del = ev.target.closest("button[data-fwdel]");
  if (del) {
    const [chain, index] = del.dataset.fwdel.split(":").map(Number);
    askConfirm($("#rtr-root .rtr-confirm-fw"), {
      title: del.dataset.sys === "1" ? "Delete a system firewall rule?" : "Delete this firewall rule?",
      body: (del.dataset.sys === "1" ? "This is a hub default / UPnP rule, not one pimon created. Removing it can break connectivity. " : "") + `Rule: ${del.dataset.desc || "(no description)"}.`,
      action: "Delete rule", danger: true,
    }, () => routerDo(node, "/router/firewall/rule/delete", { chain, index }, "Deleting the rule…"));
  }
}

function routerFwRuleAdd(node) {
  const f = $("#rtr-root .rtr-fw-add");
  const params = {};
  if (f.proto.value) params.Protocol = f.proto.value;
  if (f.srcip.value.trim()) params.SourceIP = f.srcip.value.trim();
  if (f.dstip.value.trim()) params.DestIP = f.dstip.value.trim();
  if (f.dport.value.trim()) params.DestPort = f.dport.value.trim();
  if (f.desc.value.trim()) params.Description = f.desc.value.trim();
  params.Target = f.target.value;
  params.Enable = "1";
  routerDo(node, "/router/firewall/rule", { chain: Number(f.chain.value) || 1, params }, "Adding the firewall rule…");
}

// -- backups ---------------------------------------------------------------
function routerBackupCreate(node) {
  routerDo(node, "/router/backups", null, "Snapshotting the router configuration…");
}

async function routerBackupsClick(node, ev) {
  const btn = ev.target.closest("button[data-restore]");
  if (!btn) return;
  const file = btn.dataset.restore;
  const plan = $("#rtr-root .rtr-bk-plan");
  plan.innerHTML = `<p class="muted">Previewing the restore…</p>`;
  try {
    const res = await apiSend("POST", `/api/nodes/${enc(node)}/router/backups/restore-firewall`, { file, apply: false });
    routerRenderRestorePlan(node, file, res);
  } catch (err) { plan.innerHTML = ""; setRtrResult("critical", err.message, err.detail?.output); }
}

function routerRenderRestorePlan(node, file, res) {
  const plan = $("#rtr-root .rtr-bk-plan");
  const describe = (s) => {
    if (s.kind === "security") return `Set ${esc(s.name)} ${s.to ? "on" : "off"}`;
    if (s.kind === "set_enable") return `Rule ${s.chain}#${s.idx} → ${s.to === "1" ? "enabled" : "disabled"} <span class="muted">${esc(s.desc || "")}</span>`;
    if (s.kind === "delete") return `Delete rule ${s.chain}#${s.idx} <span class="muted">${esc(s.desc || "")}</span>`;
    if (s.kind === "add") return `Add rule to chain ${s.chain} <span class="muted">${esc(s.desc || "")}</span>`;
    return esc(s.kind);
  };
  const steps = (res.plan || []).map((s) => `<li>${describe(s)}</li>`).join("");
  const warns = (res.warnings || []).map((w) => `<li class="warn">${esc(w)}</li>`).join("");
  plan.innerHTML = `<div class="info-box">
    <b>Restore firewall from ${esc(file)}</b>
    ${res.changes ? `<p>${res.changes} change${res.changes === 1 ? "" : "s"}:</p><ul class="rtr-plan-list">${steps}</ul>` : `<p class="muted">No changes — the live firewall already matches this snapshot.</p>`}
    ${warns ? `<p>Reported (not applied):</p><ul class="rtr-plan-list">${warns}</ul>` : ""}
    ${res.changes ? `<button type="button" class="btn danger rtr-bk-apply">Apply these ${res.changes} change${res.changes === 1 ? "" : "s"}</button>` : ""}
    <button type="button" class="btn rtr-bk-cancel">Close</button>
  </div>`;
  plan.querySelector(".rtr-bk-cancel").addEventListener("click", () => { plan.innerHTML = ""; });
  const apply = plan.querySelector(".rtr-bk-apply");
  if (apply) apply.addEventListener("click", () => {
    askConfirm($("#rtr-root .rtr-confirm-bk"), {
      title: "Apply the firewall restore?",
      body: `This changes the live firewall on ${esc(node)} to match ${esc(file)}. System rules are only toggled, never recreated.`,
      action: "Apply restore", danger: true,
    }, async () => {
      plan.innerHTML = "";
      await routerDo(node, "/router/backups/restore-firewall", { file, apply: true }, "Applying the firewall restore…");
    });
  });
}

// ---------------------------------------------------------------- catalogue

// Software that can be installed on any Pi in the fleet. Items ship with pimon
// (src/pimon/catalogue/items); each Pi runs its own copy, matched by revision.
const ctg = { items: [], nodes: [], status: new Map(), fetched: 0, seq: 0, form: null, shown: null };
const CTG_REFRESH_MS = 9000;
const CTG_STATE = {
  installed: ["good", "Installed"], installing: ["warning", "Installing"],
  removing: ["warning", "Removing"], failed: ["critical", "Failed"],
};

async function loadCatalogue(force = false) {
  if (!force && Date.now() - ctg.fetched < CTG_REFRESH_MS) return true;
  const seq = ++ctg.seq;
  const [cat, fleet] = await Promise.all([api("/api/catalogue"), api("/api/nodes")]);
  // Status has install logs and settings in it: admins only.
  const nodes = fleet.nodes.filter((n) => n.control);
  const status = new Map(isAdmin() ? await Promise.all(nodes.map(async (n) => {
    if (!n.online) return [n.name, { problem: "offline" }];
    try { return [n.name, await apiGet(`/api/nodes/${enc(n.name)}/catalogue`)]; } catch (err) {
      return [n.name, { problem: err.status === 404 ? "needs a pimon update" : err.message }];
    }
  })) : []);
  if (seq !== ctg.seq) return false; // a newer refresh is on its way
  Object.assign(ctg, { items: cat.items, nodes, status, fetched: Date.now() });
  return true;
}

function ctgRunning() { return [...ctg.status.values()].some((s) => s.running); }

// Why this item can't be installed on this Pi right now, or "".
function ctgBlocked(item, name) {
  const st = ctg.status.get(name);
  if (!st) return "no status";
  if (st.problem) return st.problem;
  if (st.available[item.id] !== item.revision) return "needs a pimon update";
  return st.running ? "busy with another job" : "";
}

function ctgStateBadge(e) {
  const down = (e.units || []).filter((u) => u.state !== "active");
  if (e.state === "installed" && down.length) return badge("serious", "Service down");
  return badge(...(CTG_STATE[e.state] || ["offline", e.state]));
}

async function renderCataloguePage() {
  setCrumbs(`<a href="#/">Fleet</a> / catalogue`);
  if (!await loadCatalogue() || current.kind !== "catalogue") return;
  pollInterval = ctgRunning() ? 3000 : 5000;
  const cats = [...new Set(ctg.items.map((i) => i.category))].sort();
  const card = (i) => {
    const on = [...ctg.status].filter(([, s]) => s.installed?.[i.id]);
    return `<a class="card" href="#/catalogue/${enc(i.id)}">
      <div class="card-head"><span class="name">${esc(i.name)}</span><span class="muted">${esc(i.version)}</span></div>
      <div class="ctg-summary muted">${esc(i.summary)}</div>
      <div class="badges">${on.map(([n, s]) => `<span class="ctg-on"><span class="muted">${esc(n)}</span> ${ctgStateBadge(s.installed[i.id])}</span>`).join("")
        || (isAdmin() ? `<span class="muted">Not installed on any Pi</span>` : "")}</div>
    </a>`;
  };
  const html = `<div class="svc-head"><h2>Catalogue</h2><span class="muted">software to install on any Pi in the fleet</span></div>
    ${ctg.items.length ? cats.map((c) => `<h3 class="fleet-group">${esc(c)}</h3>
      <div class="grid">${ctg.items.filter((i) => i.category === c).map(card).join("")}</div>`).join("")
      : `<div class="panel empty">The catalogue is empty. Items live in <span class="mono">src/pimon/catalogue/items</span>; its README says how to add one.</div>`}`;
  if (ctg.shown !== html || !view.innerHTML) { ctg.shown = html; view.innerHTML = html; }
}

// -------- one item

function ctgField(o) {
  const hint = [o.help, o.required || o.type === "bool" ? "" : "optional"].filter(Boolean).join(" · ");
  const attrs = `data-key="${esc(o.key)}" data-type="${o.type}"`;
  const label = `<span>${esc(o.label)}</span>`;
  const help = hint ? `<span class="muted hint">${esc(hint)}</span>` : "";
  if (o.type === "bool") return `<label class="wf-inline"><input type="checkbox" ${attrs} ${o.default ? "checked" : ""}> ${label} ${help}</label>`;
  if (o.type === "choice") {
    const choices = o.default == null ? ["", ...o.choices] : o.choices;
    return `<label>${label}<select ${attrs}>${choices.map((c) => wfOpt(c, c || "Choose…", o.default ?? "")).join("")}</select>${help}</label>`;
  }
  if (o.type === "secret") return `<label>${label}<span class="ctg-secret"><input type="password" ${attrs} autocomplete="new-password"><button type="button" class="btn small ctg-gen">Generate</button></span>${help}</label>`;
  const num = o.type === "int" ? `type="number" ${o.min == null ? "" : `min="${o.min}"`} ${o.max == null ? "" : `max="${o.max}"`}` : `type="text"`;
  return `<label>${label}<input ${num} ${attrs} value="${esc(o.default ?? "")}" autocomplete="off">${help}</label>`;
}

function ctgPassword() {
  const abc = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
  let out = "";
  while (out.length < 24) {
    const [b] = crypto.getRandomValues(new Uint8Array(1));
    if (b < 256 - (256 % abc.length)) out += abc[b % abc.length]; // no modulo bias
  }
  return out;
}

function ensureItemLayout(item) {
  if ($("#ctg-root")?.dataset.item === item.id) return;
  const ports = item.ports.map((p) => `${p.port ? `${p.port}/` : ""}${p.proto}${p.label ? ` (${p.label})` : ""}`).join(", ");
  const open = item.ports.filter((p) => !p.from_option).map((p) => p.port).join(", ");
  const facts = [["Packages", item.packages.join(", ")], ["Services", item.units.join(", ")], ["Ports", ports]].filter(([, v]) => v);
  const secrets = item.options.some((o) => o.type === "secret");
  view.innerHTML = `<div id="ctg-root" data-item="${esc(item.id)}">
    <section class="panel wide">
      <div class="svc-head"><h2>${esc(item.name)}</h2><span class="muted">${esc(item.version)} · ${esc(item.category)}</span></div>
      <p class="ctg-desc">${esc(item.description || item.summary)}</p>
      ${facts.length ? kv(facts.map(([k, v]) => [k, esc(v)])) : ""}
    </section>
    <div class="svc-result ctg-result" role="status" aria-live="polite"></div>
    <div class="ctg-confirm"></div>
    <section class="panel wide admin-only">
      <h3>On your Pis</h3>
      <div class="ctg-nodes"></div>
    </section>
    <section class="panel wide admin-only">
      <h3>Install</h3>
      <form class="ctg-form" autocomplete="off">
        <div class="wf-fields">
          <label><span>Pi</span><select class="ctg-node"></select></label>
          ${item.options.map(ctgField).join("")}
          ${open ? `<label><span>Allow from</span><input type="text" class="ctg-from" placeholder="192.168.1.0/24" autocomplete="off"><span class="muted hint">address or network let through the Pi's firewall to port ${esc(open)}; blank keeps it closed</span></label>` : ""}
        </div>
        ${secrets ? `<p class="muted">Save any password before installing: pimon doesn't keep it, and it can't be shown again.</p>` : ""}
        <button type="submit" class="btn primary ctg-go">Install…</button>
      </form>
    </section>
    <section class="panel wide ctg-job-panel" hidden><h3>Latest job</h3><div class="ctg-job"></div></section>
    ${item.id === "kiwix" ? `<section class="panel wide" id="kz"></section>` : ""}
  </div>`;
  const root = $("#ctg-root");
  root.querySelectorAll(".ctg-gen").forEach((b) => b.addEventListener("click", () => {
    const input = b.parentElement.querySelector("input");
    input.type = "text"; // shown, so it can be copied
    input.value = ctgPassword();
    input.select();
  }));
  root.querySelector(".ctg-node").addEventListener("change", () => updateItemForm(item));
  root.querySelector(".ctg-form").addEventListener("submit", (ev) => { ev.preventDefault(); confirmInstall(item); });
  root.querySelector(".ctg-nodes").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-act]");
    if (!b) return;
    if (b.dataset.act === "remove") confirmRemove(item, b.dataset.node);
    else prefillInstall(item, b.dataset.node);
  });
}

function setCtgResult(kind, msg, extra) {
  const el = $("#ctg-root .ctg-result");
  if (!el) return;
  const cls = { good: "ok-box", pending: "info-box", critical: "error-box" }[kind];
  el.innerHTML = msg ? `<div class="${cls}">${kind === "critical" ? badge("critical", "Failed") + " " : ""}<span class="msg">${esc(msg)}</span>
    ${extra?.output ? `<pre class="mono out">${esc(extra.output)}</pre>` : ""}</div>` : "";
}

// Again on a Pi that has it: the settings it was installed with, less secrets.
function prefillInstall(item, node) {
  const root = $("#ctg-root");
  const entry = ctg.status.get(node)?.installed?.[item.id];
  root.querySelector(".ctg-node").value = node;
  for (const el of root.querySelectorAll("[data-key]")) {
    const v = entry?.options?.[el.dataset.key];
    if (v === undefined) continue;
    if (el.dataset.type === "bool") el.checked = v;
    else el.value = v;
  }
  const from = root.querySelector(".ctg-from");
  if (from) from.value = entry?.allow_from || "";
  updateItemForm(item);
  root.querySelector(".ctg-form").scrollIntoView({ behavior: "smooth", block: "center" });
}

function updateItemForm(item) {
  const root = $("#ctg-root");
  const sel = root.querySelector(".ctg-node");
  const opts = ctg.nodes.map((n) => {
    const why = ctgBlocked(item, n.name);
    return `<option value="${esc(n.name)}" ${why ? "disabled" : ""}>${esc(n.name)}${why ? ` (${esc(why)})` : ""}</option>`;
  }).join("");
  const html = `<option value="">Choose a Pi…</option>${opts}`;
  if (sel.dataset.html !== html && document.activeElement !== sel) {
    const was = sel.value;
    sel.innerHTML = html;
    sel.dataset.html = html;
    if (ctg.nodes.some((n) => n.name === was)) sel.value = was;
  }
  const again = !!ctg.status.get(sel.value)?.installed?.[item.id];
  const go = root.querySelector(".ctg-go");
  go.textContent = again ? "Install again…" : "Install…";
  go.disabled = !sel.value || !!ctgBlocked(item, sel.value);
}

function confirmInstall(item) {
  const root = $("#ctg-root");
  const node = root.querySelector(".ctg-node").value;
  if (!node) return;
  const options = {};
  for (const el of root.querySelectorAll("[data-key]")) {
    const { key, type } = el.dataset;
    if (type === "bool") options[key] = el.checked;
    else if (el.value !== "") options[key] = type === "int" ? Number(el.value) : el.value;
  }
  const missing = item.options.filter((o) => o.required && o.type !== "bool" && options[o.key] === undefined);
  if (missing.length) { setCtgResult("critical", `Fill in: ${missing.map((o) => o.label).join(", ")}.`); return; }
  const allow_from = root.querySelector(".ctg-from")?.value.trim() || null;
  const open = item.ports.filter((p) => !p.from_option).map((p) => p.port).join(", ");
  const again = !!ctg.status.get(node)?.installed?.[item.id];
  setCtgResult();
  askConfirm(root.querySelector(".ctg-confirm"), {
    title: again ? `Install ${item.name} on ${node} again?` : `Install ${item.name} on ${node}?`,
    body: [again ? "Re-runs the setup with the settings below; its services may restart." : "",
      open ? (allow_from ? `Opens port ${esc(open)} to ${esc(allow_from)}.` : `Port ${esc(open)} stays closed in the Pi's firewall.`) : "",
      `Can take up to ${plural(item.timeout_min, "minute")}.`].filter(Boolean).join(" "),
    action: "Install",
  }, () => catalogueCall(item, node, "install", { options, allow_from }));
  root.querySelector(".ctg-confirm").scrollIntoView({ behavior: "smooth", block: "center" });
}

function confirmRemove(item, node) {
  setCtgResult();
  askConfirm($("#ctg-root .ctg-confirm"), {
    title: `Remove ${item.name} from ${node}?`,
    body: `Stops it and removes the packages and firewall rules it added.${item.keeps ? ` Left on the Pi: ${esc(item.keeps)}` : ""}`,
    action: "Remove",
    danger: true,
  }, () => catalogueCall(item, node, "remove"));
}

async function catalogueCall(item, node, action, body) {
  setCtgResult("pending", `Starting the ${action === "install" ? "install" : "removal"} on ${node}…`);
  try {
    await apiSend("POST", `/api/nodes/${enc(node)}/catalogue/${enc(item.id)}/${action}`, body);
    setCtgResult();
    // Don't leave a password sitting in the page.
    $("#ctg-root")?.querySelectorAll("[data-type=secret]").forEach((el) => { el.value = ""; el.type = "password"; });
  } catch (err) {
    setCtgResult("critical", err.message, err.detail);
  }
  ctg.fetched = 0;
  clearTimeout(pollTimer);
  tick();
}

async function renderCatalogueItem(id) {
  setCrumbs(`<a href="#/">Fleet</a> / <a href="#/catalogue">catalogue</a> / ${esc(id)}`);
  if (!await loadCatalogue(ctgRunning()) || current.kind !== "catalogue-item" || current.name !== id) return;
  const item = ctg.items.find((i) => i.id === id);
  if (!item) {
    view.innerHTML = `<div class="panel empty">There is no catalogue item “${esc(id)}”. <a href="#/catalogue">See the catalogue</a>.</div>`;
    return;
  }
  ensureItemLayout(item);
  pollInterval = ctgRunning() ? 3000 : 5000;
  const root = $("#ctg-root");
  const rows = ctg.nodes.map((n) => [n.name, ctg.status.get(n.name)]).filter(([, s]) => s?.installed?.[id]).map(([name, s]) => {
    const e = s.installed[id];
    const off = ctgBlocked(item, name) ? "disabled" : "";
    const units = (e.units || []).filter((u) => u.state !== "active").map((u) => `${u.unit}: ${u.state}`).join(", ");
    return [
      `<a href="#/node/${enc(name)}"><b>${esc(name)}</b></a>`,
      `${ctgStateBadge(e)}${e.error ? `<div class="warn-text">${esc(e.error)}</div>` : units && e.state === "installed" ? `<div class="warn-text">${esc(units)}</div>` : ""}`,
      esc(e.version) + (e.revision !== item.revision ? ` <span class="muted">· changed since; install again to update</span>` : ""),
      fmtTime(e.installed),
      `<button type="button" class="btn" data-act="again" data-node="${esc(name)}" ${off}>Install again…</button>
       <button type="button" class="btn danger" data-act="remove" data-node="${esc(name)}" ${off}>Remove…</button>`,
    ];
  });
  const html = rows.length ? table(["Pi", "Status", "Version", "Installed", ""], rows) : `<p class="muted">Not installed on any Pi yet.</p>`;
  const nodesEl = root.querySelector(".ctg-nodes");
  if (nodesEl.dataset.html !== html) { nodesEl.innerHTML = html; nodesEl.dataset.html = html; }
  updateItemForm(item);

  // The running job for this item, or else the last one to finish.
  const jobs = [...ctg.status].filter(([, s]) => s.job?.item === id)
    .sort(([, a], [, b]) => (b.running - a.running) || (b.job.started - a.job.started));
  root.querySelector(".ctg-job-panel").hidden = !jobs.length;
  if (jobs.length) {
    const [name, s] = jobs[0];
    const what = `${s.job.action === "install" ? "Install" : "Removal"} on ${esc(name)}`;
    const head = s.running ? `${badge("warning", "Working")} ${what} · ${esc(s.job.step)}`
      : s.job.status === "failed" ? `${badge("critical", "Failed")} ${what}: ${esc(s.job.error || "")}`
        : `${badge("good", "Done")} ${what} · ${fmtTime(s.job.finished)}`;
    renderJob(root.querySelector(".ctg-job"), head, s.log, `${id}-${name}.log`);
  }
  if (id === "kiwix") await renderKiwix();
}

// -------- Kiwix: the ZIM files on each Pi, and every one Kiwix offers

const kz = { lib: null, libError: "", libLoading: false, node: "", status: null, statusError: "",
  query: "", lang: "", cat: "", sort: "title", shown: 100, prev: null, selected: new Set(), onlySelected: false };
const KZ_MAX_BATCH = 20; // what one download job takes
const KZ_SORT = {
  title: (a, b) => a.title.localeCompare(b.title) || b.size - a.size,
  small: (a, b) => a.size - b.size,
  big: (a, b) => b.size - a.size,
  new: (a, b) => b.date.localeCompare(a.date) || a.title.localeCompare(b.title),
};

function kzNodes() {
  return ctg.nodes.filter((n) => ctg.status.get(n.name)?.installed?.kiwix?.state === "installed").map((n) => n.name);
}

async function kzLoadLibrary(refresh = false) {
  if (kz.libLoading || (kz.lib && !refresh)) return;
  kz.libLoading = true;
  try {
    kz.lib = await api(`/api/kiwix/library${refresh ? "?refresh=true" : ""}`);
    kz.libError = "";
  } catch (err) {
    kz.libError = err.message;
  }
  kz.libLoading = false;
}

function ensureKiwixLayout(el) {
  if (el.dataset.built) return;
  el.dataset.built = "1";
  el.innerHTML = `<div class="svc-head"><h3>ZIM files</h3><span class="muted">offline copies of websites, downloaded from Kiwix to a Pi</span></div>
    <div class="kz-pi admin-only"></div>
    <div class="kz-result" role="status" aria-live="polite"></div>
    <div class="kz-confirm"></div>
    <div class="kz-job admin-only"></div>
    <div class="kz-have admin-only"></div>
    <h4>The Kiwix library</h4>
    <div class="kz-filters">
      <label><span>Search</span><input type="search" class="kz-q" placeholder="wikipedia, python, ted…" autocomplete="off"></label>
      <label><span>Language</span><select class="kz-lang"></select></label>
      <label><span>Kind</span><select class="kz-cat"></select></label>
      <label><span>Order</span><select class="kz-sort">
        <option value="title">Title</option><option value="small">Smallest first</option>
        <option value="big">Biggest first</option><option value="new">Newest first</option></select></label>
      <label class="wf-inline"><input type="checkbox" class="kz-only"> Ticked only</label>
      <button type="button" class="btn kz-refresh">Fetch the list again</button>
    </div>
    <div class="kz-sel"></div>
    <div class="kz-count muted"></div>
    <div class="kz-list"></div>
    <button type="button" class="btn kz-more" hidden>Show more</button>`;
  const on = (sel, ev, fn) => el.querySelector(sel).addEventListener(ev, fn);
  on(".kz-q", "input", (e) => { kz.query = e.target.value; kz.shown = 100; kzRenderList(el); });
  on(".kz-lang", "change", (e) => { kz.lang = e.target.value; kz.shown = 100; kzRenderList(el); });
  on(".kz-cat", "change", (e) => { kz.cat = e.target.value; kz.shown = 100; kzRenderList(el); });
  on(".kz-sort", "change", (e) => { kz.sort = e.target.value; kzRenderList(el); });
  on(".kz-only", "change", (e) => { kz.onlySelected = e.target.checked; kz.shown = 100; kzRenderList(el); });
  el.addEventListener("change", (ev) => {
    const box = ev.target.closest("input[data-kz-pick]");
    if (!box) return;
    if (box.checked) kz.selected.add(box.dataset.kzPick); else kz.selected.delete(box.dataset.kzPick);
    kzRenderList(el);
  });
  on(".kz-more", "click", () => { kz.shown += 200; kzRenderList(el); });
  on(".kz-refresh", "click", async () => { await kzLoadLibrary(true); kzFillFilters(el, true); kzRenderList(el); });
  el.addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-kz]");
    if (!b) return;
    if (b.dataset.kz === "get") kzConfirmDownload(el);
    else if (b.dataset.kz === "clear") { kz.selected.clear(); kzRenderList(el); }
    else if (b.dataset.kz === "unpick") { kz.selected.delete(b.dataset.path); kzRenderList(el); }
    else if (b.dataset.kz === "del") kzConfirmDelete(el, b.dataset.file, b.dataset.partial === "1");
    else if (b.dataset.kz === "stop") kzConfirmStop(el);
  });
  el.querySelector(".kz-pi").addEventListener("change", (ev) => {
    if (!ev.target.matches(".kz-node")) return;
    kz.node = ev.target.value;
    kz.status = null;
    kz.prev = null;
    renderKiwix();
  });
}

function kzFillFilters(el, force = false) {
  const lang = el.querySelector(".kz-lang");
  if (!kz.lib || (lang.options.length && !force)) return;
  const count = (key) => {
    const m = new Map();
    for (const e of kz.lib.entries) for (const v of (e[key] || "").split(",").filter(Boolean)) m.set(v, (m.get(v) || 0) + 1);
    return [...m].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  };
  lang.innerHTML = `<option value="">Any</option>${count("language").map(([v, n]) => `<option value="${esc(v)}">${esc(v)} (${n})</option>`).join("")}`;
  lang.value = kz.lang;
  const cat = el.querySelector(".kz-cat");
  cat.innerHTML = `<option value="">Any</option>${count("category").map(([v, n]) => `<option value="${esc(v)}">${esc(v.replace(/_/g, " "))} (${n})</option>`).join("")}`;
  cat.value = kz.cat;
}

// What this Pi has of a library entry: "here", "older" (an earlier edition), or "".
// A map ZIM on the Pi opens on pimon's Map page, which adds coordinates,
// details on click and markers to what Kiwix's own map viewer shows.
function kzMapLink(file) {
  const book = file.replace(/\.zim$/, "");
  if (!kz.node || !/^maps_[A-Za-z0-9._-]+$/.test(book)) return "";
  return `<a class="btn small" href="#/map/on/${enc(kz.node)}/${enc(book)}" title="Open on pimon's Map page, with coordinates, grid references and markers">Open with Co-Ordinates</a> `;
}

function kzHave(entry) {
  const files = kz.status?.files || [];
  const name = entry.path.split("/").pop();
  if (files.some((f) => f.file === name)) return "here";
  if (files.some((f) => f.book === entry.book && f.date && f.date < entry.date)) return "older";
  return "";
}

function kzRenderList(el) {
  const list = el.querySelector(".kz-list");
  const countEl = el.querySelector(".kz-count");
  const more = el.querySelector(".kz-more");
  if (!kz.lib) {
    const msg = kz.libError ? `<div class="error-box"><span class="msg">${esc(kz.libError)}</span></div>` : `<p class="muted">Fetching the list from library.kiwix.org…</p>`;
    if (list.dataset.html !== msg) { list.innerHTML = msg; list.dataset.html = msg; }
    countEl.textContent = "";
    more.hidden = true;
    return;
  }
  const words = kz.query.toLowerCase().split(/\s+/).filter(Boolean);
  const hits = kz.lib.entries.filter((e) =>
    (!kz.onlySelected || kz.selected.has(e.path))
    && (!kz.lang || e.language.split(",").includes(kz.lang))
    && (!kz.cat || e.category === kz.cat)
    && words.every((w) => `${e.title} ${e.summary} ${e.path}`.toLowerCase().includes(w)));
  hits.sort(KZ_SORT[kz.sort]);
  const total = hits.reduce((t, e) => t + e.size, 0);
  countEl.textContent = `${hits.length} of ${kz.lib.entries.length} ZIM files · ${fmtBytes(total)} together · list fetched ${fmtAgo(kz.lib.fetched)}`;
  const rows = hits.slice(0, kz.shown).map((e) => {
    const have = kzHave(e);
    const picked = kz.selected.has(e.path);
    const note = have === "here" ? `${badge("good", "On this Pi")} ${kzMapLink(e.path.split("/").pop())}` : have === "older" ? badge("warning", "Older edition on this Pi") : "";
    return [
      `<input type="checkbox" data-kz-pick="${esc(e.path)}" aria-label="Tick ${esc(e.title)} ${esc(e.flavour)}" ${picked ? "checked" : ""} ${have === "here" ? "disabled" : ""}>`,
      `<b>${esc(e.title)}</b>${e.flavour ? ` <span class="muted">${esc(e.flavour)}</span>` : ""}<div class="muted kz-sum">${esc(e.summary)}</div>`,
      esc(e.language),
      esc(e.date || "–"),
      fmtNum(e.articles, 0),
      fmtBytes(e.size),
      note,
    ];
  });
  const html = table(["", "Title", "Language", "Edition", "Articles", "Size", ""], rows, [4, 5]);
  if (list.dataset.html !== html) { list.innerHTML = html; list.dataset.html = html; }
  more.hidden = hits.length <= kz.shown;
  kzRenderSelection(el);
}

// Why the ticked files can't be downloaded now, or "".
function kzBlocked(picked) {
  if (!isAdmin()) return "Downloading needs an admin.";
  if (!kz.node) return "Install the Kiwix server on a Pi first (above); then download the ticked files to it.";
  if (kz.statusError || kz.status?.problem) return `${kz.node} can't take downloads now: ${kz.statusError || kz.status.problem}.`;
  if (!kz.status?.installed) return `Checking ${kz.node}…`;
  if (kz.status.running) return `A download is running on ${kz.node}: wait for it, or stop it.`;
  if (picked.length > KZ_MAX_BATCH) return `Tick at most ${KZ_MAX_BATCH} at a time.`;
  return "";
}

function kzPicked() {
  const byPath = new Map((kz.lib?.entries || []).map((e) => [e.path, e]));
  // A file that has left Kiwix's list (a newer edition came out) can't be fetched.
  for (const p of kz.selected) if (!byPath.has(p)) kz.selected.delete(p);
  return [...kz.selected].map((p) => byPath.get(p));
}

function kzRenderSelection(el) {
  const box = el.querySelector(".kz-sel");
  const picked = kzPicked();
  let html = "";
  if (picked.length) {
    const total = picked.reduce((t, e) => t + e.size, 0);
    const why = kzBlocked(picked);
    const chips = picked.map((e) => `<span class="kz-chip">${esc(e.title)}${e.flavour ? ` <span class="muted">${esc(e.flavour)}</span>` : ""} · ${fmtBytes(e.size)}
      <button type="button" class="btn small" data-kz="unpick" data-path="${esc(e.path)}" aria-label="Untick ${esc(e.title)}">×</button></span>`).join("");
    html = `<div class="kz-selbar"><b>${plural(picked.length, "file")} ticked · ${fmtBytes(total)}</b>
      ${kz.node && isAdmin() ? `<button type="button" class="btn primary" data-kz="get" ${why ? "disabled" : ""}>Download to ${esc(kz.node)}…</button>` : ""}
      <button type="button" class="btn" data-kz="clear">Untick all</button>
      ${why ? `<span class="muted">${esc(why)}</span>` : ""}</div><div class="kz-chips">${chips}</div>`;
  }
  if (box.dataset.html !== html) { box.innerHTML = html; box.dataset.html = html; }
}

function kzRenderPi(el, nodes) {
  const pi = el.querySelector(".kz-pi");
  const sel = nodes.length > 1 ? `<label class="wf-inline"><span>Pi</span> <select class="kz-node">${nodes.map((n) => wfOpt(n, n, kz.node)).join("")}</select></label>` : "";
  const st = kz.status;
  let facts = "";
  if (!nodes.length) {
    facts = `<p class="muted">No Pi has the Kiwix server yet: install it above, then pick ZIM files here.</p>`;
  } else if (kz.statusError) {
    facts = `<div class="error-box"><span class="msg">${esc(kz.node)}: ${esc(kz.statusError)}</span></div>`;
  } else if (st?.problem) {
    facts = `<div class="error-box"><span class="msg">${esc(st.problem)}</span></div>`;
  } else if (st?.installed) {
    const used = st.total ? 100 * (st.total - st.free) / st.total : null;
    facts = kv([["Pi", `<b>${esc(kz.node)}</b>`], ["Library folder", `<span class="mono">${esc(st.library_dir)}</span>`],
      ["Free", `${fmtBytes(st.free)} of ${fmtBytes(st.total)}`]]) + meter("Disk used", used);
  }
  const html = sel + facts;
  if (pi.dataset.html !== html && !pi.contains(document.activeElement)) { pi.innerHTML = html; pi.dataset.html = html; }
}

function kzRenderJob(el) {
  const box = el.querySelector(".kz-job");
  const job = kz.status?.job;
  if (!job) { box.innerHTML = ""; kz.prev = null; return; }
  const n = job.queue?.length || 0;
  const k = Math.min((job.done?.length || 0) + 1, n);
  const file = (job.current || job.queue?.[0] || "").split("/").pop();
  let head;
  if (kz.status.running) {
    const pct = job.bytes_total ? 100 * job.bytes_done / job.bytes_total : null;
    let rate = "";
    const now = Date.now() / 1000;
    if (kz.prev && kz.prev.file === file && now > kz.prev.t && job.bytes_done >= kz.prev.bytes) {
      const bps = (job.bytes_done - kz.prev.bytes) / (now - kz.prev.t);
      if (bps > 0) rate = ` · ${fmtRate(bps)}, about ${fmtDuration((job.bytes_total - job.bytes_done) / bps)} left`;
    }
    if (!kz.prev || kz.prev.file !== file || now - kz.prev.t > 20) kz.prev = { t: now, bytes: job.bytes_done, file };
    head = `${badge("warning", "Downloading")} ${esc(job.step)}${n > 1 ? ` (file ${k} of ${n})` : ""}
      ${meter("Progress", pct)}<div class="muted">${fmtBytes(job.bytes_done)} of ${fmtBytes(job.bytes_total)}${rate}</div>
      <button type="button" class="btn danger small" data-kz="stop">Stop…</button>`;
  } else if (job.status === "success") {
    head = `${badge("good", "Done")} Downloaded ${esc((job.done || []).map((p) => p.split("/").pop()).join(", "))} · ${fmtTime(job.finished)}`;
  } else {
    head = `${badge(job.status === "stopped" ? "warning" : "critical", job.status === "stopped" ? "Stopped" : "Failed")} ${n > 1 ? "" : `${esc(file)}: `}${esc(job.error || "")}${job.done?.length ? ` · done: ${esc(job.done.map((p) => p.split("/").pop()).join(", "))}` : ""}`;
  }
  renderJob(box, head, job.log, `kiwix-${kz.node}.log`);
}

function kzRenderHave(el) {
  const box = el.querySelector(".kz-have");
  const st = kz.status;
  let html = "";
  if (st?.installed && !st.problem) {
    const busy = st.running ? "disabled" : "";
    const rows = (st.files || []).map((f) => [
      `<span class="mono">${esc(f.file)}</span>`, esc(f.date || "–"), fmtBytes(f.size),
      `${kzMapLink(f.file)}<button type="button" class="btn danger small" data-kz="del" data-file="${esc(f.file)}" ${busy}>Delete…</button>`,
    ]);
    for (const f of st.partial || []) {
      rows.push([`<span class="mono">${esc(f.file)}</span> <span class="muted">· partly downloaded; downloading it again resumes</span>`, "–", fmtBytes(f.size),
        `<button type="button" class="btn danger small" data-kz="del" data-file="${esc(f.file)}" data-partial="1" ${busy}>Delete…</button>`]);
    }
    html = `<h4>On ${esc(kz.node)}</h4>${rows.length ? table(["File", "Edition", "Size", ""], rows, [2]) : `<p class="muted">No ZIM files yet: pick some from the library below.</p>`}`;
  }
  if (box.dataset.html !== html) { box.innerHTML = html; box.dataset.html = html; }
}

function setKzResult(el, kind, msg, extra) {
  const box = el.querySelector(".kz-result");
  const cls = { pending: "info-box", critical: "error-box" }[kind];
  box.innerHTML = msg ? `<div class="${cls}">${kind === "critical" ? badge("critical", "Failed") + " " : ""}<span class="msg">${esc(msg)}</span>
    ${extra?.output ? `<pre class="mono out">${esc(extra.output)}</pre>` : ""}</div>` : "";
}

async function kzCall(el, path, body, pending) {
  setKzResult(el, "pending", pending);
  try {
    await apiSend("POST", `/api/nodes/${enc(kz.node)}/kiwix/${path}`, body);
    setKzResult(el);
  } catch (err) {
    setKzResult(el, "critical", err.message, err.detail);
  }
  kz.prev = null;
  clearTimeout(pollTimer);
  tick();
}

function kzConfirmDownload(el) {
  const picked = kzPicked();
  if (!picked.length || kzBlocked(picked) || !kz.status) return;
  const total = picked.reduce((t, e) => t + e.size, 0);
  const older = picked.flatMap((e) => (kz.status.files || []).filter((f) => f.book === e.book && f.date && f.date < e.date).map((f) => f.file));
  const tight = total + 512 * 1024 * 1024 > kz.status.free;
  const names = picked.map((e) => esc(e.path.split("/").pop())).join(", ");
  askConfirm(el.querySelector(".kz-confirm"), {
    title: `Download ${plural(picked.length, "ZIM file")} (${fmtBytes(total)}) to ${kz.node}?`,
    body: [`${names}. ${fmtBytes(kz.status.free)} free in ${esc(kz.status.library_dir)}.`,
      tight ? "<b>That is not enough room for all of them: the ones that don't fit will fail.</b>" : "",
      older.length ? `Replaces ${esc(older.join(", "))} once the new edition has been checked.` : "",
      picked.length > 1 ? "They download one after another on the Pi, in the background; one that fails doesn't stop the rest." : "It downloads on the Pi, in the background.",
      "Stopping keeps what has arrived. Each file is checked against Kiwix's SHA-256 before Kiwix serves it."].filter(Boolean).join(" "),
    action: "Download",
  }, async () => {
    await kzCall(el, "download", { paths: picked.map((e) => e.path) }, `Starting the download on ${kz.node}…`);
    if (!el.querySelector(".kz-result .error-box")) { kz.selected.clear(); kzRenderList(el); }
  });
  el.querySelector(".kz-confirm").scrollIntoView({ behavior: "smooth", block: "center" });
}

function kzConfirmDelete(el, file, partial) {
  askConfirm(el.querySelector(".kz-confirm"), {
    title: `Delete ${file}${partial ? " (partly downloaded)" : ""} from ${kz.node}?`,
    body: partial ? "Frees the space; downloading it again starts from the beginning." : "Kiwix stops serving it, and the file is deleted from the Pi.",
    action: "Delete",
    danger: true,
  }, () => kzCall(el, "delete", { file, partial }, `Deleting ${file}…`));
  el.querySelector(".kz-confirm").scrollIntoView({ behavior: "smooth", block: "center" });
}

function kzConfirmStop(el) {
  askConfirm(el.querySelector(".kz-confirm"), {
    title: `Stop the download on ${kz.node}?`,
    body: "What has arrived so far is kept: downloading the same file again carries on from there.",
    action: "Stop",
    danger: true,
  }, () => kzCall(el, "cancel", undefined, "Stopping the download…"));
}

async function renderKiwix() {
  const el = $("#kz");
  if (!el) return;
  ensureKiwixLayout(el);
  const nodes = isAdmin() ? kzNodes() : [];
  if (!nodes.includes(kz.node)) { kz.node = nodes[0] || ""; kz.status = null; }
  const [, status] = await Promise.all([
    kzLoadLibrary(),
    kz.node ? apiGet(`/api/nodes/${enc(kz.node)}/kiwix`).then((s) => { kz.statusError = ""; return s; },
      (err) => { kz.statusError = err.status === 404 ? "needs a pimon update" : err.message; return null; }) : null,
  ]);
  if (!$("#kz")) return; // left the page meanwhile
  kz.status = status;
  if (status?.running) pollInterval = 3000;
  kzRenderPi(el, nodes);
  kzRenderJob(el);
  kzRenderHave(el);
  kzFillFilters(el);
  kzRenderList(el);
}

loadMe().finally(route);

// ---------------------------------------------------------------- map: coordinates

// Coordinate formats for the Map page: decimal degrees, degrees-minutes-
// seconds, and Ordnance Survey grid references. WGS84 (GPS) to OSGB36 uses
// the OS's published seven-parameter Helmert transform, good to about 5 m:
// fine for finding a place, not for surveying.
const Geo = (() => {
  const RAD = Math.PI / 180;
  const WGS84 = { a: 6378137, b: 6356752.314245 };
  const AIRY = { a: 6377563.396, b: 6356256.909 };
  const TO_OSGB = { tx: -446.448, ty: 125.157, tz: -542.06, s: 20.4894, rx: -0.1502, ry: -0.247, rz: -0.8421 };
  const F0 = 0.9996012717, LAT0 = 49 * RAD, LON0 = -2 * RAD, E0 = 400000, N0 = -100000;

  function toCartesian(lat, lon, { a, b }) {
    const e2 = 1 - (b * b) / (a * a);
    const p = lat * RAD, l = lon * RAD;
    const nu = a / Math.sqrt(1 - e2 * Math.sin(p) ** 2);
    return [nu * Math.cos(p) * Math.cos(l), nu * Math.cos(p) * Math.sin(l), (1 - e2) * nu * Math.sin(p)];
  }
  function fromCartesian([x, y, z], { a, b }) {
    const e2 = 1 - (b * b) / (a * a);
    const p = Math.hypot(x, y);
    let lat = Math.atan2(z, p * (1 - e2));
    for (let i = 0; i < 10; i++) {
      const nu = a / Math.sqrt(1 - e2 * Math.sin(lat) ** 2);
      lat = Math.atan2(z + e2 * nu * Math.sin(lat), p);
    }
    return [lat / RAD, Math.atan2(y, x) / RAD];
  }
  function helmert([x, y, z], t, sign) {
    const s1 = 1 + (sign * t.s) / 1e6;
    const rx = (sign * t.rx / 3600) * RAD, ry = (sign * t.ry / 3600) * RAD, rz = (sign * t.rz / 3600) * RAD;
    return [
      sign * t.tx + x * s1 - y * rz + z * ry,
      sign * t.ty + x * rz + y * s1 - z * rx,
      sign * t.tz - x * ry + y * rx + z * s1,
    ];
  }
  const { a, b } = AIRY;
  const e2 = 1 - (b * b) / (a * a);
  const n = (a - b) / (a + b), n2 = n * n, n3 = n * n * n;
  function meridional(lat) {
    const d = lat - LAT0, s = lat + LAT0;
    return b * F0 * ((1 + n + 1.25 * n2 + 1.25 * n3) * d
      - (3 * n + 3 * n2 + 2.625 * n3) * Math.sin(d) * Math.cos(s)
      + (1.875 * n2 + 1.875 * n3) * Math.sin(2 * d) * Math.cos(2 * s)
      - (35 / 24) * n3 * Math.sin(3 * d) * Math.cos(3 * s));
  }
  // OSGB36 latitude/longitude (degrees) to easting/northing (metres).
  function project(latDeg, lonDeg) {
    const p = latDeg * RAD, dl = lonDeg * RAD - LON0;
    const sin = Math.sin(p), cos = Math.cos(p), tan = Math.tan(p), t2 = tan * tan, t4 = t2 * t2;
    const nu = (a * F0) / Math.sqrt(1 - e2 * sin * sin);
    const rho = (a * F0 * (1 - e2)) / (1 - e2 * sin * sin) ** 1.5;
    const eta2 = nu / rho - 1;
    const I = meridional(p) + N0, II = (nu / 2) * sin * cos;
    const III = (nu / 24) * sin * cos ** 3 * (5 - t2 + 9 * eta2);
    const IIIA = (nu / 720) * sin * cos ** 5 * (61 - 58 * t2 + t4);
    const IV = nu * cos, V = (nu / 6) * cos ** 3 * (nu / rho - t2);
    const VI = (nu / 120) * cos ** 5 * (5 - 18 * t2 + t4 + 14 * eta2 - 58 * t2 * eta2);
    return [E0 + IV * dl + V * dl ** 3 + VI * dl ** 5, I + II * dl ** 2 + III * dl ** 4 + IIIA * dl ** 6];
  }
  function unproject(E, N) {
    let p = LAT0, M = 0;
    do { p = (N - N0 - M) / (a * F0) + p; M = meridional(p); } while (Math.abs(N - N0 - M) >= 0.00001);
    const sin = Math.sin(p), tan = Math.tan(p), sec = 1 / Math.cos(p), t2 = tan * tan, t4 = t2 * t2, t6 = t4 * t2;
    const nu = (a * F0) / Math.sqrt(1 - e2 * sin * sin);
    const rho = (a * F0 * (1 - e2)) / (1 - e2 * sin * sin) ** 1.5;
    const eta2 = nu / rho - 1;
    const VII = tan / (2 * rho * nu), VIII = (tan / (24 * rho * nu ** 3)) * (5 + 3 * t2 + eta2 - 9 * t2 * eta2);
    const IX = (tan / (720 * rho * nu ** 5)) * (61 + 90 * t2 + 45 * t4);
    const X = sec / nu, XI = (sec / (6 * nu ** 3)) * (nu / rho + 2 * t2);
    const XII = (sec / (120 * nu ** 5)) * (5 + 28 * t2 + 24 * t4);
    const XIIA = (sec / (5040 * nu ** 7)) * (61 + 662 * t2 + 1320 * t4 + 720 * t6);
    const dE = E - E0;
    return [(p - VII * dE ** 2 + VIII * dE ** 4 - IX * dE ** 6) / RAD,
      (LON0 + X * dE - XI * dE ** 3 + XII * dE ** 5 - XIIA * dE ** 7) / RAD];
  }

  // GPS (WGS84) to OS easting/northing, or null outside Great Britain's grid.
  function toGridAny(lat, lon) {
    const [la, lo] = fromCartesian(helmert(toCartesian(lat, lon, WGS84), TO_OSGB, 1), AIRY);
    return project(la, lo);
  }
  function toGrid(lat, lon) {
    if (lat < 49 || lat > 61.5 || lon < -9 || lon > 2.5) return null;
    const [E, N] = toGridAny(lat, lon);
    return E >= 0 && E < 700000 && N >= 0 && N < 1300000 ? [E, N] : null;
  }
  function fromGrid(E, N) {
    const [la, lo] = unproject(E, N);
    return fromCartesian(helmert(toCartesian(la, lo, AIRY), TO_OSGB, -1), WGS84);
  }
  // "TQ 30046 79948" (10 figures, 1 m) or fewer figures.
  function gridRef(E, N, digits = 10) {
    const e100k = Math.floor(E / 100000), n100k = Math.floor(N / 100000);
    let l1 = (19 - n100k) - ((19 - n100k) % 5) + Math.floor((e100k + 10) / 5);
    let l2 = (((19 - n100k) * 5) % 25) + (e100k % 5);
    if (l1 > 7) l1++;
    if (l2 > 7) l2++;
    const half = digits / 2, unit = 10 ** (5 - half);
    const pad = (v) => String(Math.floor((v % 100000) / unit)).padStart(half, "0");
    return `${String.fromCharCode(l1 + 65, l2 + 65)} ${pad(E)} ${pad(N)}`;
  }
  // "TQ3079", "TQ 300 799", "tq 30046 79948" -> the centre of that square.
  function parseGridRef(text) {
    const m = text.trim().toUpperCase().match(/^([HJNOST])([A-HJ-Z])\s*(\d+)(?:\s+(\d+))?$/);
    if (!m) return null;
    let digits = m[4] === undefined ? m[3] : m[3] + m[4];
    if (m[4] !== undefined && m[3].length !== m[4].length) return null;
    if (digits.length % 2 || digits.length > 10) return null;
    let l1 = m[1].charCodeAt(0) - 65, l2 = m[2].charCodeAt(0) - 65;
    if (l1 > 7) l1--;
    if (l2 > 7) l2--;
    const e100k = (((l1 - 2) % 5) * 5) + (l2 % 5);
    const n100k = (19 - Math.floor(l1 / 5) * 5) - Math.floor(l2 / 5);
    if (e100k < 0 || e100k > 6 || n100k < 0 || n100k > 12) return null;
    const half = digits.length / 2, unit = 10 ** (5 - half);
    const e = half ? Number(digits.slice(0, half)) : 0, nn = half ? Number(digits.slice(half)) : 0;
    const E = e100k * 100000 + e * unit + unit / 2, N = n100k * 100000 + nn * unit + unit / 2;
    return { E, N, precision: unit };
  }

  function dms(v, pos, neg) {
    const h = v < 0 ? neg : pos;
    let s = Math.round(Math.abs(v) * 36000) / 10;
    const d = Math.floor(s / 3600); s -= d * 3600;
    const m = Math.floor(s / 60); s -= m * 60;
    return `${d}°${String(m).padStart(2, "0")}′${s.toFixed(1).padStart(4, "0")}″${h}`;
  }
  const toDms = (lat, lon) => `${dms(lat, "N", "S")} ${dms(lon, "E", "W")}`;
  const toDecimal = (lat, lon) => `${lat.toFixed(6)}, ${lon.toFixed(6)}`;

  // "51.5007, -0.1246", "51°30′02.5″N 0°07′28.6″W", "N51 30.04 W0 7.48",
  // "TQ 30 79", or an easting and northing "530046 179948".
  function parse(text) {
    const t = text.trim();
    let m = t.match(/^(-?\d{1,2}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)$/);
    if (m) {
      const lat = Number(m[1]), lon = Number(m[2]);
      return Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? { lat, lon, zoom: 15 } : null;
    }
    m = t.match(/^(\d{3,6}(?:\.\d+)?)\s*[,;\s]\s*(\d{3,7}(?:\.\d+)?)$/);
    if (m && Number(m[1]) < 700000 && Number(m[2]) < 1300000) {
      const [lat, lon] = fromGrid(Number(m[1]), Number(m[2]));
      return { lat, lon, zoom: 16 };
    }
    const g = parseGridRef(t);
    if (g) {
      const [lat, lon] = fromGrid(g.E, g.N);
      return { lat, lon, zoom: g.precision >= 10000 ? 11 : g.precision >= 1000 ? 14 : 16 };
    }
    const u = t.toUpperCase().replace(/[°º'′"″,;]/g, " ").replace(/\s+/g, " ").trim();
    const num = "(\\d+(?:\\.\\d+)?)";
    const part = `([NSEW])? ?${num}(?: ${num})?(?: ${num})? ?([NSEW])?`;
    m = u.match(new RegExp(`^${part} ${part}$`));
    if (!m) return null;
    const val = (h1, d, mi, s, h2) => {
      const h = h1 || h2;
      if (!h || (h1 && h2) || (mi !== undefined && Number(mi) >= 60) || (s !== undefined && Number(s) >= 60)) return null;
      const v = Number(d) + (mi ? Number(mi) / 60 : 0) + (s ? Number(s) / 3600 : 0);
      return { h, v: h === "S" || h === "W" ? -v : v };
    };
    const p1 = val(m[1], m[2], m[3], m[4], m[5]), p2 = val(m[6], m[7], m[8], m[9], m[10]);
    if (!p1 || !p2) return null;
    const lat = "NS".includes(p1.h) ? p1 : p2, lon = lat === p1 ? p2 : p1;
    if (!"NS".includes(lat.h) || !"EW".includes(lon.h)) return null;
    if (Math.abs(lat.v) > 90 || Math.abs(lon.v) > 180) return null;
    return { lat: lat.v, lon: lon.v, zoom: 15 };
  }

  // Great-circle distance (m) and initial bearing (degrees) between two points.
  function distance(lat1, lon1, lat2, lon2) {
    const p1 = lat1 * RAD, p2 = lat2 * RAD, dp = p2 - p1, dl = (lon2 - lon1) * RAD;
    const h = Math.sin(dp / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
    return 2 * 6371008.8 * Math.asin(Math.min(1, Math.sqrt(h)));
  }
  function bearing(lat1, lon1, lat2, lon2) {
    const p1 = lat1 * RAD, p2 = lat2 * RAD, dl = (lon2 - lon1) * RAD;
    const y = Math.sin(dl) * Math.cos(p2);
    const x = Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
    return (Math.atan2(y, x) / RAD + 360) % 360;
  }

  return { toGrid, toGridAny, fromGrid, gridRef, parseGridRef, toDms, toDecimal, parse, distance, bearing, project, unproject };
})();

// ---------------------------------------------------------------- map page

// Kiwix map ZIMs on the fleet's Pis, drawn with MapLibre (vendored, loaded
// only on this page). The hub relays the map's tiles, fonts and style from
// kiwix-serve. Click a point for its coordinates and what the map shows
// there; right-click for more. Markers are kept on the hub, for everyone.
const MP_LAYERS = {
  poi: "Point of interest", place: "Place", transportation_name: "Road", transportation: "Road or path",
  housenumber: "Address", building: "Building", mountain_peak: "Peak", water_name: "Water", water: "Water",
  waterway: "Waterway", park: "Park", landuse: "Land use", landcover: "Land cover", aerodrome_label: "Airport",
  aeroway: "Airfield", boundary: "Boundary",
};
const MP_ORDER = Object.keys(MP_LAYERS);
const mp = {
  built: false, lib: null, maps: [], chosen: null, map: null, markers: [], markersAt: 0,
  pin: null, measure: null, grid: false, view: null, styleFor: null,
};
const canMark = () => me.role === "operator" || me.role === "admin";
const mapKey = (m) => `${m.node}|${m.book}`;
const mapBase = (m) => `/api/maps/${enc(m.node)}/${enc(m.book)}/c/`;
const mapTheme = () => document.documentElement.dataset.theme
  || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");

function mapTeardown() {
  if (mp.map) mp.map.remove();
  Object.assign(mp, { built: false, map: null, pin: null, measure: null, styleFor: null, onMeasureMove: null });
}

function fmtDistance(m) {
  const mi = m / 1609.344;
  return m < 1000 ? `${Math.round(m)} m (${Math.round(m * 3.28084)} ft)` : `${(m / 1000).toFixed(m < 10000 ? 2 : 1)} km (${mi.toFixed(mi < 10 ? 2 : 1)} mi)`;
}

function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  // Plain-HTTP pages have no clipboard API: fall back to a selected textarea.
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); } finally { ta.remove(); }
  return Promise.resolve();
}

function coordRows(lat, lon) {
  const grid = Geo.toGrid(lat, lon);
  return [
    ["Decimal", Geo.toDecimal(lat, lon)],
    ["Degrees", Geo.toDms(lat, lon)],
    ...(grid ? [["OS grid", Geo.gridRef(...grid)], ["Easting, northing", `${Math.round(grid[0])}, ${Math.round(grid[1])}`]] : []),
  ];
}

function coordTable(lat, lon) {
  return `<dl class="mp-coords">${coordRows(lat, lon).map(([k, v]) => `<dt>${esc(k)}</dt>
    <dd><span class="mono">${esc(v)}</span><button type="button" class="btn mini" data-mp-copy="${esc(v)}" title="Copy">Copy</button></dd>`).join("")}</dl>`;
}

async function renderMapPage() {
  setCrumbs(`<a href="#/">Fleet</a> / map`);
  if (!mp.built) {
    mp.built = true;
    await buildMapPage();
  } else if (Date.now() - mp.markersAt > 30000) {
    await mapLoadMarkers();
  }
}

function ensureMapLayout() {
  view.innerHTML = `<div class="mp-root">
    <div class="mp-bar">
      <label class="mp-pick-l"><span>Map</span><select class="mp-pick"></select></label>
      <form class="mp-goto" autocomplete="off">
        <input type="search" class="mp-q" placeholder="Go to: a place, 51.5007, -0.1246, 51°30′N 0°07′W or TQ 30 79" aria-label="Go to">
        <button type="submit" class="btn">Go</button>
      </form>
      <label class="wf-inline"><input type="checkbox" class="mp-grid"> Grid lines</label>
      <label class="wf-inline" title="Great Britain's postcodes, from Ordnance Survey's Code-Point Open"><input type="checkbox" class="mp-pc"> Postcodes</label>
      <details class="mp-layers"><summary>Traffic lights &amp; cameras</summary><div class="mp-rs"></div></details>
      <details class="mp-layers"><summary>LoRa networks</summary><div class="mp-mesh"></div></details>
      <details class="mp-layers mp-hostd"><summary class="mp-host-sum">Map Pi</summary><div class="mp-host"></div></details>
    </div>
    <div class="mp-pcbar" role="status" aria-live="polite"></div>
    <div class="mp-results" role="status" aria-live="polite"></div>
    <div class="mp-wrap">
      <div class="mp-canvas"></div>
      <aside class="mp-panel" hidden></aside>
      <div class="mp-menu" role="menu" hidden></div>
      <div class="mp-status mono" aria-live="off"></div>
    </div>
    <div class="mp-foot muted">Click the map for a point's coordinates and what's there; right-click for more. Esc closes.</div>
  </div>`;
  const root = $(".mp-root");
  root.addEventListener("click", (ev) => {
    const c = ev.target.closest("[data-mp-copy]");
    if (c) {
      copyText(c.dataset.mpCopy).then(() => { c.textContent = "Copied"; setTimeout(() => { c.textContent = "Copy"; }, 1200); });
    }
  });
  $(".mp-pick").addEventListener("change", (ev) => {
    const m = mp.maps.find((x) => mapKey(x) === ev.target.value);
    if (m) mapOpen(m, null);
  });
  $(".mp-goto").addEventListener("submit", (ev) => { ev.preventDefault(); mapGoto($(".mp-q").value); });
  $(".mp-pc").addEventListener("change", (ev) => {
    mp.pcOn = ev.target.checked;
    localStorage.setItem("pimon.map.postcodes", mp.pcOn ? "1" : "");
    mapPostcodeBar();
    mapLoadPostcodes();
  });
  $(".mp-grid").addEventListener("change", (ev) => {
    mp.grid = ev.target.checked;
    localStorage.setItem("pimon.map.grid", mp.grid ? "1" : "");
    mapDrawGrid();
  });
}

async function buildMapPage() {
  ensureMapLayout();
  mapHostStatus();
  const status = $(".mp-status");
  let d;
  try {
    d = await apiGet("/api/maps");
  } catch (err) {
    $(".mp-wrap").innerHTML = `<div class="warn-text">Couldn't list the maps: ${esc(err.message)}</div>`;
    return;
  }
  mp.maps = d.maps;
  if (!mp.maps.length) {
    $(".mp-wrap").innerHTML = `<div class="mp-empty"><p><b>No maps yet.</b></p>
      <p class="muted">Install the <a href="#/catalogue/kiwix">Kiwix server</a> on a Pi, then in its ZIM files tick a map (search for a country, e.g. “United Kingdom”: they're the ones that say “Full map, including roads and landmarks”) and download it. It appears here once it's in the Pi's library.</p></div>`;
    return;
  }
  $(".mp-pick").innerHTML = mp.maps.map((m) => `<option value="${esc(mapKey(m))}">${esc(m.title)} · ${esc(m.node)}${m.date ? ` · ${esc(m.date.slice(0, 7))}` : ""}</option>`).join("");
  mp.grid = localStorage.getItem("pimon.map.grid") === "1";
  $(".mp-grid").checked = mp.grid;
  mp.pcOn = localStorage.getItem("pimon.map.postcodes") === "1";
  $(".mp-pc").checked = mp.pcOn;
  mapPostcodeStatus();
  try { mp.rsOn = new Set(JSON.parse(localStorage.getItem("pimon.map.roadside") || "[]").filter((k) => MP_RS[k])); } catch { mp.rsOn = new Set(); }
  mapRoadsideStatus();
  mapMeshPrefs();
  mapMeshStatus();
  status.textContent = "Loading the map…";
  try {
    mp.lib = mp.lib || await import("./vendor/maplibre/maplibre-gl.mjs");
    if (!document.querySelector("link[data-maplibre]")) {
      const link = Object.assign(document.createElement("link"), { rel: "stylesheet", href: "vendor/maplibre/maplibre-gl.css" });
      link.dataset.maplibre = "1";
      document.head.appendChild(link);
    }
  } catch (err) {
    status.textContent = `Couldn't load the map viewer: ${err.message}`;
    return;
  }
  // #/map/@lat,lon,zoom (a shared link) wins over where this browser last was.
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem("pimon.map.view") || "null"); } catch { /* ignore */ }
  // From "Open with Co-Ordinates": that map, at its own extent.
  const asked = current.open && mp.maps.find((m) => mapKey(m) === current.open);
  if (current.open && !asked) $(".mp-results").innerHTML = `<span class="warn-text">That map isn't in ${esc(current.open.split("|")[0])}'s Kiwix library (any more); showing another.</span>`;
  if (asked && saved?.key !== current.open) saved = null;
  const want = asked || mp.maps.find((m) => saved && mapKey(m) === saved.key) || mp.maps[0];
  await mapOpen(want, current.at || (saved && saved.key === mapKey(want) ? saved : null));
  mapLoadMarkers();
  if (!mp.onKey) {
    mp.onKey = (ev) => {
      if (ev.key !== "Escape" || current?.kind !== "map") return;
      if (!$(".mp-menu")?.hidden) mapHideMenu();
      else if (mp.measure?.active) mapEndMeasure();
      else mapClosePanel();
    };
    document.addEventListener("keydown", mp.onKey);
    $("#theme-toggle").addEventListener("click", () => { if (mp.map && mp.chosen) mapSetStyle(); });
  }
}

async function mapStyle(m) {
  const base = location.origin + mapBase(m);
  const resp = await fetch(`${mapBase(m)}assets/kiwix-${mapTheme()}`);
  if (!resp.ok) throw new Error(`${resp.status} loading the map's style`);
  const style = await resp.json();
  // The style's URLs are relative to the ZIM ("./planet", "./fonts/…").
  const fix = (u) => (typeof u === "string" && u.startsWith("./") ? base + u.slice(2) : u);
  for (const src of Object.values(style.sources || {})) {
    if (src.url) src.url = fix(src.url);
    if (Array.isArray(src.tiles)) src.tiles = src.tiles.map(fix);
  }
  style.glyphs = fix(style.glyphs);
  style.sprite = fix(style.sprite);
  return style;
}

async function mapOpen(m, at) {
  mp.chosen = m;
  $(".mp-pick").value = mapKey(m);
  const status = $(".mp-status");
  let style, cfg = {};
  try {
    style = await mapStyle(m);
    const r = await fetch(`${mapBase(m)}content/config.json`);
    if (r.ok) cfg = await r.json();
  } catch (err) {
    status.textContent = `Couldn't open ${m.title} on ${m.node}: ${err.message}`;
    return;
  }
  mp.styleFor = mapTheme();
  const base = location.origin + mapBase(m);
  // Tile URLs inside the TileJSON ("./tiles/{z}/{x}/{y}.pbf") are relative too.
  const transformRequest = (url) => ({ url: url.startsWith("./") ? base + url.slice(2) : url });
  const bounds = Array.isArray(cfg.boundingBox) ? cfg.boundingBox : null;
  mp.bounds = bounds;
  mapRoadsideBar();
  mapMeshBar();
  if (mp.map) {
    mp.map.setTransformRequest(transformRequest);
    mp.map.setStyle(style);
    if (at) mp.map.jumpTo({ center: [at.lon, at.lat], zoom: at.zoom });
    else if (bounds) mp.map.fitBounds(bounds, { padding: 20, animate: false });
    return;
  }
  const L = mp.lib;
  const map = new L.Map({
    container: $(".mp-canvas"),
    style,
    transformRequest,
    ...(at ? { center: [at.lon, at.lat], zoom: at.zoom } : bounds ? { bounds, fitBoundsOptions: { padding: 20 } } : { center: [0, 0], zoom: 1 }),
    maxZoom: 19,
    attributionControl: { compact: true },
    dragRotate: false,
    pitchWithRotate: false,
  });
  mp.map = map;
  map.touchZoomRotate.disableRotation();
  map.addControl(new L.NavigationControl({ showCompass: false }), "top-right");
  map.addControl(new L.ScaleControl({ unit: "metric", maxWidth: 120 }), "bottom-left");
  map.on("style.load", mapAddOverlays);
  map.on("mousemove", (e) => mapShowStatus(e.lngLat));
  map.on("mouseout", () => mapShowStatus(null));
  map.on("moveend", () => {
    mapShowStatus(null);
    mapDrawGrid();
    mapSaveView();
    mapLoadPostcodes();
    mapLoadRoadside();
    mapLoadMesh();
  });
  map.on("movestart", mapHideMenu);
  map.on("click", mapOnClick);
  map.on("dblclick", (e) => {
    if (mp.measure?.active) { e.preventDefault(); mapEndMeasure(); }
  });
  map.on("contextmenu", (e) => { e.preventDefault(); mapShowMenu(e); });
  map.on("error", (e) => {
    // A Pi that stops answering mid-session: say so once, keep the map.
    const msg = e?.error?.message || "";
    if (/Failed to fetch|NetworkError|502/.test(msg)) status.textContent = `${m.node} isn't answering: ${msg}`;
  });
  for (const layer of ["mp-markers", "mp-marker-labels", ...MP_RS_LAYERS, ...MP_MESH_LAYERS]) {
    map.on("mouseenter", layer, () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", layer, () => { map.getCanvas().style.cursor = ""; });
  }
}

function mapSetStyle() {
  if (mp.styleFor === mapTheme()) return;
  mapStyle(mp.chosen).then((s) => { mp.styleFor = mapTheme(); mp.map.setStyle(s, { diff: false }); }).catch(() => {});
}

function mapSaveView() {
  if (!mp.map || !mp.chosen) return;
  const c = mp.map.getCenter(), z = mp.map.getZoom();
  const v = { key: mapKey(mp.chosen), lat: +c.lat.toFixed(6), lon: +c.lng.toFixed(6), zoom: +z.toFixed(2) };
  localStorage.setItem("pimon.map.view", JSON.stringify(v));
  // A link to this view; replaceState doesn't fire hashchange, so no re-render.
  history.replaceState(null, "", `#/map/@${v.lat},${v.lon},${v.zoom}`);
}

const MP_EMPTY = { type: "FeatureCollection", features: [] };

function mapAddOverlays() {
  const map = mp.map;
  const font = ["Noto Sans Bold"];
  const dark = mp.styleFor === "dark";
  const halo = dark ? "#191919" : "#ffffff";
  const add = (id, data) => { if (!map.getSource(id)) map.addSource(id, { type: "geojson", data }); };
  add("mp-grid", MP_EMPTY);
  add("mp-measure", MP_EMPTY);
  add("mp-markers", MP_EMPTY);
  if (!map.getSource("mp-mesh")) map.addSource("mp-mesh", { type: "geojson", data: MP_EMPTY, attribution: MP_MESH_ATTR });
  if (!map.getSource("mp-roadside")) map.addSource("mp-roadside", { type: "geojson", data: MP_EMPTY, attribution: MP_RS_ATTR });
  if (!map.getSource("mp-postcodes")) map.addSource("mp-postcodes", { type: "geojson", data: MP_EMPTY, attribution: MP_PC_ATTR });
  add("mp-pin", MP_EMPTY);
  map.addLayer({ id: "mp-grid-lines", type: "line", source: "mp-grid", paint: { "line-color": "#d02670", "line-width": 1, "line-opacity": 0.6, "line-dasharray": [4, 3] } });
  map.addLayer({ id: "mp-grid-labels", type: "symbol", source: "mp-grid", layout: { "symbol-placement": "line", "text-field": ["get", "label"], "text-font": ["Noto Sans Regular"], "text-size": 11, "symbol-spacing": 400 }, paint: { "text-color": dark ? "#ff7eb6" : "#d02670", "text-halo-color": halo, "text-halo-width": 1.5 } });
  map.addLayer({ id: "mp-measure-line", type: "line", source: "mp-measure", filter: ["==", ["geometry-type"], "LineString"], paint: { "line-color": "#f47230", "line-width": 3 } });
  map.addLayer({ id: "mp-measure-points", type: "circle", source: "mp-measure", filter: ["==", ["geometry-type"], "Point"], paint: { "circle-radius": 4, "circle-color": "#ffffff", "circle-stroke-color": "#f47230", "circle-stroke-width": 2 } });
  map.addLayer({ id: "mp-pc-dots", type: "circle", source: "mp-postcodes", filter: ["==", ["get", "level"], "unit"], paint: { "circle-radius": 3, "circle-color": dark ? "#e8a33d" : "#a2560f", "circle-stroke-color": halo, "circle-stroke-width": 1 } });
  map.addLayer({ id: "mp-pc-labels", type: "symbol", source: "mp-postcodes", layout: { "text-field": ["get", "label"], "text-font": font, "text-size": ["match", ["get", "level"], "area", 16, "district", 13, "sector", 12, 11], "text-offset": ["match", ["get", "level"], "unit", ["literal", [0, 0.8]], ["literal", [0, 0]]], "text-anchor": ["match", ["get", "level"], "unit", "top", "center"], "text-padding": 1 }, paint: { "text-color": dark ? "#f2c27b" : "#8a4300", "text-halo-color": halo, "text-halo-width": 1.6 } });
  mapAddMeshLayers(map, dark, halo);
  mapAddRoadsideLayers(map, dark, halo);
  map.addLayer({ id: "mp-markers", type: "circle", source: "mp-markers", paint: { "circle-radius": 7, "circle-color": "#257de0", "circle-stroke-color": "#ffffff", "circle-stroke-width": 2 } });
  map.addLayer({ id: "mp-marker-labels", type: "symbol", source: "mp-markers", layout: { "text-field": ["get", "label"], "text-font": font, "text-size": 12, "text-offset": [0, 1.2], "text-anchor": "top", "text-optional": true }, paint: { "text-color": dark ? "#9cc3f5" : "#1d4f91", "text-halo-color": halo, "text-halo-width": 1.5 } });
  map.addLayer({ id: "mp-pin", type: "circle", source: "mp-pin", paint: { "circle-radius": 8, "circle-color": "#dc3c3d", "circle-stroke-color": "#ffffff", "circle-stroke-width": 3 } });
  mapDrawMarkers();
  mapDrawPin();
  mapDrawMeasure();
  mapDrawGrid();
  mapDrawPostcodes();
  mapDrawRoadside();
  mapDrawMesh();
  // Their status may have come back before the map was ready: load now.
  mapLoadPostcodes();
  mapLoadRoadside();
  mapLoadMesh();
  $(".mp-status").textContent = "";
  mapShowStatus(null);
}

function mapShowStatus(lngLat) {
  const el = $(".mp-status");
  if (!el || !mp.map) return;
  const at = lngLat || mp.map.getCenter();
  const grid = Geo.toGrid(at.lat, at.lng);
  const parts = [
    lngLat ? "Pointer" : "Centre",
    Geo.toDecimal(at.lat, at.lng),
    Geo.toDms(at.lat, at.lng),
    ...(grid ? [Geo.gridRef(...grid, 8)] : []),
    `zoom ${mp.map.getZoom().toFixed(1)}`,
    ...(mp.grid && mp.gridStep ? [`grid ${mp.gridStep}`] : []),
  ];
  el.textContent = parts.join("  ·  ");
}

// ---- grid lines

const MP_STEPS = [10, 5, 2, 1, 0.5, 0.25, 0.1, 0.05, 0.02, 0.01, 0.005, 0.002, 0.001];

function mapDrawGrid() {
  const src = mp.map?.getSource("mp-grid");
  if (!src) return;
  if (!mp.grid) { src.setData(MP_EMPTY); mp.gridStep = null; mapShowStatus(null); return; }
  const b = mp.map.getBounds();
  const span = Math.max(b.getNorth() - b.getSouth(), (b.getEast() - b.getWest()) / 2);
  // The finest step that keeps it to about a dozen lines each way.
  const step = [...MP_STEPS].reverse().find((s) => span / s <= 12) ?? MP_STEPS[0];
  const dp = Math.max(0, -Math.floor(Math.log10(step)) + (step === 0.25 || step === 0.005 ? 1 : 0));
  const s = Math.max(-85, b.getSouth()), n = Math.min(85, b.getNorth());
  const w = Math.max(-180, b.getWest()), e = Math.min(180, b.getEast());
  const features = [];
  for (let lat = Math.ceil(s / step) * step; lat <= n; lat += step) {
    const v = +lat.toFixed(6);
    features.push({ type: "Feature", properties: { label: `${Math.abs(v).toFixed(dp)}°${v < 0 ? "S" : "N"}` }, geometry: { type: "LineString", coordinates: [[w, v], [e, v]] } });
  }
  for (let lon = Math.ceil(w / step) * step; lon <= e; lon += step) {
    const v = +lon.toFixed(6);
    features.push({ type: "Feature", properties: { label: `${Math.abs(v).toFixed(dp)}°${v < 0 ? "W" : "E"}` }, geometry: { type: "LineString", coordinates: [[v, s], [v, n]] } });
  }
  src.setData({ type: "FeatureCollection", features });
  mp.gridStep = `${step}°`;
  mapShowStatus(null);
}

// ---- markers

async function mapLoadMarkers() {
  try {
    mp.markers = (await apiGet("/api/maps/markers")).markers;
    mp.markersAt = Date.now();
    mapDrawMarkers();
  } catch { /* keep the last list */ }
}

function mapDrawMarkers() {
  mp.map?.getSource("mp-markers")?.setData({
    type: "FeatureCollection",
    features: mp.markers.map((k) => ({ type: "Feature", properties: { id: k.id, label: k.label }, geometry: { type: "Point", coordinates: [k.lon, k.lat] } })),
  });
}

function mapDrawPin() {
  mp.map?.getSource("mp-pin")?.setData(mp.pin
    ? { type: "Feature", properties: {}, geometry: { type: "Point", coordinates: [mp.pin.lon, mp.pin.lat] } }
    : MP_EMPTY);
}

// ---- click, details panel

function mapOnClick(e) {
  mapHideMenu();
  if (mp.measure?.active) { mapAddMeasurePoint(e.lngLat); return; }
  const hit = mp.map.queryRenderedFeatures(e.point, { layers: ["mp-markers", "mp-marker-labels"] })[0];
  if (hit) { mapShowMarker(hit.properties.id); return; }
  const box = [[e.point.x - 4, e.point.y - 4], [e.point.x + 4, e.point.y + 4]];
  const rs = mp.map.queryRenderedFeatures(box, { layers: MP_RS_LAYERS.filter((l) => mp.map.getLayer(l)) })[0];
  if (rs) { mapShowRoadside(mp.rsById.get(rs.properties.id)); return; }
  const node = mp.map.queryRenderedFeatures(box, { layers: MP_MESH_LAYERS.filter((l) => mp.map.getLayer(l) && l !== "mp-mesh-links") })[0];
  if (node) { mapShowMeshNode(node.properties.id); return; }
  mapShowDetails(e.lngLat.lat, e.lngLat.lng, e.point);
}

function mapPanel(html) {
  const p = $(".mp-panel");
  p.innerHTML = `<button type="button" class="mp-close" aria-label="Close">×</button>${html}`;
  p.hidden = false;
  p.querySelector(".mp-close").addEventListener("click", mapClosePanel);
  return p;
}

function mapClosePanel() {
  const p = $(".mp-panel");
  if (p) p.hidden = true;
  mp.pin = null;
  mapDrawPin();
  if (mp.measure && !mp.measure.active) { mp.measure = null; mapDrawMeasure(); }
}

function featureLines(point) {
  const box = [[point.x - 6, point.y - 6], [point.x + 6, point.y + 6]];
  const seen = new Set();
  const out = [];
  for (const f of mp.map.queryRenderedFeatures(box)) {
    if (f.source !== "openmaptiles" || !MP_LAYERS[f.sourceLayer]) continue;
    const p = f.properties || {};
    const name = p["name:latin"] || p.name || p["name:en"] || "";
    const what = (p.subclass && p.subclass !== p.class ? p.subclass : p.class || "").replace(/_/g, " ");
    const named = Boolean(name || p.ref || p.housenumber);
    const extra = [];
    if (p.ref) extra.push(p.ref);
    if (p.housenumber) extra.push(`No. ${p.housenumber}`);
    if (p.ele !== undefined) extra.push(`${p.ele} m (${p.ele_ft ?? Math.round(p.ele * 3.28084)} ft) high`);
    if (p.brunnel) extra.push(p.brunnel);
    if (p.oneway === 1) extra.push("one way");
    if (p.surface) extra.push(`${p.surface} surface`);
    if (p.admin_level !== undefined && f.sourceLayer === "boundary") extra.push(`admin level ${p.admin_level}`);
    if (p.render_height && f.sourceLayer === "building") extra.push(`${p.render_height} m tall`);
    if (p.iata || p.icao) extra.push([p.iata, p.icao].filter(Boolean).join(" / "));
    if (!name && !extra.length && !what) continue;
    // Unnamed pieces of the same kind (road segments, buildings) once each.
    const key = named ? `${f.sourceLayer}|${name}|${what}|${extra.join()}` : `${f.sourceLayer}|${what}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ layer: f.sourceLayer, name, what, extra, named });
  }
  out.sort((x, y) => (y.named - x.named) || MP_ORDER.indexOf(x.layer) - MP_ORDER.indexOf(y.layer));
  return out.slice(0, 14);
}

function mapShowDetails(lat, lon, point, title = null) {
  mp.pin = { lat, lon };
  mapDrawPin();
  const pt = point || mp.map.project([lon, lat]);
  const feats = featureLines(pt);
  const list = feats.length
    ? `<ul class="mp-feats">${feats.map((f) => `<li><span class="mp-kind">${esc(MP_LAYERS[f.layer])}${f.what ? ` · ${esc(f.what)}` : ""}</span>
        ${f.name ? `<b>${esc(f.name)}</b>` : ""}${f.extra.length ? ` <span class="muted">${esc(f.extra.join(" · "))}</span>` : ""}</li>`).join("")}</ul>`
    : `<p class="muted">Nothing named right here${mp.map.getZoom() < 13 ? "; zoom in for streets and buildings" : ""}.</p>`;
  const p = mapPanel(`<h4>${esc(title || "This point")}</h4>${coordTable(lat, lon)}<div class="mp-pcnear"></div><div class="mp-rsnear"></div><div class="mp-meshnear"></div>
    <h4>What's here</h4>${list}
    <div class="mp-actions">
      ${canMark() ? `<button type="button" class="btn" data-act="mark">Add marker…</button>` : ""}
      <button type="button" class="btn" data-act="measure">Measure from here</button>
    </div>
    <div class="mp-form"></div>`);
  p.querySelector("[data-act=measure]").addEventListener("click", () => mapStartMeasure(lat, lon));
  p.querySelector("[data-act=mark]")?.addEventListener("click", () => mapMarkerForm(lat, lon));
  mapRoadsideNearby(lat, lon, p);
  mapMeshNearby(lat, lon, p);
  mapNearestPostcode(lat, lon).then((near) => {
    const slot = p.querySelector(".mp-pcnear");
    if (!near || !slot || mp.pin?.lat !== lat || mp.pin?.lon !== lon) return;
    slot.innerHTML = `<dl class="mp-coords"><dt>Postcode</dt><dd><span><b class="mono">${esc(near.label)}</b>
      <span class="muted">${near.metres < 15 ? "here" : `nearest, ${esc(fmtDistance(near.metres))} away`}</span></span>
      <button type="button" class="btn mini" data-mp-copy="${esc(near.label)}" title="Copy">Copy</button></dd></dl>`;
  });
}

function mapMarkerForm(lat, lon) {
  if (!$(".mp-panel") || $(".mp-panel").hidden) mapShowDetails(lat, lon);
  const slot = $(".mp-panel .mp-form");
  slot.innerHTML = `<form class="mp-mark">
    <label><span>Label</span><input name="label" maxlength="80" required></label>
    <label><span>Note <span class="muted">(optional)</span></span><textarea name="note" rows="2" maxlength="1000"></textarea></label>
    <div class="mp-actions"><button type="submit" class="btn primary">Save marker</button> <span class="mp-msg" role="status"></span></div>
    <p class="muted">Everyone who can see the dashboard sees markers.</p>
  </form>`;
  const f = slot.querySelector("form");
  f.label.focus();
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const msg = f.querySelector(".mp-msg");
    try {
      await apiSend("POST", "/api/maps/markers", { lat, lon, label: f.label.value, note: f.note.value });
      await mapLoadMarkers();
      slot.innerHTML = `<p class="good-text">Marker saved.</p>`;
    } catch (err) {
      msg.textContent = err.message;
      msg.className = "mp-msg warn-text";
    }
  });
}

function mapShowMarker(id) {
  const k = mp.markers.find((x) => x.id === id);
  if (!k) return;
  mp.pin = null;
  mapDrawPin();
  const p = mapPanel(`<h4>${esc(k.label)}</h4>
    ${k.note ? `<p class="mp-note">${esc(k.note)}</p>` : ""}
    ${coordTable(k.lat, k.lon)}
    <p class="muted">Added ${esc(fmtAgo(k.created))}${k.created_by ? ` by ${esc(k.created_by)}` : ""}</p>
    <div class="mp-actions">
      <button type="button" class="btn" data-act="here">What's here?</button>
      <button type="button" class="btn" data-act="measure">Measure from here</button>
      ${canMark() ? `<button type="button" class="btn" data-act="del">Delete marker</button>` : ""}
    </div><div class="mp-msg" role="status"></div>`);
  p.querySelector("[data-act=here]").addEventListener("click", () => mapShowDetails(k.lat, k.lon));
  p.querySelector("[data-act=measure]").addEventListener("click", () => mapStartMeasure(k.lat, k.lon));
  const del = p.querySelector("[data-act=del]");
  del?.addEventListener("click", () => confirmClick(del, async () => {
    try {
      await apiSend("DELETE", `/api/maps/markers/${k.id}`);
      await mapLoadMarkers();
      mapClosePanel();
    } catch (err) {
      p.querySelector(".mp-msg").innerHTML = `<span class="warn-text">${esc(err.message)}</span>`;
    }
  }));
}

// ---- right-click menu

function mapShowMenu(e) {
  const menu = $(".mp-menu");
  const { lat, lng } = e.lngLat;
  const grid = Geo.toGrid(lat, lng);
  const items = [
    ["here", "What's here?"],
    ["copy", `Copy ${Geo.toDecimal(lat, lng)}`],
    ...(grid ? [["copygrid", `Copy ${Geo.gridRef(...grid)}`]] : []),
    ...(grid && mp.pcStatus?.loaded ? [["copypc", "Copy nearest postcode…"]] : []),
    ["measure", mp.measure?.active ? "Add measuring point" : "Measure distance from here"],
    ...(canMark() ? [["mark", "Add a marker here…"]] : []),
    ["centre", "Centre the map here"],
    ["zoom", "Zoom in here"],
  ];
  menu.innerHTML = items.map(([k, label]) => `<button type="button" role="menuitem" data-k="${k}">${esc(label)}</button>`).join("");
  menu.hidden = false;
  const wrap = $(".mp-wrap").getBoundingClientRect();
  const x = Math.min(e.point.x, wrap.width - menu.offsetWidth - 4), y = Math.min(e.point.y, wrap.height - menu.offsetHeight - 4);
  menu.style.left = `${Math.max(0, x)}px`;
  menu.style.top = `${Math.max(0, y)}px`;
  menu.querySelector("button").focus();
  // Look the postcode up now, so the copy happens within the click.
  menu.dataset.pc = "";
  const pcItem = menu.querySelector("[data-k=copypc]");
  if (pcItem) {
    pcItem.disabled = true;
    mapNearestPostcode(lat, lng).then((near) => {
      if (!near) { pcItem.textContent = "No postcode nearby"; return; }
      menu.dataset.pc = near.label;
      pcItem.textContent = `Copy ${near.label}${near.metres < 15 ? "" : ` (nearest, ${fmtDistance(near.metres)})`}`;
      pcItem.disabled = false;
    });
  }
  menu.onclick = (ev) => {
    const k = ev.target.closest("button")?.dataset.k;
    if (!k) return;
    mapHideMenu();
    if (k === "here") mapShowDetails(lat, lng, e.point);
    else if (k === "copy") copyText(Geo.toDecimal(lat, lng));
    else if (k === "copygrid") copyText(Geo.gridRef(...grid));
    else if (k === "copypc") copyText(menu.dataset.pc || "");
    else if (k === "measure") (mp.measure?.active ? mapAddMeasurePoint(e.lngLat) : mapStartMeasure(lat, lng));
    else if (k === "mark") mapMarkerForm(lat, lng);
    else if (k === "centre") mp.map.easeTo({ center: [lng, lat] });
    else if (k === "zoom") mp.map.easeTo({ center: [lng, lat], zoom: Math.min(19, mp.map.getZoom() + 2) });
  };
}

function mapHideMenu() {
  const menu = $(".mp-menu");
  if (menu) menu.hidden = true;
}

// ---- measuring

function mapStartMeasure(lat, lon) {
  mp.measure = { active: true, points: [[lon, lat]], live: null };
  mp.map.doubleClickZoom.disable();
  mp.map.getCanvas().style.cursor = "crosshair";
  if (!mp.onMeasureMove) {
    mp.onMeasureMove = (e) => {
      if (!mp.measure?.active) return;
      mp.measure.live = [e.lngLat.lng, e.lngLat.lat];
      mapDrawMeasure();
    };
    mp.map.on("mousemove", mp.onMeasureMove);
  }
  mapDrawMeasure();
}

function mapAddMeasurePoint(lngLat) {
  mp.measure.points.push([lngLat.lng, lngLat.lat]);
  mapDrawMeasure();
}

function mapEndMeasure() {
  if (!mp.measure) return;
  mp.measure.active = false;
  mp.measure.live = null;
  mp.map.getCanvas().style.cursor = "";
  setTimeout(() => mp.map?.doubleClickZoom.enable(), 0);
  mapDrawMeasure();
}

function mapDrawMeasure() {
  const src = mp.map?.getSource("mp-measure");
  if (!src) return;
  const m = mp.measure;
  if (!m) { src.setData(MP_EMPTY); return; }
  const pts = m.live ? [...m.points, m.live] : m.points;
  src.setData({
    type: "FeatureCollection",
    features: [
      ...(pts.length > 1 ? [{ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: pts } }] : []),
      ...m.points.map((c) => ({ type: "Feature", properties: {}, geometry: { type: "Point", coordinates: c } })),
    ],
  });
  let total = 0;
  const legs = [];
  for (let i = 1; i < pts.length; i++) {
    const [lo1, la1] = pts[i - 1], [lo2, la2] = pts[i];
    const d = Geo.distance(la1, lo1, la2, lo2);
    total += d;
    legs.push({ d, b: Geo.bearing(la1, lo1, la2, lo2) });
  }
  const last = legs[legs.length - 1];
  const [lo0, la0] = m.points[0];
  const p = mapPanel(`<h4>${m.active ? "Measuring" : "Measured"}</h4>
    <dl class="mp-coords">
      <dt>Total</dt><dd><b>${legs.length ? esc(fmtDistance(total)) : "—"}</b></dd>
      ${last ? `<dt>${m.active && m.live ? "To pointer" : "Last leg"}</dt><dd>${esc(fmtDistance(last.d))}, bearing ${Math.round(last.b)}°</dd>` : ""}
      <dt>Points</dt><dd>${m.points.length}</dd>
      <dt>From</dt><dd class="mono">${esc(Geo.toDecimal(la0, lo0))}</dd>
    </dl>
    <p class="muted">${m.active ? "Click to add points. Double-click or Esc to finish." : "Straight-line (great-circle) distances."}</p>
    <div class="mp-actions">
      ${m.active ? `<button type="button" class="btn" data-act="end">Finish</button>` : ""}
      ${m.active && m.points.length > 1 ? `<button type="button" class="btn" data-act="undo">Undo last point</button>` : ""}
      <button type="button" class="btn" data-act="clear">Clear</button>
    </div>`);
  p.querySelector("[data-act=end]")?.addEventListener("click", mapEndMeasure);
  p.querySelector("[data-act=undo]")?.addEventListener("click", () => { mp.measure.points.pop(); mapDrawMeasure(); });
  p.querySelector("[data-act=clear]").addEventListener("click", () => {
    mapEndMeasure();
    mp.measure = null;
    mapDrawMeasure();
    mapClosePanel();
  });
}

// ---- go to

async function mapGoto(text) {
  const out = $(".mp-results");
  out.innerHTML = "";
  const q = text.trim();
  if (!q || !mp.map) return;
  const at = Geo.parse(q);
  if (at) { mapFlyTo(at.lat, at.lon, at.zoom); return; }
  if (mp.pcStatus?.loaded && /^[A-Za-z]{1,2}(\d[\dA-Za-z]?(\s*\d([A-Za-z]{2})?)?)?$/.test(q)) {
    try {
      const f = (await apiGet(`/api/maps/postcodes/find?q=${enc(q)}`)).found;
      if (f) {
        const [lat, lon] = Geo.fromGrid(f.e, f.n);
        const zoom = { unit: 17, sector: 15, district: 13, area: 10 }[f.level];
        mapFlyTo(lat, lon, zoom, f.level === "unit" ? f.label : `${f.label} (postcode ${f.level}, ${f.units.toLocaleString("en-GB")} postcodes)`);
        return;
      }
    } catch { /* fall through to the place search */ }
  }
  out.innerHTML = `<span class="muted">Searching ${esc(mp.chosen.title)} for “${esc(q)}”…</span>`;
  let places;
  try {
    places = (await apiGet(`/api/maps/${enc(mp.chosen.node)}/${enc(mp.chosen.book)}/search?q=${enc(q)}`)).places;
  } catch (err) {
    out.innerHTML = `<span class="warn-text">${esc(err.message)}</span>`;
    return;
  }
  if (!places.length) {
    out.innerHTML = `<span class="muted">No place called “${esc(q)}” in ${esc(mp.chosen.title)}. The map's search knows towns, villages and districts, not streets; coordinates and grid references work too.</span>`;
    return;
  }
  out.innerHTML = `<div class="mp-places">${places.map((p, i) => `<button type="button" class="btn mini" data-i="${i}">${esc(p.label)}</button>`).join("")}</div>`;
  out.querySelectorAll("[data-i]").forEach((b) => b.addEventListener("click", () => {
    const p = places[Number(b.dataset.i)];
    mapFlyTo(p.lat, p.lon, Math.max(p.zoom, 12), p.label);
  }));
  mapFlyTo(places[0].lat, places[0].lon, Math.max(places[0].zoom, 12), places[0].label);
}

function mapFlyTo(lat, lon, zoom, title = null) {
  mapHideMenu();
  const token = (mp.flyToken = (mp.flyToken || 0) + 1);
  mp.map.once("moveend", () => {
    if (token !== mp.flyToken) return;
    mapShowDetails(lat, lon, null, title);
    // Name what's there again once the new view's tiles have drawn.
    mp.map.once("idle", () => {
      if (token === mp.flyToken && mp.pin?.lat === lat && mp.pin?.lon === lon) mapShowDetails(lat, lon, null, title);
    });
  });
  mp.map.flyTo({ center: [lon, lat], zoom, essential: true });
}

// ---- postcodes (Code-Point Open, kept on the hub)

// Which postcodes to show at a zoom: units close in, then sectors, districts
// and areas as the view widens.
const MP_PC_ATTR = "Postcodes: contains OS data © Crown copyright and database right; contains Royal Mail data © Royal Mail copyright and database right";
const mapPcLevel = (z) => (z >= 15 ? "unit" : z >= 12.5 ? "sector" : z >= 9 ? "district" : "area");

// ---- the map Pi: where markers and layers live, and moving them

async function mapHostStatus() {
  try {
    mp.host = await apiGet("/api/maps/host");
  } catch (err) {
    mp.host = { error: err.message };
  }
  const was = mp.hostMoving;
  mp.hostMoving = ["preparing", "copying", "finishing"].includes(mp.host?.move?.status);
  mapHostBar();
  clearTimeout(mp.hostPoll);
  if (mp.hostMoving) {
    mp.hostPoll = setTimeout(() => { if (current?.kind === "map") mapHostStatus(); }, 2000);
  } else if (was) {
    // Finished: the layers may now come from another Pi.
    mapLoadMarkers();
    mapPostcodeStatus();
    mapRoadsideStatus();
    mapMeshStatus();
  }
}

function mapHostBar() {
  const el = $(".mp-host");
  const sum = $(".mp-host-sum");
  if (!el) return;
  const h = mp.host || {};
  const admin = isAdmin();
  const mv = h.move || {};
  sum.innerHTML = h.node ? `Map Pi: ${esc(h.node)}` : `Map Pi: <span class="warn-text">none</span>`;
  if (h.error) {
    el.innerHTML = `<p class="warn-text">${esc(h.error)}</p>`;
    return;
  }
  const parts = [];
  if (!h.node) {
    parts.push(`<p>No Pi has the <a href="#/catalogue/map">Map</a> item yet, so there's nowhere to keep markers, postcodes, road features or LoRa nodes. Install it on the Pi that should hold the map (with the Kiwix server, for the map itself).</p>`);
  } else {
    const info = h.info;
    const sizes = info?.sizes ? Object.values(info.sizes).reduce((a, b) => a + b, 0) : 0;
    parts.push(`<p>Markers and layers live on <b>${esc(h.node)}</b>${info ? `: ${info.markers.toLocaleString("en-GB")} marker${info.markers === 1 ? "" : "s"}, ${fmtBytes(sizes)} of layers` : ""}.</p>`);
    if (h.problem) parts.push(`<p class="warn-text">${esc(h.problem)}</p>`);
    const others = (h.hosts || []).filter((n) => n !== h.node);
    if (admin && others.length && !mp.hostMoving) {
      parts.push(`<p class="muted">Also with the Map item: ${others.map(esc).join(", ")}. Use one of them as it stands, without copying anything:
        <select class="mp-host-use">${others.map((n) => `<option>${esc(n)}</option>`).join("")}</select>
        <button type="button" class="btn small" data-host="use">Use it</button></p>`);
    }
  }
  const lg = h.legacy || {};
  if (lg.available) {
    const what = [lg.markers ? `${lg.markers} marker${lg.markers === 1 ? "" : "s"}` : "",
      ...Object.entries(lg.sizes || {}).map(([n, s]) => `${n.replace(".db", "")} ${fmtBytes(s)}`)].filter(Boolean).join(", ");
    parts.push(`<p>The hub still holds the map data from before the Map item (${esc(what)}).${h.node
      ? (admin ? ` Bring it to ${esc(h.node)}? It replaces what's there.` : " An admin can bring it to the map Pi here.")
      : " It can go to the first map Pi once one is installed."}</p>`);
    if (h.node && admin && !mp.hostMoving) parts.push(`<button type="button" class="btn small primary" data-host="move" data-target="${esc(h.node)}">Bring it to ${esc(h.node)}</button>`);
  }
  if (h.node && admin && !mp.hostMoving) {
    const targets = (h.hosts || []).filter((n) => n !== h.node);
    parts.push(targets.length
      ? `<p><b>Move the map</b> to another Pi: its markers, layers and map ZIM files are copied over the LAN and checked, then the page switches to it.
          <select class="mp-host-to">${targets.map((n) => `<option>${esc(n)}</option>`).join("")}</select>
          <button type="button" class="btn small" data-host="move">Move…</button></p>`
      : `<p class="muted">To move the map to another Pi, install the <a href="#/catalogue/map">Map</a> item there first (and the <a href="#/catalogue/kiwix">Kiwix server</a>, if this map Pi has map ZIM files).</p>`);
  }
  if (mp.hostConfirm) {
    const { target } = mp.hostConfirm;
    const source = h.node && h.node !== target ? h.node : "the hub";
    parts.push(`<div class="mp-host-confirm"><p>Copy the map from <b>${esc(source)}</b> to <b>${esc(target)}</b>? It replaces any map data already on ${esc(target)}. ${esc(source)} takes no new markers or fetches until it's done, and keeps its copy until you remove its Map item.</p>
      <button type="button" class="btn small primary" data-host="go">Move</button> <button type="button" class="btn small" data-host="no">Cancel</button></div>`);
  }
  if (mv.status && mv.status !== "idle") {
    const pct = mv.bytes_total ? Math.min(100, Math.round((mv.bytes_done || 0) * 100 / mv.bytes_total)) : null;
    const head = mp.hostMoving
      ? `Moving the map from ${esc(mv.source)} to ${esc(mv.target)}: ${esc(mv.step || "working")}…${pct !== null && mv.status === "copying" ? ` ${pct}% of ${fmtBytes(mv.bytes_total)}` : ""}`
      : mv.status === "success" ? `<span class="good-text">Moved the map from ${esc(mv.source)} to ${esc(mv.target)}.</span>${mv.source !== "hub" ? ` Remove the Map item from ${esc(mv.source)} once you're happy.` : ""}`
        : `<span class="warn-text">Moving the map to ${esc(mv.target)} ${mv.status === "stopped" ? "was stopped" : "failed"}: ${esc(mv.error || "")}</span> The map stays on ${esc(mv.source)}; moving again resumes the copy.`;
    parts.push(`<div class="mp-host-move"><p>${head}</p>${pct !== null && mp.hostMoving ? `<progress max="100" value="${pct}"></progress>` : ""}
      ${mp.hostMoving && admin ? `<button type="button" class="btn small" data-host="stop">Stop</button>` : ""}
      ${(mv.log || []).length ? `<details><summary class="muted">Log</summary><pre class="mono">${esc(mv.log.join("\n"))}</pre></details>` : ""}</div>`);
  }
  el.innerHTML = parts.join("");
  const act = async (fn) => {
    try {
      await fn();
    } catch (err) {
      el.insertAdjacentHTML("beforeend", `<p class="warn-text">${esc(err.message)}</p>`);
      return;
    }
    mapHostStatus();
  };
  el.querySelectorAll("[data-host]").forEach((b) => b.addEventListener("click", () => {
    const what = b.dataset.host;
    if (what === "move") {
      mp.hostConfirm = { target: b.dataset.target || el.querySelector(".mp-host-to")?.value };
      mapHostBar();
    } else if (what === "no") {
      mp.hostConfirm = null;
      mapHostBar();
    } else if (what === "go") {
      const target = mp.hostConfirm.target;
      mp.hostConfirm = null;
      b.disabled = true;
      act(() => apiSend("POST", "/api/maps/host/move", { target }));
    } else if (what === "stop") {
      b.disabled = true;
      act(() => apiSend("POST", "/api/maps/host/move/cancel"));
    } else if (what === "use") {
      b.disabled = true;
      act(async () => {
        await apiSend("POST", "/api/maps/host/use", { node: el.querySelector(".mp-host-use").value });
        mp.hostMoving = true; // reload the layers from it once the status is back
      });
    }
  }));
}

async function mapPostcodeStatus() {
  try {
    mp.pcStatus = await apiGet("/api/maps/postcodes");
  } catch {
    mp.pcStatus = null;
  }
  mapPostcodeBar();
  if (mp.pcStatus?.updating) {
    clearTimeout(mp.pcPoll);
    mp.pcPoll = setTimeout(() => { if (current?.kind === "map") mapPostcodeStatus(); }, 3000);
  } else {
    mapLoadPostcodes();
  }
}

function mapPostcodeBar() {
  const bar = $(".mp-pcbar");
  if (!bar) return;
  const st = mp.pcStatus;
  const admin = isAdmin();
  let html = "";
  if (st?.updating) {
    html = `<span class="muted">Postcodes: ${esc(st.step || "working")}…</span>`;
  } else if (mp.pcOn && st && !st.loaded) {
    html = admin
      ? `<span>Postcodes aren't on the map Pi yet. Fetch Great Britain's postcodes (about 1.7 million points, a 14 MB download) from Ordnance Survey's free Code-Point Open?</span>
         <button type="button" class="btn small primary" data-pc="fetch">Fetch postcodes</button>`
      : `<span class="muted">Postcodes aren't on the map Pi yet: an admin can fetch them here.</span>`;
  } else if (mp.pcOn && st?.loaded) {
    const rm = st.royal_mail_date ? `${st.royal_mail_date.slice(0, 4)}-${st.royal_mail_date.slice(4, 6)}-${st.royal_mail_date.slice(6)}` : "";
    html = `<span class="muted">Postcodes: Code-Point Open ${esc(st.version)}${rm ? ` (Royal Mail ${esc(rm)})` : ""} · ${st.units.toLocaleString("en-GB")} in Great Britain · points, not boundaries${mp.pcMore ? " · zoom in to see them all" : ""}</span>
      ${admin ? `<button type="button" class="btn small" data-pc="fetch" title="Ordnance Survey updates Code-Point Open every quarter">Fetch again</button>` : ""}`;
  }
  if (st?.error && !st.updating) html += ` <span class="warn-text">Last fetch failed: ${esc(st.error)}</span>`;
  bar.innerHTML = html;
  const btn = bar.querySelector("[data-pc=fetch]");
  btn?.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      await apiSend("POST", "/api/maps/postcodes/update");
    } catch (err) {
      bar.insertAdjacentHTML("beforeend", ` <span class="warn-text">${esc(err.message)}</span>`);
    }
    mapPostcodeStatus();
  });
}

function mapGridBox() {
  const b = mp.map.getBounds();
  // Clamp to around Great Britain, then take the grid box round the corners.
  const lat = (v) => Math.min(61, Math.max(49.8, v)), lon = (v) => Math.min(2, Math.max(-8.7, v));
  if (b.getNorth() < 49.8 || b.getSouth() > 61 || b.getEast() < -8.7 || b.getWest() > 2) return null;
  const pts = [[b.getSouth(), b.getWest()], [b.getSouth(), b.getEast()], [b.getNorth(), b.getWest()], [b.getNorth(), b.getEast()],
    [b.getSouth(), (b.getWest() + b.getEast()) / 2], [b.getNorth(), (b.getWest() + b.getEast()) / 2]]
    .map(([la, lo]) => Geo.toGridAny(lat(la), lon(lo)));
  const es = pts.map((p) => p[0]), ns = pts.map((p) => p[1]);
  return [Math.min(...es), Math.min(...ns), Math.max(...es), Math.max(...ns)].map(Math.round);
}

async function mapLoadPostcodes() {
  const src = mp.map?.getSource("mp-postcodes");
  if (!src) return;
  if (!mp.pcOn || !mp.pcStatus?.loaded) {
    mp.pcPoints = [];
    mapDrawPostcodes();
    return;
  }
  const box = mapGridBox();
  if (!box) { mp.pcPoints = []; mapDrawPostcodes(); return; }
  const level = mapPcLevel(mp.map.getZoom());
  const token = (mp.pcToken = (mp.pcToken || 0) + 1);
  try {
    const [e1, n1, e2, n2] = box;
    const d = await apiGet(`/api/maps/postcodes/within?level=${level}&e1=${e1}&n1=${n1}&e2=${e2}&n2=${n2}`);
    if (token !== mp.pcToken) return;
    mp.pcPoints = d.points.map(([label, e, n]) => {
      const [la, lo] = Geo.fromGrid(e, n);
      return { type: "Feature", properties: { label, level }, geometry: { type: "Point", coordinates: [lo, la] } };
    });
    const more = Boolean(d.more);
    if (more !== Boolean(mp.pcMore)) { mp.pcMore = more; mapPostcodeBar(); }
  } catch {
    return;
  }
  mapDrawPostcodes();
}

function mapDrawPostcodes() {
  const map = mp.map;
  if (!map?.getSource("mp-postcodes")) return;
  map.getSource("mp-postcodes").setData({ type: "FeatureCollection", features: mp.pcOn ? mp.pcPoints || [] : [] });
  // Hidden layers leave the source unused, which also drops OS's credit.
  for (const id of ["mp-pc-dots", "mp-pc-labels"]) map.setLayoutProperty(id, "visibility", mp.pcOn ? "visible" : "none");
}

// The nearest postcode unit to a point, or null (none loaded, or none near).
async function mapNearestPostcode(lat, lon) {
  if (!mp.pcStatus?.loaded) return null;
  const g = Geo.toGrid(lat, lon);
  if (!g) return null;
  try {
    const near = (await apiGet(`/api/maps/postcodes/nearest?e=${Math.round(g[0])}&n=${Math.round(g[1])}`)).nearest;
    return near ? { ...near, metres: Math.hypot(near.e - g[0], near.n - g[1]) } : null;
  } catch {
    return null;
  }
}

// ---- traffic lights and cameras (OpenStreetMap, kept on the hub)

const MP_RS_ATTR = 'Road features © <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors';
// Kind -> name, the zoom it shows from (they're dense), and its swatch.
const MP_RS = {
  traffic_signals: { name: "Traffic lights", minZoom: 13, swatch: "mp-sw-signals" },
  speed_camera: { name: "Speed cameras", one: "Speed camera", minZoom: 8, swatch: "mp-sw-speed" },
  red_light_camera: { name: "Red-light cameras", one: "Red-light camera", minZoom: 8, swatch: "mp-sw-red" },
  anpr: { name: "ANPR (number-plate) cameras", one: "ANPR (number-plate) camera", minZoom: 10, swatch: "mp-sw-anpr" },
  cctv: { name: "CCTV cameras", one: "CCTV camera", minZoom: 13, swatch: "mp-sw-cctv" },
};
const MP_RS_LAYERS = ["mp-rs-signals", "mp-rs-cctv", "mp-rs-anpr", "mp-rs-anpr-t", "mp-rs-speed", "mp-rs-speed-t", "mp-rs-red", "mp-rs-red-t"];
mp.rsOn = new Set();
mp.rsById = new Map();

function mapAddRoadsideLayers(map, dark, halo) {
  const kind = (k) => ["==", ["get", "kind"], k];
  const bold = ["Noto Sans Bold"];
  map.addLayer({ id: "mp-rs-signals", type: "circle", source: "mp-roadside", filter: kind("traffic_signals"), paint: { "circle-radius": ["interpolate", ["linear"], ["zoom"], 13, 2.5, 17, 5], "circle-color": "#1a1a1a", "circle-stroke-color": "#f5b400", "circle-stroke-width": 1.5 } });
  map.addLayer({ id: "mp-rs-cctv", type: "circle", source: "mp-roadside", filter: kind("cctv"), paint: { "circle-radius": ["interpolate", ["linear"], ["zoom"], 13, 3, 17, 5], "circle-color": "#1e88e5", "circle-stroke-color": halo, "circle-stroke-width": 1 } });
  map.addLayer({ id: "mp-rs-anpr", type: "circle", source: "mp-roadside", filter: kind("anpr"), paint: { "circle-radius": 7, "circle-color": "#7b1fa2", "circle-stroke-color": halo, "circle-stroke-width": 1.5 } });
  map.addLayer({ id: "mp-rs-anpr-t", type: "symbol", source: "mp-roadside", filter: kind("anpr"), layout: { "text-field": "A", "text-font": bold, "text-size": 10, "text-allow-overlap": true }, paint: { "text-color": "#ffffff" } });
  map.addLayer({ id: "mp-rs-speed", type: "circle", source: "mp-roadside", filter: kind("speed_camera"), paint: { "circle-radius": 9, "circle-color": "#ffffff", "circle-stroke-color": "#d32f2f", "circle-stroke-width": 3 } });
  map.addLayer({ id: "mp-rs-speed-t", type: "symbol", source: "mp-roadside", filter: kind("speed_camera"), layout: { "text-field": ["get", "limit"], "text-font": bold, "text-size": 9, "text-allow-overlap": true }, paint: { "text-color": "#111111" } });
  map.addLayer({ id: "mp-rs-red", type: "circle", source: "mp-roadside", filter: kind("red_light_camera"), paint: { "circle-radius": 9, "circle-color": "#d32f2f", "circle-stroke-color": dark ? "#191919" : "#ffffff", "circle-stroke-width": 2 } });
  map.addLayer({ id: "mp-rs-red-t", type: "symbol", source: "mp-roadside", filter: kind("red_light_camera"), layout: { "text-field": "RL", "text-font": bold, "text-size": 8, "text-allow-overlap": true }, paint: { "text-color": "#ffffff" } });
}

async function mapRoadsideStatus() {
  try {
    mp.rsStatus = await apiGet("/api/maps/roadside");
  } catch {
    mp.rsStatus = null;
  }
  mapRoadsideBar();
  if (mp.rsStatus?.updating) {
    clearTimeout(mp.rsPoll);
    mp.rsPoll = setTimeout(() => { if (current?.kind === "map") mapRoadsideStatus(); }, 3000);
  } else {
    mapLoadRoadside();
  }
}

// Whether the open map's area has been fetched (all of it inside one fetch).
function mapRoadsideCovered() {
  const b = mp.bounds;
  if (!b || !mp.rsStatus) return false;
  return mp.rsStatus.areas.some((a) => a.bbox[0] <= b[0][0] + 1e-6 && a.bbox[1] <= b[0][1] + 1e-6 && a.bbox[2] >= b[1][0] - 1e-6 && a.bbox[3] >= b[1][1] - 1e-6);
}

function mapRoadsideBar() {
  const el = $(".mp-rs");
  if (!el) return;
  const st = mp.rsStatus;
  const z = mp.map ? mp.map.getZoom() : 0;
  const boxes = Object.entries(MP_RS).map(([k, d]) => `<label class="wf-inline"><input type="checkbox" data-rs="${k}" ${mp.rsOn.has(k) ? "checked" : ""}>
      <span class="mp-sw ${d.swatch}"></span> ${esc(d.name)} <span class="muted">${st?.loaded ? st.totals[k].toLocaleString("en-GB") : ""}${mp.rsOn.has(k) && z < d.minZoom ? ` · zoom in (${d.minZoom}+)` : ""}</span></label>`).join("");
  let foot = "";
  const covered = mapRoadsideCovered();
  if (st?.updating) {
    foot = `<p class="muted">${esc(st.step || "working")}…</p>`;
  } else if (st) {
    const last = st.areas.length ? st.areas[st.areas.length - 1] : null;
    foot = `<p class="muted">${st.loaded
      ? `From OpenStreetMap${last?.osm_base ? `, as of ${esc(last.osm_base.slice(0, 10))}` : ""}; mapped by volunteers, so not complete (CCTV and ANPR least of all) and not an official list.${covered ? "" : " This map's area hasn't been fetched yet."}`
      : "Not on the map Pi yet: they come from OpenStreetMap, fetched once for this map's area (a few minutes; about 25 MB for the UK)."}</p>`;
    if (isAdmin() && mp.bounds) foot += `<button type="button" class="btn small ${covered ? "" : "primary"}" data-rs-fetch>${covered ? "Fetch again" : "Fetch for this map"}</button>`;
    else if (!covered) foot += `<p class="muted">An admin can fetch them here.</p>`;
  }
  if (st?.error && !st.updating) foot += `<p class="warn-text">Last fetch failed: ${esc(st.error)}</p>`;
  el.innerHTML = `<div class="mp-rs-kinds">${boxes}</div>${foot}`;
  el.querySelectorAll("[data-rs]").forEach((b) => b.addEventListener("change", () => {
    if (b.checked) mp.rsOn.add(b.dataset.rs); else mp.rsOn.delete(b.dataset.rs);
    localStorage.setItem("pimon.map.roadside", JSON.stringify([...mp.rsOn]));
    mapRoadsideBar();
    mapLoadRoadside();
  }));
  const fetchBtn = el.querySelector("[data-rs-fetch]");
  fetchBtn?.addEventListener("click", async () => {
    fetchBtn.disabled = true;
    const [[w, s], [e, n]] = mp.bounds;
    try {
      await apiSend("POST", "/api/maps/roadside/update", { s, w, n, e });
    } catch (err) {
      el.insertAdjacentHTML("beforeend", `<p class="warn-text">${esc(err.message)}</p>`);
      return;
    }
    mapRoadsideStatus();
  });
}

async function mapLoadRoadside() {
  if (!mp.map?.getSource("mp-roadside")) return;
  const z = mp.map.getZoom();
  const kinds = [...mp.rsOn].filter((k) => z >= MP_RS[k].minZoom);
  mapRoadsideBar();
  if (!kinds.length || !mp.rsStatus?.loaded) { mp.rsFeatures = []; mapDrawRoadside(); return; }
  const b = mp.map.getBounds();
  const token = (mp.rsToken = (mp.rsToken || 0) + 1);
  try {
    const d = await apiGet(`/api/maps/roadside/within?kinds=${kinds.join(",")}&s=${b.getSouth().toFixed(5)}&w=${b.getWest().toFixed(5)}&n=${b.getNorth().toFixed(5)}&e=${b.getEast().toFixed(5)}`);
    if (token !== mp.rsToken) return;
    mp.rsById = new Map(d.features.map((f) => [f.id, f]));
    mp.rsFeatures = d.features.map((f) => ({
      type: "Feature",
      properties: { id: f.id, kind: f.kind, limit: (f.tags.maxspeed || "").replace(/\s*mph$/i, "") },
      geometry: { type: "Point", coordinates: [f.lon, f.lat] },
    }));
  } catch {
    return;
  }
  mapDrawRoadside();
}

function mapDrawRoadside() {
  mp.map?.getSource("mp-roadside")?.setData({ type: "FeatureCollection", features: mp.rsFeatures || [] });
}

const COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
function fmtDirection(v) {
  const n = Number(v);
  return v !== "" && Number.isFinite(n) ? `${v}° (${COMPASS[Math.round(((n % 360) + 360) % 360 / 22.5) % 16]})` : v;
}

function roadsideRows(f) {
  const t = f.tags || {};
  const rows = [];
  const add = (k, v) => { if (v) rows.push([k, v]); };
  add("Limit", t.maxspeed);
  if (t.enforcement === "average_speed") add("Checks", "average speed (part of a section)");
  add("Also", t.also);
  add("Facing", fmtDirection(t["camera:direction"] || t.direction || ""));
  add("Camera", t["camera:type"]);
  add("Mounted on", t["camera:mount"]);
  add("Watching", t["surveillance:zone"]);
  add("Where", t.surveillance);
  add("Operator", t.operator);
  add("Reference", t.ref);
  add("Name", t.name);
  add("Crossing", t.crossing);
  add("Button", t.button_operated === "yes" ? "push button" : t.button_operated === "no" ? "no button" : "");
  add("Sound", t["traffic_signals:sound"]);
  add("Description", t.description || t.note);
  add("Last checked", t.check_date || t["survey:date"]);
  return rows;
}

function mapShowRoadside(f) {
  if (!f) return;
  mp.pin = null;
  mapDrawPin();
  const d = MP_RS[f.kind];
  const rows = roadsideRows(f);
  const osm = f.id.startsWith("n") ? `https://www.openstreetmap.org/node/${f.id.slice(1)}` : "";
  const p = mapPanel(`<h4>${esc(d.one || d.name)}</h4>
    ${rows.length ? `<dl class="mp-coords">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : ""}
    ${coordTable(f.lat, f.lon)}
    <p class="muted">From OpenStreetMap${osm ? ` (<a href="${esc(osm)}" target="_blank" rel="noopener noreferrer">node ${esc(f.id.slice(1))}</a>)` : ""}; volunteers' mapping, not an official list.</p>
    <div class="mp-actions">
      <button type="button" class="btn" data-act="here">What's here?</button>
      <button type="button" class="btn" data-act="measure">Measure from here</button>
    </div>`);
  p.querySelector("[data-act=here]").addEventListener("click", () => mapShowDetails(f.lat, f.lon));
  p.querySelector("[data-act=measure]").addEventListener("click", () => mapStartMeasure(f.lat, f.lon));
}

async function mapRoadsideNearby(lat, lon, panel) {
  if (!mp.rsStatus?.loaded) return;
  let near;
  try {
    near = (await apiGet(`/api/maps/roadside/nearby?lat=${lat.toFixed(6)}&lon=${lon.toFixed(6)}`)).nearby;
  } catch {
    return;
  }
  const slot = panel.querySelector(".mp-rsnear");
  if (!slot || !near.length || mp.pin?.lat !== lat || mp.pin?.lon !== lon) return;
  slot.innerHTML = `<h4>Within 300 m</h4><ul class="mp-feats">${near.map((f, i) => `<li><a href="#" data-rs-i="${i}">${esc(MP_RS[f.kind].one || MP_RS[f.kind].name)}</a>
    <span class="muted">${esc(fmtDistance(f.metres))}${f.tags.maxspeed ? ` · ${esc(f.tags.maxspeed)}` : ""}</span></li>`).join("")}</ul>`;
  slot.querySelectorAll("[data-rs-i]").forEach((a) => a.addEventListener("click", (ev) => {
    ev.preventDefault();
    mapShowRoadside(near[Number(a.dataset.rsI)]);
  }));
}

// ---- LoRa networks: Meshtastic, MeshCore, LoRaWAN gateways (public maps, kept on the hub)

const MP_MESH_ATTR = 'LoRa: <a href="https://meshtastic.liamcottle.net/" target="_blank" rel="noopener">meshtastic.liamcottle.net</a>, <a href="https://meshmap.net/" target="_blank" rel="noopener">meshmap.net</a>, <a href="https://map.meshcore.dev/" target="_blank" rel="noopener">MeshCore map</a>, <a href="https://www.packetbroker.net/" target="_blank" rel="noopener">Packet Broker</a>';
const MP_MESH = {
  meshtastic: { name: "Meshtastic nodes", one: "Meshtastic node", minZoom: 5, swatch: "mp-sw-mt", colour: "#2e9e5b" },
  meshcore: { name: "MeshCore nodes", one: "MeshCore node", minZoom: 7, swatch: "mp-sw-mc", colour: "#e8590c" },
  lorawan: { name: "LoRaWAN gateways", one: "LoRaWAN gateway", minZoom: 7, swatch: "mp-sw-gw", colour: "#1565c0" },
};
// Heard within: days (0 = any time). Online gateways always show.
const MP_MESH_AGES = [[1, "a day"], [7, "a week"], [30, "a month"], [365, "a year"], [0, "any time"]];
const MP_MESH_LAYERS = ["mp-mesh-links", "mp-mesh-gw", "mp-mesh-gw-t", "mp-mesh-mc", "mp-mesh-mt", "mp-mesh-labels"];
mp.meshOn = new Set();
mp.meshById = new Map();

function mapMeshPrefs() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("pimon.map.mesh") || "{}"); } catch { saved = {}; }
  mp.meshOn = new Set((saved.on || []).filter((k) => MP_MESH[k]));
  mp.meshDays = MP_MESH_AGES.some(([d]) => d === saved.days) ? saved.days : 7;
  mp.meshLinks = saved.links !== false;
}

function mapMeshSave() {
  localStorage.setItem("pimon.map.mesh", JSON.stringify({ on: [...mp.meshOn], days: mp.meshDays, links: mp.meshLinks }));
}

function mapAddMeshLayers(map, dark, halo) {
  const net = (k) => ["==", ["get", "net"], k];
  // Not heard for a week: drawn fainter.
  const fade = ["case", ["<", ["get", "age"], 7], 1, 0.45];
  // Nodes heard by one of the fleet's own radios get a gold ring.
  const ring = () => ["case", ["get", "own"], "#f5b400", halo];
  map.addLayer({ id: "mp-mesh-links", type: "line", source: "mp-mesh", filter: ["==", ["geometry-type"], "LineString"], paint: { "line-color": ["interpolate", ["linear"], ["get", "snr"], -20, "#d32f2f", -10, "#f5b400", 0, "#2e9e5b"], "line-width": 1.5, "line-opacity": 0.6 } });
  map.addLayer({ id: "mp-mesh-gw", type: "circle", source: "mp-mesh", filter: ["all", ["==", ["geometry-type"], "Point"], net("lorawan")], paint: { "circle-radius": ["interpolate", ["linear"], ["zoom"], 7, 4, 13, 7], "circle-color": ["case", ["==", ["get", "state"], "online"], MP_MESH.lorawan.colour, "#8a94a6"], "circle-stroke-color": ring(), "circle-stroke-width": 1.5 } });
  map.addLayer({ id: "mp-mesh-gw-t", type: "symbol", source: "mp-mesh", minzoom: 11, filter: ["all", ["==", ["geometry-type"], "Point"], net("lorawan")], layout: { "text-field": "G", "text-font": ["Noto Sans Bold"], "text-size": 9, "text-allow-overlap": true }, paint: { "text-color": "#ffffff" } });
  map.addLayer({ id: "mp-mesh-mc", type: "circle", source: "mp-mesh", filter: ["all", ["==", ["geometry-type"], "Point"], net("meshcore")], paint: { "circle-radius": ["case", ["==", ["get", "kind"], "Repeater"], 6, 4], "circle-color": MP_MESH.meshcore.colour, "circle-opacity": fade, "circle-stroke-color": ring(), "circle-stroke-width": ["case", ["get", "own"], 3, 1.5], "circle-stroke-opacity": fade } });
  map.addLayer({ id: "mp-mesh-mt", type: "circle", source: "mp-mesh", filter: ["all", ["==", ["geometry-type"], "Point"], net("meshtastic")], paint: { "circle-radius": ["case", ["in", "ROUTER", ["get", "kind"]], 7, 5], "circle-color": MP_MESH.meshtastic.colour, "circle-opacity": fade, "circle-stroke-color": ring(), "circle-stroke-width": ["case", ["get", "own"], 3, 1.5], "circle-stroke-opacity": fade } });
  map.addLayer({ id: "mp-mesh-labels", type: "symbol", source: "mp-mesh", minzoom: 11, filter: ["all", ["==", ["geometry-type"], "Point"], ["!=", ["get", "net"], "lorawan"]], layout: { "text-field": ["get", "label"], "text-font": ["Noto Sans Regular"], "text-size": 11, "text-offset": [0, 1], "text-anchor": "top", "text-optional": true }, paint: { "text-color": dark ? "#d8e2dc" : "#24412f", "text-halo-color": halo, "text-halo-width": 1.5 } });
}

async function mapMeshStatus() {
  try {
    mp.meshStatus = await apiGet("/api/maps/mesh");
  } catch {
    mp.meshStatus = null;
  }
  mapMeshBar();
  if (mp.meshStatus?.updating) {
    clearTimeout(mp.meshPoll);
    mp.meshPoll = setTimeout(() => { if (current?.kind === "map") mapMeshStatus(); }, 3000);
  } else {
    mapLoadMesh();
  }
}

function mapMeshCovered() {
  const b = mp.bounds;
  if (!b || !mp.meshStatus) return false;
  return mp.meshStatus.fetches.some((a) => a.bbox[0] <= b[0][0] + 1e-6 && a.bbox[1] <= b[0][1] + 1e-6 && a.bbox[2] >= b[1][0] - 1e-6 && a.bbox[3] >= b[1][1] - 1e-6);
}

function mapMeshBar() {
  const el = $(".mp-mesh");
  if (!el) return;
  const st = mp.meshStatus;
  const z = mp.map ? mp.map.getZoom() : 0;
  const boxes = Object.entries(MP_MESH).map(([k, d]) => `<label class="wf-inline"><input type="checkbox" data-mesh="${k}" ${mp.meshOn.has(k) ? "checked" : ""}>
      <span class="mp-sw ${d.swatch}"></span> ${esc(d.name)} <span class="muted">${st?.loaded ? st.totals[k].toLocaleString("en-GB") : ""}${mp.meshOn.has(k) && z < d.minZoom ? ` · zoom in (${d.minZoom}+)` : ""}</span></label>`).join("");
  const ages = MP_MESH_AGES.map(([d, label]) => `<option value="${d}" ${d === mp.meshDays ? "selected" : ""}>${esc(label)}</option>`).join("");
  let foot = `<label class="wf-inline">Heard in the last <select class="mp-mesh-days">${ages}</select></label>
    <label class="wf-inline"><input type="checkbox" class="mp-mesh-links" ${mp.meshLinks ? "checked" : ""}> Lines between Meshtastic nodes that hear each other</label>`;
  const covered = mapMeshCovered();
  if (st?.updating) {
    foot += `<p class="muted">${esc(st.step || "working")}…</p>`;
  } else if (st) {
    const last = st.fetches.length ? Math.max(...st.fetches.map((f) => f.fetched)) : null;
    foot += `<p class="muted">${st.loaded
      ? `From public maps, fetched ${esc(fmtAgo(last))}. Only nodes whose owners publish them, often with their position rounded; fainter ones haven't been heard for a week. Grey gateways are offline.${covered ? "" : " This map's area hasn't been fetched yet."}`
      : "Not on the map Pi yet: they come from public Meshtastic, MeshCore and LoRaWAN maps, fetched once for this map's area (about 25 MB; a minute or so)."}</p>`;
    if (isAdmin() && mp.bounds) foot += `<button type="button" class="btn small ${covered ? "" : "primary"}" data-mesh-fetch>${covered ? "Fetch again" : "Fetch for this map"}</button>`;
    else if (!covered) foot += `<p class="muted">An admin can fetch them here.</p>`;
  }
  if (st && !st.updating) {
    for (const [src, why] of Object.entries(st.errors || {})) {
      foot += `<p class="warn-text">${esc(st.sources[src] || src)} couldn't be fetched: ${esc(why)}</p>`;
    }
  }
  el.innerHTML = `<div class="mp-rs-kinds">${boxes}</div>${foot}`;
  el.querySelectorAll("[data-mesh]").forEach((b) => b.addEventListener("change", () => {
    if (b.checked) mp.meshOn.add(b.dataset.mesh); else mp.meshOn.delete(b.dataset.mesh);
    mapMeshSave();
    mapMeshBar();
    mapLoadMesh();
  }));
  el.querySelector(".mp-mesh-days").addEventListener("change", (ev) => {
    mp.meshDays = Number(ev.target.value);
    mapMeshSave();
    mapLoadMesh();
  });
  el.querySelector(".mp-mesh-links").addEventListener("change", (ev) => {
    mp.meshLinks = ev.target.checked;
    mapMeshSave();
    mapMeshFeatures();
  });
  const fetchBtn = el.querySelector("[data-mesh-fetch]");
  fetchBtn?.addEventListener("click", async () => {
    fetchBtn.disabled = true;
    const [[w, s], [e, n]] = mp.bounds;
    try {
      await apiSend("POST", "/api/maps/mesh/update", { s, w, n, e });
    } catch (err) {
      el.insertAdjacentHTML("beforeend", `<p class="warn-text">${esc(err.message)}</p>`);
      return;
    }
    mapMeshStatus();
  });
}

async function mapLoadMesh() {
  if (!mp.map?.getSource("mp-mesh")) return;
  const z = mp.map.getZoom();
  const nets = [...mp.meshOn].filter((k) => z >= MP_MESH[k].minZoom);
  mapMeshBar();
  if (!nets.length || !mp.meshStatus?.loaded) { mp.meshNodes = []; mapMeshFeatures(); return; }
  const b = mp.map.getBounds();
  const token = (mp.meshToken = (mp.meshToken || 0) + 1);
  try {
    const d = await apiGet(`/api/maps/mesh/within?nets=${nets.join(",")}&s=${b.getSouth().toFixed(5)}&w=${b.getWest().toFixed(5)}&n=${b.getNorth().toFixed(5)}&e=${b.getEast().toFixed(5)}${mp.meshDays ? `&days=${mp.meshDays}` : ""}`);
    if (token !== mp.meshToken) return;
    mp.meshNodes = d.nodes;
    mp.meshById = new Map(d.nodes.map((n) => [n.id, n]));
  } catch {
    return;
  }
  mapMeshFeatures();
}

function mapMeshFeatures() {
  const now = Date.now() / 1000;
  const nodes = mp.meshNodes || [];
  const feats = nodes.map((n) => ({
    type: "Feature",
    properties: {
      id: n.id, net: n.net, state: n.state, own: n.source !== "public",
      kind: n.info.role || n.info.type || "",
      label: n.info.short || n.name,
      age: n.heard ? (now - n.heard) / 86400 : 9999,
    },
    geometry: { type: "Point", coordinates: [n.lon, n.lat] },
  }));
  if (mp.meshLinks) {
    const seen = new Set();
    for (const n of nodes) {
      for (const l of n.info.links || []) {
        const to = mp.meshById.get(l.to);
        const key = [n.id, l.to].sort().join("|");
        if (!to || seen.has(key)) continue;
        seen.add(key);
        feats.push({ type: "Feature", properties: { snr: Number.isFinite(l.snr) ? l.snr : -10 }, geometry: { type: "LineString", coordinates: [[n.lon, n.lat], [to.lon, to.lat]] } });
      }
    }
  }
  mp.meshFeatures = feats;
  mapDrawMesh();
}

function mapDrawMesh() {
  mp.map?.getSource("mp-mesh")?.setData({ type: "FeatureCollection", features: mp.meshFeatures || [] });
}

function meshRows(n) {
  const i = n.info || {};
  const rows = [];
  const add = (k, v) => { if (v !== undefined && v !== null && v !== "") rows.push([k, String(v)]); };
  if (n.net === "lorawan") {
    add("Status", i.online ? "online" : "offline");
    add("Network", i.network === "ttn" ? "The Things Network" : i.network === "ttnv2" ? "The Things Network (v2, retired)" : i.network);
    add("EUI", i.eui);
    add("Antennas", i.antennas);
    add("Placement", i.placement);
    add("Altitude", i.altitude !== undefined ? `${i.altitude} m` : "");
  } else {
    add("Name", n.name !== i.short ? n.name : "");
    add("Short name", i.short);
    add("ID", i.hex || (i.key ? `${i.key}…` : ""));
    add(n.net === "meshcore" ? "Type" : "Role", i.role || i.type);
    add("Hardware", i.hardware);
    add("Firmware", i.firmware);
    add("Radio", [i.region, i.preset].filter(Boolean).join(" · ") || (i.freq ? `${i.freq} MHz · BW ${i.bw} kHz · SF${i.sf} · CR ${i.cr}` : ""));
    add("Battery", i.battery !== undefined ? (i.battery > 100 ? "mains powered" : `${i.battery}%${i.voltage ? ` (${Number(i.voltage).toFixed(2)} V)` : ""}`) : "");
    add("Altitude", i.altitude !== undefined ? `${i.altitude} m` : "");
    add("Position", i.precision_m ? `rounded by its owner: somewhere within about ${fmtDistance(i.precision_m)}` : "");
  }
  add(n.net === "lorawan" ? "Last updated" : "Last heard", n.heard ? fmtHeard(n.heard) : "");
  add("Heard by", n.source !== "public" ? `your radio on ${n.source.replace(/^radio:/, "")}` : "");
  add("From", (i.via || []).join(", "));
  return rows;
}

async function mapShowMeshNode(id) {
  let n = mp.meshById.get(id);
  if (!n) {
    try { n = await apiGet(`/api/maps/mesh/node/${enc(id)}`); } catch { return; }
  }
  mp.pin = null;
  mapDrawPin();
  const d = MP_MESH[n.net];
  const rows = meshRows(n);
  const links = (n.info.links || []).map((l) => ({ ...l, node: mp.meshById.get(l.to) }));
  const num = n.net === "meshtastic" ? n.id.slice(3) : "";
  const p = mapPanel(`<h4>${esc(d.one)}${n.net !== "lorawan" ? `: ${esc(n.name)}` : ""}</h4>
    ${rows.length ? `<dl class="mp-coords">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : ""}
    ${links.length ? `<h4>Hears</h4><ul class="mp-feats">${links.map((l, i) => `<li>${l.node ? `<a href="#" data-link="${i}">${esc(l.node.name)}</a>` : `<span class="muted">${esc(l.to.slice(3))} (not on the map)</span>`}
      ${Number.isFinite(l.snr) ? `<span class="muted">SNR ${esc(l.snr)} dB${l.node ? ` · ${esc(fmtDistance(geoDistance(n, l.node)))}` : ""}</span>` : ""}</li>`).join("")}</ul>` : ""}
    ${coordTable(n.lat, n.lon)}
    ${num ? `<p class="muted"><a href="https://meshtastic.liamcottle.net/?node_id=${esc(num)}" target="_blank" rel="noopener noreferrer">On the public Meshtastic map</a></p>` : ""}
    <div class="mp-actions">
      <button type="button" class="btn" data-act="here">What's here?</button>
      <button type="button" class="btn" data-act="measure">Measure from here</button>
    </div>`);
  p.querySelectorAll("[data-link]").forEach((a) => a.addEventListener("click", (ev) => {
    ev.preventDefault();
    const to = links[Number(a.dataset.link)].node;
    mapShowMeshNode(to.id);
  }));
  p.querySelector("[data-act=here]").addEventListener("click", () => mapShowDetails(n.lat, n.lon));
  p.querySelector("[data-act=measure]").addEventListener("click", () => mapStartMeasure(n.lat, n.lon));
}

// "3h 5m ago" for the last couple of days, then a date: "on 12 Nov 2025".
function fmtHeard(ts) {
  return Date.now() / 1000 - ts < 2 * 86400
    ? fmtAgo(ts)
    : `on ${new Date(ts * 1000).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" })}`;
}

function geoDistance(a, b) {
  return Geo.distance(a.lat, a.lon, b.lat, b.lon);
}

async function mapMeshNearby(lat, lon, panel) {
  const nets = [...mp.meshOn];
  if (!mp.meshStatus?.loaded || !nets.length) return;
  let near;
  try {
    near = (await apiGet(`/api/maps/mesh/nearby?nets=${nets.join(",")}&lat=${lat.toFixed(6)}&lon=${lon.toFixed(6)}${mp.meshDays ? `&days=${mp.meshDays}` : ""}`)).nearby;
  } catch {
    return;
  }
  const slot = panel.querySelector(".mp-meshnear");
  if (!slot || !near.length || mp.pin?.lat !== lat || mp.pin?.lon !== lon) return;
  slot.innerHTML = `<h4>Nearest LoRa, within 5 km</h4><ul class="mp-feats">${near.map((n, i) => `<li><a href="#" data-mesh-i="${i}">${esc(MP_MESH[n.net].one)}</a>
    <span class="muted">${esc(n.name)} · ${esc(fmtDistance(n.metres))}${n.heard ? ` · ${n.net === "lorawan" ? "updated" : "heard"} ${esc(fmtHeard(n.heard))}` : ""}</span></li>`).join("")}</ul>`;
  slot.querySelectorAll("[data-mesh-i]").forEach((a) => a.addEventListener("click", (ev) => {
    ev.preventDefault();
    mapShowMeshNode(near[Number(a.dataset.meshI)].id);
  }));
}
