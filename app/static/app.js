"use strict";
const $ = (s) => document.querySelector(s);
const NS = "http://www.w3.org/2000/svg";
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n, d = 0) => n == null ? "—" : Number(n).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d });
const hrs = (h) => h == null ? "—" : h < 48 ? `${fmt(h, 1)} h` : `${fmt(h / 24, 1)} days`;
const pct = (p) => p == null ? "—" : `${fmt(p, 0)}%`;
const css = (v) => `var(${v})`;

// Bond types take categorical slots in fixed order; "None listed" is neutral.
const BOND_COLORS = {
  "Secured": "--series-1", "Unsecured": "--series-2", "Written promise": "--series-3",
  "Custody release": "--series-4", "Cash only": "--series-5", "No bond allowed": "--series-6",
  "None listed": "--neutral",
};

function svg(tag, attrs = {}, parent) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (parent) parent.appendChild(el);
  return el;
}

// Rect with 4px rounded data-end and square base. dir: "up" or "right".
function barPath(x, y, w, h, dir, round = true) {
  const r = round ? Math.min(4, dir === "up" ? w / 2 : h / 2, dir === "up" ? h : w) : 0;
  if (dir === "up") {
    return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
  }
  return `M${x},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h - r}Q${x + w},${y + h} ${x + w - r},${y + h}H${x}Z`;
}

// Pick a tick count that divides the axis max into whole numbers.
function tickCount(max) { for (const n of [4, 5, 2]) if (Number.isInteger(max / n)) return n; return 4; }
function niceMax(v) {
  if (v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

// ---------- tooltip ----------
const tip = $("#tooltip");
function showTip(ev, html) {
  tip.innerHTML = html;
  tip.hidden = false;
  const pad = 14, r = tip.getBoundingClientRect();
  let x = ev.clientX + pad, y = ev.clientY + pad;
  if (x + r.width > innerWidth - 8) x = ev.clientX - r.width - pad;
  if (y + r.height > innerHeight - 8) y = ev.clientY - r.height - pad;
  tip.style.left = `${x}px`; tip.style.top = `${y}px`;
}
function hideTip() { tip.hidden = true; }
function bindTip(el, html) {
  el.addEventListener("mousemove", (e) => showTip(e, html));
  el.addEventListener("mouseleave", hideTip);
  el.setAttribute("tabindex", "0");
  el.addEventListener("focus", () => { const b = el.getBoundingClientRect(); showTip({ clientX: b.right, clientY: b.top }, html); });
  el.addEventListener("blur", hideTip);
}
const tipRow = (color, label, value) =>
  `<div class="row"><span>${color ? `<i style="background:${css(color)}"></i>` : ""}${esc(label)}</span><span>${value}</span></div>`;

function legend(el, items) {
  el.innerHTML = items.map(([label, color]) =>
    `<span><i style="background:${css(color)}"></i>${esc(label)}</span>`).join("");
}

function table(el, cols, rows) {
  if (!rows.length) { el.innerHTML = `<p class="empty">No records in this window yet.</p>`; return; }
  el.innerHTML = `<table><thead><tr>${cols.map((c) => `<th class="${c.num ? "num" : ""}">${esc(c.label)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map((r) => `<tr>${cols.map((c) => `<td class="${c.num ? "num" : ""}">${c.html ? c.get(r) : esc(c.get(r))}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

// ---------- tiles ----------
function renderTiles(k) {
  const tiles = [
    { hero: true, label: "Median time to release, violent felony arrests", value: hrs(k.median_hours_violent_felony),
      note: `${fmt(k.violent_felony_arrests)} violent felony arrests in window` },
    { label: "Violent felony arrests released within 24 h", value: pct(k.pct_violent_felony_released_24h),
      note: "of bookings at least 24 h old" },
    { label: "Booked again within 30 days of a release", value: pct(k.pct_rebooked_30d),
      note: "share of bookings in window" },
    { label: "Had a prior booking (3-yr record)", value: pct(k.pct_with_prior_booking), note: "share of bookings in window" },
    { label: "Arrests", value: fmt(k.arrests),
      note: `${fmt(k.people)} people, ${fmt(k.in_custody)} still in custody. Median release, all arrests: ${hrs(k.median_hours_all)}` },
  ];
  $("#tiles").innerHTML = tiles.map((t) => `<div class="tile ${t.hero ? "hero" : ""}">
    <div class="label">${esc(t.label)}</div><div class="value">${esc(t.value)}</div>
    <div class="note">${esc(t.note)}</div></div>`).join("");
}

// ---------- daily stacked columns ----------
function renderDaily(data) {
  const el = $("#daily-chart"); el.innerHTML = "";
  legend($("#daily-legend"), [["Other arrests", "--series-1"], ["Violent felony", "--series-2"]]);
  table($("#daily-table"), [
    { label: "Date", get: (d) => d.date }, { label: "Arrests", num: true, get: (d) => fmt(d.arrests) },
    { label: "Violent felony", num: true, get: (d) => fmt(d.violent_felony) }], data);
  if (!data.length) { el.innerHTML = `<p class="empty">No records in this window yet.</p>`; return; }
  const W = Math.max(el.clientWidth, 320), H = 220, m = { t: 10, r: 8, b: 26, l: 36 };
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Arrests per day" }, el);
  const max = niceMax(Math.max(...data.map((d) => d.arrests)));
  const iw = W - m.l - m.r, ih = H - m.t - m.b, band = iw / data.length;
  const bw = Math.min(24, Math.max(2, band - 2));
  const y = (v) => m.t + ih - (v / max) * ih;
  const nt = tickCount(max);
  for (let i = 0; i <= nt; i++) {
    const v = (max / nt) * i;
    svg("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), class: i ? "gridline" : "baseline" }, s);
    svg("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end" }, s).textContent = fmt(v);
  }
  const every = Math.ceil(data.length / Math.max(1, Math.floor(iw / 70)));
  data.forEach((d, i) => {
    const x = m.l + band * i + (band - bw) / 2;
    const other = d.arrests - d.violent_felony;
    const g = svg("g", { class: "row" }, s);
    const hOther = (other / max) * ih, hV = (d.violent_felony / max) * ih;
    const gap = d.violent_felony && other ? 2 : 0;
    if (other) svg("path", { class: "mark", d: barPath(x, y(other), bw, hOther, "up", !d.violent_felony), fill: css("--series-1") }, g);
    if (d.violent_felony) svg("path", { class: "mark", d: barPath(x, y(d.arrests), bw, Math.max(1, hV - gap), "up"), fill: css("--series-2") }, g);
    const hit = svg("rect", { class: "hit", x: m.l + band * i, y: m.t, width: band, height: ih }, g);
    bindTip(hit, `<b>${esc(d.date)}</b>${tipRow("--series-1", "Other arrests", fmt(other))}${tipRow("--series-2", "Violent felony", fmt(d.violent_felony))}${tipRow(null, "Total", fmt(d.arrests))}`);
    if (i % every === 0) svg("text", { x: x + bw / 2, y: H - 8, "text-anchor": "middle" }, s).textContent = d.date.slice(5);
  });
}

// ---------- release-time horizontal bars ----------
function renderRelease(rows) {
  const el = $("#release-chart"); el.innerHTML = "";
  table($("#release-table"), [
    { label: "Category", get: (r) => r.category }, { label: "Arrests", num: true, get: (r) => fmt(r.arrests) },
    { label: "Median", num: true, get: (r) => hrs(r.median_hours) },
    { label: "Middle 50%", num: true, get: (r) => r.p25_hours == null ? "—" : `${hrs(r.p25_hours)} – ${hrs(r.p75_hours)}` },
    { label: "Released ≤24 h", num: true, get: (r) => pct(r.pct_released_24h) },
    { label: "In custody", num: true, get: (r) => fmt(r.in_custody) }], rows.filter((r) => r.arrests));
  const data = rows.filter((r) => r.median_hours != null);
  if (!data.length) { el.innerHTML = `<p class="empty">No completed releases in this window yet.</p>`; return; }
  const W = Math.max(el.clientWidth, 320), row = 40, m = { t: 6, r: 70, b: 24, l: 150 };
  const H = m.t + m.b + row * data.length;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Median hours to release by category" }, el);
  const max = niceMax(Math.max(...data.map((d) => Math.max(d.median_hours, d.p75_hours ?? 0))));
  const iw = W - m.l - m.r, x = (v) => m.l + (v / max) * iw;
  const nt = tickCount(max);
  for (let i = 0; i <= nt; i++) {
    const v = (max / nt) * i;
    svg("line", { x1: x(v), x2: x(v), y1: m.t, y2: H - m.b, class: i ? "gridline" : "baseline" }, s);
    svg("text", { x: x(v), y: H - 6, "text-anchor": "middle" }, s).textContent = `${fmt(v)}h`;
  }
  data.forEach((d, i) => {
    const cy = m.t + row * i + row / 2, g = svg("g", { class: "row" }, s);
    svg("text", { x: m.l - 10, y: cy + 4, "text-anchor": "end", class: "lbl" }, g).textContent = d.category;
    const bh = 18;
    svg("path", { class: "mark", d: barPath(m.l, cy - bh / 2, Math.max(2, x(d.median_hours) - m.l), bh, "right"), fill: css("--series-1") }, g);
    if (d.p25_hours != null) {
      svg("line", { x1: x(d.p25_hours), x2: x(d.p75_hours), y1: cy, y2: cy, stroke: css("--text-secondary"), "stroke-width": 1.5 }, g);
      for (const v of [d.p25_hours, d.p75_hours]) svg("line", { x1: x(v), x2: x(v), y1: cy - 5, y2: cy + 5, stroke: css("--text-secondary"), "stroke-width": 1.5 }, g);
    }
    const end = Math.max(x(d.median_hours), d.p75_hours != null ? x(d.p75_hours) : 0);
    svg("text", { x: end + 6, y: cy + 4, class: "val" }, g).textContent = hrs(d.median_hours);
    const hit = svg("rect", { class: "hit", x: 0, y: cy - row / 2, width: W, height: row }, g);
    bindTip(hit, `<b>${esc(d.category)}</b>${tipRow(null, "Median", hrs(d.median_hours))}${tipRow(null, "Middle 50%", d.p25_hours == null ? "—" : `${hrs(d.p25_hours)} – ${hrs(d.p75_hours)}`)}${tipRow(null, "Released ≤24 h", pct(d.pct_released_24h))}${tipRow(null, "Releases measured", fmt(d.released))}${tipRow(null, "Still in custody", fmt(d.in_custody))}`);
  });
}

// ---------- bond mix 100% stacked bars ----------
function renderBond(rows, order) {
  const el = $("#bond-chart"); el.innerHTML = "";
  const present = order.filter((b) => rows.some((r) => r.counts[b]));
  legend($("#bond-legend"), present.map((b) => [b, BOND_COLORS[b]]));
  const data = rows.filter((r) => Object.values(r.counts).some(Boolean));
  table($("#bond-table"), [{ label: "Category", get: (r) => r.category },
    ...present.map((b) => ({ label: b, num: true, get: (r) => fmt(r.counts[b]) }))], data);
  if (!data.length) { el.innerHTML = `<p class="empty">No records in this window yet.</p>`; return; }
  const W = Math.max(el.clientWidth, 320), row = 40, m = { t: 6, r: 8, b: 24, l: 150 };
  const H = m.t + m.b + row * data.length, iw = W - m.l - m.r;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Bond type mix by category" }, el);
  for (let i = 0; i <= 4; i++) {
    const xx = m.l + (iw / 4) * i;
    svg("line", { x1: xx, x2: xx, y1: m.t, y2: H - m.b, class: i ? "gridline" : "baseline" }, s);
    svg("text", { x: xx, y: H - 6, "text-anchor": "middle" }, s).textContent = `${i * 25}%`;
  }
  data.forEach((d, i) => {
    const cy = m.t + row * i + row / 2, bh = 18, total = present.reduce((a, b) => a + d.counts[b], 0);
    svg("text", { x: m.l - 10, y: cy + 4, "text-anchor": "end", class: "lbl" }, s).textContent = d.category;
    let x0 = m.l;
    const parts = present.filter((b) => d.counts[b]);
    parts.forEach((b, j) => {
      const w = (d.counts[b] / total) * iw, last = j === parts.length - 1;
      const g = svg("g", { class: "row" }, s);
      svg("path", { class: "mark", d: barPath(x0, cy - bh / 2, Math.max(1, w - (last ? 0 : 2)), bh, "right", last), fill: css(BOND_COLORS[b]) }, g);
      const hit = svg("rect", { class: "hit", x: x0, y: cy - row / 2, width: w, height: row }, g);
      bindTip(hit, `<b>${esc(d.category)}</b>${tipRow(BOND_COLORS[b], b, `${fmt(d.counts[b])} (${pct((100 * d.counts[b]) / total)})`)}${tipRow(null, "Arrests in category", fmt(total))}`);
      x0 += w;
    });
  });
}

// ---------- prior bookings horizontal bars ----------
function renderPrior(rows) {
  const el = $("#prior-chart"); el.innerHTML = "";
  table($("#prior-table"), [
    { label: "Prior bookings", get: (r) => r.bucket }, { label: "Arrests", num: true, get: (r) => fmt(r.arrests) },
    { label: "Violent felony", num: true, get: (r) => fmt(r.violent_felony) },
    { label: "Median release", num: true, get: (r) => hrs(r.median_hours) }], rows.filter((r) => r.arrests));
  const total = rows.reduce((a, r) => a + r.arrests, 0);
  if (!total) { el.innerHTML = `<p class="empty">No records in this window yet.</p>`; return; }
  const W = Math.max(el.clientWidth, 320), row = 34, m = { t: 6, r: 60, b: 24, l: 110 };
  const H = m.t + m.b + row * rows.length, iw = W - m.l - m.r;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Arrests by number of prior bookings" }, el);
  const max = niceMax(Math.max(...rows.map((r) => r.arrests))), x = (v) => m.l + (v / max) * iw;
  const nt = tickCount(max);
  for (let i = 0; i <= nt; i++) {
    const v = (max / nt) * i;
    svg("line", { x1: x(v), x2: x(v), y1: m.t, y2: H - m.b, class: i ? "gridline" : "baseline" }, s);
    svg("text", { x: x(v), y: H - 6, "text-anchor": "middle" }, s).textContent = fmt(v);
  }
  rows.forEach((d, i) => {
    const cy = m.t + row * i + row / 2, g = svg("g", { class: "row" }, s), bh = 18;
    svg("text", { x: m.l - 10, y: cy + 4, "text-anchor": "end", class: "lbl" }, g).textContent = d.bucket;
    if (d.arrests) svg("path", { class: "mark", d: barPath(m.l, cy - bh / 2, Math.max(2, x(d.arrests) - m.l), bh, "right"), fill: css("--series-1") }, g);
    svg("text", { x: x(d.arrests) + 6, y: cy + 4, class: "val" }, g).textContent = pct((100 * d.arrests) / total);
    const hit = svg("rect", { class: "hit", x: 0, y: cy - row / 2, width: W, height: row }, g);
    bindTip(hit, `<b>${esc(d.bucket)} prior bookings</b>${tipRow(null, "Arrests", `${fmt(d.arrests)} (${pct((100 * d.arrests) / total)})`)}${tipRow(null, "Violent felony", fmt(d.violent_felony))}${tipRow(null, "Median release", hrs(d.median_hours))}`);
  });
}

// ---------- tables ----------
function renderTables(s) {
  table($("#charges-table"), [
    { label: "Charge", get: (r) => r.description }, { label: "Count", num: true, get: (r) => fmt(r.count) },
    { label: "Felony", num: true, get: (r) => pct(r.felony_pct) },
    { label: "Median release", num: true, get: (r) => hrs(r.median_hours) }], s.top_charges);
  table($("#repeat-table"), [
    { label: "Anonymous ID", html: true, get: (r) => `<code>${esc(r.anon_id)}</code>` },
    { label: "Bookings (3 yr)", num: true, get: (r) => fmt(r.bookings_3yr) },
    { label: "Arrests in window", num: true, get: (r) => fmt(r.arrests_in_window) },
    { label: "Violent felony in window", num: true, get: (r) => fmt(r.violent_felony_in_window) },
    { label: "Booked again ≤30 days after release", num: true, get: (r) => fmt(r.rebooked_within_30d) },
    { label: "Median time in custody", num: true, get: (r) => hrs(r.median_hours) },
    { label: "Latest arrest", get: (r) => r.latest_category }], s.repeat);
}

// ---------- load ----------
let current = null, days = "30";
async function load() {
  $("#coverage").textContent = "Loading…";
  const res = await fetch(`/api/summary?days=${encodeURIComponent(days)}`);
  if (!res.ok) { $("#coverage").textContent = "Could not load data."; return; }
  current = await res.json();
  render();
}
function render() {
  const s = current, c = s.coverage;
  $("#coverage").textContent = c.days_collected
    ? `Showing arrests ${s.window.start ?? "—"} to ${s.window.end ?? "—"}. Collected ${c.days_collected} ${c.days_collected === 1 ? "day" : "days"} (${c.first_day} to ${c.last_day}); last update ${c.last_run ? new Date(c.last_run).toLocaleString() : "never"}.`
    : "No data collected yet. The first collection runs on schedule, or run a backfill.";
  renderTiles(s.kpis); renderDaily(s.daily); renderRelease(s.release_by_category);
  renderBond(s.bond_mix, s.bond_order); renderPrior(s.prior_bookings); renderTables(s);
}
document.querySelectorAll(".filters button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".filters button").forEach((x) => x.classList.toggle("on", x === b));
  days = b.dataset.days; load();
}));
let rt; addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => current && render(), 150); });
load();
