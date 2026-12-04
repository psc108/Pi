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

async function api(path) {
  const resp = await fetch(path, { headers: { Accept: "application/json" } });
  if (!resp.ok) throw new Error(`${resp.status} ${resp.statusText} for ${path}`);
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
let current = null; // { kind: "fleet" } | { kind: "node", name }

function route() {
  clearTimeout(pollTimer);
  hideTooltip();
  const m = location.hash.match(/^#\/node\/(.+)$/);
  current = m ? { kind: "node", name: decodeURIComponent(m[1]) } : { kind: "fleet" };
  chartState.clear();
  lastHistoryFetch = 0;
  view.innerHTML = "";
  tick();
}
window.addEventListener("hashchange", route);

async function tick() {
  const token = current;
  try {
    if (current.kind === "fleet") await renderFleet();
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
  if (n.failed_units > 0) out.push(badge("serious", `${n.failed_units} failed unit${n.failed_units > 1 ? "s" : ""}`));
  if (n.reboot_required) out.push(badge("warning", "Reboot required"));
  if (n.updates > 0) out.push(`<span class="badge">${n.updates} update${n.updates > 1 ? "s" : ""}</span>`);
  return out.join("");
}

async function renderFleet() {
  setCrumbs("");
  const data = await api("/api/nodes");
  pollInterval = Math.max(2000, data.poll_interval_s * 1000);
  const nodes = data.nodes;
  const online = nodes.filter((n) => n.online).length;
  const alerts = nodes.filter((n) => n.throttled?.active || tempStatus(n.soc_c) === "critical" || n.failed_units > 0).length;
  const updates = nodes.reduce((a, n) => a + (n.updates || 0), 0);

  const tiles = `<div class="fleet-stats">
    <div class="stat-tile"><div class="value">${online}/${nodes.length}</div><div class="label">Nodes online</div></div>
    <div class="stat-tile"><div class="value">${alerts}</div><div class="label">Nodes needing attention</div></div>
    <div class="stat-tile"><div class="value">${updates}</div><div class="label">Pending package updates</div></div>
  </div>`;

  if (!nodes.length) {
    view.innerHTML = tiles + `<div class="panel empty">No nodes configured. Add agents to the <span class="mono">nodes:</span> list in hub.yaml and restart the hub.</div>`;
    return;
  }

  const cards = nodes.map((n) => `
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
    </a>`).join("");
  view.innerHTML = tiles + `<div class="grid">${cards}</div>`;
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
  $("#node-panels").innerHTML = nodePanels(info || {}, m);
}

function nodePanels(info, m) {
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
    ["Failed systemd units", failed == null ? dash : failed.length ? failed.map((u) => badge("serious", u)).join(" ") : badge("good", "None")],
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

route();
