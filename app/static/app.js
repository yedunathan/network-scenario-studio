/* Network Scenario Studio — front end (vanilla JS + ECharts + Leaflet + h3-js) */
"use strict";

const C = {
  dc: "#2a78d6", sfs: "#eb6834", air: "#1baf7a", short: "#d23b3a",
  ink: "#211b22", ink2: "#5b535e", ink3: "#8b838e", line: "#ece4de", plum: "#2a1a2e", brand: "#f26b21",
  good: "#1f8a5b", warn: "#c98500", bad: "#d23b3a",
  demand: ["#fdebdd", "#f9c9a6", "#f4a06c", "#ec7a3c", "#d2561c", "#9e3b10"],
  days: ["#d6e6fa", "#9cc3f0", "#5b97e0", "#2a68bf", "#163f7a"],
  cost: ["#efe6f1", "#d2bcd8", "#ae8db9", "#865f95", "#5b3a6b", "#3a2147"],
};
const SRC = {
  DC_GROUND: { label: "DC ground", color: C.dc },
  DC_AIR2: { label: "DC 2-day air", color: C.air },
  SFS: { label: "Ship-from-store", color: C.sfs },
  UNMET: { label: "Capacity shortfall", color: C.short },
};
const KPIS = [
  { k: "cost_per_order", label: "Cost per order", f: (v) => money(v, 2), better: "down", hero: true },
  { k: "ops_cost_annual", label: "Annual fulfillment cost", f: (v) => moneyM(v), better: "down" },
  { k: "two_day_pct", label: "Orders delivered ≤ 2 days", f: pct, better: "up" },
  { k: "on_target_pct", label: "Orders on promise", f: pct, better: "up" },
  { k: "two_day_reach_pct", label: "2-day reach · DC ground", f: pct, better: "up" },
  { k: "sfs_share", label: "Ship-from-store share", f: pct, better: null },
  { k: "dc_utilization", label: "DC utilization", f: pct, better: null },
  { k: "unmet_orders", label: "Capacity shortfall / day", f: (v) => num(v), better: "down" },
];

const S = {
  boot: null, scen: {}, active: "S01_DIFF_SERVICE", ref: "S00_BASELINE", view: "network",
  map: null, mapLayer: "days", cellPolys: null, charts: [], form: null, lastRun: null, compareSel: null,
  marketSel: null, omniFilter: null, labMetric: "landed_cpo",
};

/* ---------------- helpers ---------------- */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const h = (html) => { const t = document.createElement("template"); t.innerHTML = html.trim(); return t.content.firstElementChild; };
function money(v, d = 2) { return v == null || isNaN(v) ? "—" : "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }); }
function moneyM(v) { return v == null || isNaN(v) ? "—" : "$" + (v / 1e6).toLocaleString("en-US", { maximumFractionDigits: 1, minimumFractionDigits: 1 }) + "M"; }
function moneyK(v) { return v == null || isNaN(v) ? "—" : Math.abs(v) >= 1e6 ? "$" + (v / 1e6).toFixed(2) + "M" : "$" + (v / 1e3).toFixed(0) + "K"; }
function pct(v, d = 1) { return v == null || isNaN(v) ? "—" : (v * 100).toFixed(d) + "%"; }
function num(v, d = 0) { return v == null || isNaN(v) ? "—" : Number(v).toLocaleString("en-US", { maximumFractionDigits: d, minimumFractionDigits: d }); }
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.classList.add("show"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 2600); }
async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts, body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).detail || m; } catch (e) {} throw new Error(m); }
  return r.json();
}
function deltaHtml(k, a, b) {
  if (a == null || b == null || isNaN(a) || isNaN(b)) return `<div class="delta">&nbsp;</div>`;
  const d = a - b;
  const isPct = /pct|share|utilization/.test(k.k);
  if (Math.abs(d) < (isPct ? 0.0005 : 0.005 * Math.max(1, Math.abs(b)) * 0.01)) return `<div class="delta">no change vs ref</div>`;
  const txt = isPct ? (d > 0 ? "+" : "−") + Math.abs(d * 100).toFixed(1) + " pts"
    : k.k === "ops_cost_annual" ? (d > 0 ? "+" : "−") + moneyM(Math.abs(d)).slice(0)
    : k.k === "cost_per_order" ? (d > 0 ? "+" : "−") + money(Math.abs(d), 2)
    : (d > 0 ? "+" : "−") + num(Math.abs(d));
  const cls = k.better ? ((d > 0) === (k.better === "up") ? "good" : "bad") : "";
  return `<div class="delta ${cls}">${d > 0 ? "▲" : "▼"} ${txt} vs ref</div>`;
}
function rampColor(ramp, v, lo, hi) { if (v == null || isNaN(v)) return "#ddd"; const t = Math.max(0, Math.min(0.9999, (v - lo) / (hi - lo))); return ramp[Math.floor(t * ramp.length)]; }
function disposeCharts() { S.charts.forEach((c) => c.dispose()); S.charts = []; }
function chart(el, opt) { const c = echarts.init(el, null, { renderer: "canvas" }); c.setOption({ textStyle: { fontFamily: "Inter" }, animationDuration: 500, ...opt }); S.charts.push(c); return c; }
window.addEventListener("resize", () => S.charts.forEach((c) => c.resize()));
const AX = { axisLine: { lineStyle: { color: C.line } }, axisTick: { show: false }, axisLabel: { color: C.ink3, fontSize: 11 }, splitLine: { lineStyle: { color: "#f3eee9" } } };
const TT = { backgroundColor: "#fff", borderColor: C.line, textStyle: { color: C.ink, fontSize: 12 }, extraCssText: "box-shadow:0 6px 24px rgba(42,26,46,.12);border-radius:10px;" };
function scenName(id) { const s = S.boot.scenarios.find((x) => x.scenario_id === id); return s ? s.scenario_name : id; }
function scenMeta(id) { return S.boot.scenarios.find((x) => x.scenario_id === id); }
async function getScen(id) { if (!S.scen[id]) S.scen[id] = await api(`/api/scenarios/${encodeURIComponent(id)}`); return S.scen[id]; }
const mkById = () => (S._mk ||= Object.fromEntries(S.boot.markets.map((m) => [m.market_id, m])));
const facById = () => (S._fac ||= Object.fromEntries(S.boot.facilities.map((m) => [m.node_id, m])));

/* ---------------- boot & routing ---------------- */
const VIEWS = {
  network: { title: "Network", sub: "Where demand sits, how each H3 pixel is served, and how the network responds to the scenario you're viewing.", render: renderNetwork, pick: true },
  studio: { title: "Scenario studio", sub: "Set a service policy and stress assumptions, then solve the fulfillment-flow optimization live with HiGHS. Every run is saved to Unity Catalog.", render: renderStudio, pick: false },
  compare: { title: "Compare scenarios", sub: "Side-by-side KPIs, flow mix and market drill-downs across any saved scenarios.", render: renderCompare, pick: false },
  registry: { title: "Scenario registry", sub: "Every scenario, captured by scenario ID in Lakebase Postgres: parameters, KPIs, decision status, notes, run history and a full audit trail. Streamed to Unity Catalog with Lakehouse Sync.", render: renderRegistry, pick: false },
  lab: { title: "Sensitivity lab", sub: "Cost-vs-speed frontier, demand × capacity stress grid and candidate sites — every sweep runs as a parallel Databricks job.", render: renderLab, pick: false },
  arch: { title: "How it works", sub: "What runs where — data, simulation, optimization and decision layers — and how the pipeline runs end to end.", render: renderArch, pick: false },
};

async function boot() {
  for (let i = 0; i < 90; i++) {
    try { const hs = await api("/api/health"); if (hs.ready) break; if (hs.error) throw new Error(hs.error); } catch (e) { if (i > 85) throw e; }
    await new Promise((r) => setTimeout(r, 1500));
  }
  S.boot = await api("/api/bootstrap");
  $("#data-status").textContent = `${num(S.boot.stats.orders_day)} orders/day · ${num(S.boot.stats.cells)} cells`;
  $("#data-status").classList.add("ok");
  fillPickers();
  genieMount();
  $("#nav").addEventListener("click", (e) => { const a = e.target.closest("a[data-view]"); if (a) location.hash = a.dataset.view; });
  window.addEventListener("hashchange", route);
  route();
}
function fillPickers() {
  const opts = S.boot.scenarios.filter((s) => s.scenario_group !== "Sweep" || s.sweep_id === "SW_FC")
    .map((s) => `<option value="${s.scenario_id}">${esc(s.scenario_name)}</option>`).join("");
  $("#sel-active").innerHTML = opts; $("#sel-ref").innerHTML = opts;
  $("#sel-active").value = S.active; $("#sel-ref").value = S.ref;
  $("#sel-active").onchange = (e) => { S.active = e.target.value; route(); };
  $("#sel-ref").onchange = (e) => { S.ref = e.target.value; route(); };
}
async function refreshScenarios() { S.boot.scenarios = await api("/api/scenarios"); fillPickers(); }
async function route() {
  const [v, ...rest] = (location.hash || "#network").slice(1).split("/");  // deep links: #registry/<id>, #ask/<question>
  const arg = rest.length ? decodeURIComponent(rest.join("/")) : null;
  if (v === "ask") { genieOpen(arg); history.replaceState(null, "", "#" + (S.view || "network")); }  // #ask/<question> opens the Genie chat
  S.view = VIEWS[v] ? v : S.view && VIEWS[S.view] ? S.view : "network";
  if (S.view === "registry" && arg) S.regSel = arg;
  $$("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.view === S.view));
  const V = VIEWS[S.view];
  $("#page-title").textContent = V.title; $("#page-sub").textContent = V.sub;
  $("#scen-pick").style.visibility = V.pick ? "visible" : "hidden";
  disposeCharts();
  if (S.map) { S.map.remove(); S.map = null; S.cellPolys = null; }
  const view = $("#view");
  view.innerHTML = `<div class="loading-big"><div class="spinner"></div></div>`;
  try { await V.render(view); } catch (e) { console.error(e); view.innerHTML = `<div class="card empty"><div class="big">Something went wrong</div>${esc(e.message)}</div>`; }
}

/* ---------------- shared blocks ---------------- */
function kpiRow(a, b) {
  return `<div class="grid g-kpi">${KPIS.map((k) => `
    <div class="card kpi ${k.hero ? "hero" : ""}"><div class="lab">${k.label}</div>
      <div class="val">${k.f(a[k.k])}</div>${deltaHtml(k, a[k.k], b ? b[k.k] : null)}</div>`).join("")}</div>`;
}
function sankeyOption(flows, params) {
  const t1 = params.tier1_markets > 0 ? `Top-${params.tier1_markets} · ${params.tier1_target_days}-day` : null;
  const t2 = `${t1 ? "Others" : "All markets"} · ${params.tier2_target_days}-day`;
  const tierName = (t) => (t === 1 && t1 ? t1 : t2);
  const nodes = new Map(), links = new Map();
  const addN = (name, color, depth) => { if (!nodes.has(name)) nodes.set(name, { name, itemStyle: { color, borderColor: color }, depth }); };
  const addL = (s, t, v) => { const key = s + "→" + t; links.set(key, { source: s, target: t, value: (links.get(key)?.value || 0) + v }); };
  flows.forEach((f) => {
    if (f.orders < 1) return;
    const sm = SRC[f.source];
    const origin = f.source === "SFS" ? "Stores (ship-from-store)" : f.origin.replace(" (candidate)", " ★");
    const tier = tierName(f.tier);
    addN(tier, "#b9adb9", 2);
    if (f.source === "UNMET") { addN(sm.label, sm.color, 1); addL(sm.label, tier, f.orders); return; }
    addN(origin, f.source === "SFS" ? C.sfs : "#5a3b61", 0);
    addN(sm.label, sm.color, 1);
    addL(origin, sm.label, f.orders); addL(sm.label, tier, f.orders);
  });
  return {
    tooltip: { ...TT, trigger: "item", formatter: (p) => p.dataType === "edge" ? `${esc(p.data.source)} → ${esc(p.data.target)}<br><b>${num(p.data.value)}</b> orders/day` : `<b>${esc(p.name)}</b><br>${num(p.value)} orders/day` },
    series: [{ type: "sankey", left: 4, right: 96, top: 8, bottom: 8, nodeWidth: 12, nodeGap: 7, layoutIterations: 0, draggable: false,
      data: [...nodes.values()], links: [...links.values()],
      lineStyle: { color: "gradient", opacity: 0.28, curveness: 0.5 }, emphasis: { focus: "adjacency" },
      label: { fontSize: 11, color: C.ink2, formatter: (p) => (p.data.depth === 2 ? `${p.name}\n${num(p.value)}/day` : `${p.name}  ${num(p.value)}`) } }],
  };
}
function utilOption(fac, kp) {
  const rows = fac.filter((f) => f.active).sort((a, b) => b.utilization - a.utilization)
    .map((f) => ({ name: f.node_name.replace(" (candidate)", " ★"), u: f.utilization || 0, o: f.orders, c: f.capacity }));
  rows.push({ name: "All SFS stores", u: kp.sfs_utilization || 0, o: null, c: null });
  const col = (u) => (u >= 0.98 ? C.bad : u >= 0.85 ? C.warn : C.dc);
  return {
    grid: { left: 130, right: 46, top: 6, bottom: 22 },
    tooltip: { ...TT, trigger: "item", formatter: (p) => { const r = rows[p.dataIndex]; return `<b>${esc(r.name)}</b><br>Utilization ${pct(r.u)}` + (r.o != null ? `<br>${num(r.o)} / ${num(r.c)} orders/day` : ""); } },
    xAxis: { type: "value", max: 1, ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => v * 100 + "%" } },
    yAxis: { type: "category", data: rows.map((r) => r.name), inverse: true, ...AX, axisLabel: { color: C.ink2, fontSize: 11.5 } },
    series: [{ type: "bar", barWidth: 12, data: rows.map((r) => ({ value: r.u, itemStyle: { color: col(r.u), borderRadius: [0, 4, 4, 0] } })),
      label: { show: true, position: "right", fontSize: 11, color: C.ink2, formatter: (p) => pct(p.value, 0) },
      markLine: { silent: true, symbol: "none", lineStyle: { color: C.ink3, type: "dashed" }, data: [{ xAxis: 1 }], label: { show: false } } }],
  };
}
function mixBar(m) {
  const sfs = m.sfs_share || 0, air = m.air_share || 0, dc = Math.max(0, 1 - sfs - air);
  return `<span class="mix" title="DC ground ${pct(dc, 0)} · air ${pct(air, 0)} · SFS ${pct(sfs, 0)}"><i style="width:${dc * 100}%;background:${C.dc}"></i><i style="width:${air * 100}%;background:${C.air}"></i><i style="width:${sfs * 100}%;background:${C.sfs}"></i></span>`;
}

/* ---------------- NETWORK MAP ---------------- */
async function renderNetwork(view) {
  const [a, b] = await Promise.all([getScen(S.active), getScen(S.ref)]);
  view.innerHTML = `
    ${kpiRow(a.kpis, b.kpis)}
    <div class="grid g-map mt">
      <div class="card">
        <div class="map-tools">
          <div><h3>${esc(a.meta.scenario_name)}</h3><p class="hint" style="margin:0">${esc(a.meta.description || "")}</p></div>
          <div class="chips" id="layer-chips">
            ${[["demand", "Demand"], ["days", "Delivery days"], ["source", "Fulfilled from"], ["cost", "Cost / order"], ["dcost", "Δ cost vs ref"]].map(([k, l]) => `<span class="chip sm ${S.mapLayer === k ? "on" : ""}" data-l="${k}">${l}</span>`).join("")}
          </div>
        </div>
        <div id="map"></div>
        <div class="legend" id="legend"></div>
        <div class="legend"><span><span class="dc-icon" style="display:inline-block;width:11px;height:11px;vertical-align:-1px;margin-right:5px"></span>DC</span>
          <span><span class="dc-icon cand" style="display:inline-block;width:11px;height:11px;vertical-align:-1px;margin-right:5px"></span>Candidate FC</span>
          <span><span class="sw" style="background:${C.sfs};border-radius:50%"></span>SFS-enabled store</span>
          <span><span class="sw" style="background:#b5aab3;border-radius:50%"></span>Store (no SFS)</span>
          <label class="row" style="flex:none;gap:6px"><input type="checkbox" id="tg-flows" checked> DC → market flows</label>
          <label class="row" style="flex:none;gap:6px"><input type="checkbox" id="tg-stores" checked> Stores</label></div>
      </div>
      <div class="grid" style="align-content:start">
        <div class="card"><h3>Fulfillment flow</h3><p class="hint">Orders/day from origin → fulfillment mode → promise tier</p><div class="chart" id="ch-sankey" style="height:330px"></div></div>
        <div class="card"><h3>Node utilization</h3><p class="hint">E-com ship capacity used · ★ = candidate FC</p><div class="chart short" id="ch-util"></div></div>
      </div>
    </div>
    <div class="card mt">
      <div class="card-head"><div><h3>Markets</h3><p class="hint" style="margin:0">Service and cost by market · Δ vs <b>${esc(b.meta.scenario_name)}</b> · click a row to zoom</p></div>
        <div class="row" style="flex:none"><input type="text" id="mk-q" placeholder="Search market…" style="width:200px"><select id="mk-tier"><option value="">All tiers</option><option value="1">Tier 1</option><option value="2">Tier 2</option></select></div></div>
      <div class="scroll" id="mk-table"></div>
    </div>`;
  chart($("#ch-sankey"), sankeyOption(a.flows, a.params));
  chart($("#ch-util"), utilOption(a.facilities, a.kpis));
  buildMap(a, b);
  $("#layer-chips").onclick = (e) => { const c = e.target.closest(".chip"); if (!c) return; S.mapLayer = c.dataset.l; $$("#layer-chips .chip").forEach((x) => x.classList.toggle("on", x === c)); paintCells(a, b); };
  marketTable(a, b);
  $("#mk-q").oninput = () => marketTable(a, b); $("#mk-tier").onchange = () => marketTable(a, b);
}

function buildMap(a, b) {
  const map = L.map("map", { preferCanvas: true, zoomControl: true, attributionControl: false, minZoom: 3, maxZoom: 10, zoomSnap: 0.25 });
  S.map = map;
  map.fitBounds([[24.5, -124.5], [49.3, -67]]);
  const rend = L.canvas({ padding: 0.4 });
  S._rend = rend;
  fetch("/static/us_states.geojson").then((r) => r.json()).then((g) => {
    L.geoJSON(g, { renderer: rend, style: { color: "#d8cbc1", weight: 0.8, fillColor: "#f7f1ec", fillOpacity: 1 }, interactive: false }).addTo(map).bringToBack();
    paintCells(a, b);
    drawOverlays(a);
  });
}
function paintCells(a, b) {
  const map = S.map; if (!map) return;
  if (!S.cellPolys) {
    S.cellPolys = new Map();
    const grp = L.layerGroup().addTo(map);
    S.boot.cells.forEach(([id]) => {
      let bd; try { bd = h3.cellToBoundary(id); } catch (e) { return; }
      const p = L.polygon(bd, { renderer: S._rend, weight: 0, fillOpacity: 0.85 });
      p._cell = id; p.on("click", () => cellPopup(p, a, b)); grp.addLayer(p); S.cellPolys.set(id, p);
    });
    S._cellGrp = grp;
  }
  const A = Object.fromEntries(a.cells.map((r) => [r[0], r])), B = Object.fromEntries((b.cells || []).map((r) => [r[0], r]));
  const dem = Object.fromEntries(S.boot.cells.map((r) => [r[0], r[2]]));
  const L_ = S.mapLayer;
  let legend = "";
  S.cellPolys.forEach((p, id) => {
    const r = A[id]; let col = "#ddd";
    if (L_ === "demand") col = rampColor(C.demand, Math.log10((dem[id] || 0.01) + 0.01), -1, 2);
    else if (!r) col = "#e5ddd8";
    else if (L_ === "days") col = r[2] == null ? C.short : rampColor(C.days, r[2], 0.5, 5.5);
    else if (L_ === "source") col = (SRC[r[1]] || SRC.UNMET).color;
    else if (L_ === "cost") col = rampColor(C.cost, r[3], 7, 15);
    else if (L_ === "dcost") { const q = B[id]; const d = q && r[3] != null && q[3] != null ? r[3] - q[3] : 0; col = Math.abs(d) < 0.05 ? "#e9e3df" : d > 0 ? rampColor(["#f9d5c7", "#f0a084", "#de6346", "#b7311d"], d, 0, 4) : rampColor(["#d4ebdc", "#93cba8", "#4ea77a", "#1f7a4f"], -d, 0, 4); }
    p.setStyle({ fillColor: col, fillOpacity: L_ === "demand" ? 0.9 : 0.82 });
  });
  const ramp = (cols) => `<span class="ramp">${cols.map((c) => `<i style="background:${c}"></i>`).join("")}</span>`;
  if (L_ === "demand") legend = `E-com orders/day per cell: 0.1 ${ramp(C.demand)} 100+ · log scale · H3 res 5 (res 4 in sparse areas)`;
  if (L_ === "days") legend = `Avg delivery days: 1 ${ramp(C.days)} 5+`;
  if (L_ === "source") legend = Object.values(SRC).map((s) => `<span><span class="sw" style="background:${s.color}"></span>${s.label}</span>`).join("") + `<span class="muted">· primary fulfillment source per cell</span>`;
  if (L_ === "cost") legend = `Fulfillment cost per order: $7 ${ramp(C.cost)} $15+`;
  if (L_ === "dcost") legend = `Cost/order vs ref: cheaper ${ramp(["#1f7a4f", "#4ea77a", "#93cba8", "#e9e3df", "#f0a084", "#de6346", "#b7311d"])} costlier`;
  $("#legend").innerHTML = legend;
}
function cellPopup(p, a, b) {
  const r = a.cells.find((x) => x[0] === p._cell), q = (b.cells || []).find((x) => x[0] === p._cell);
  const bc = S.boot.cells.find((x) => x[0] === p._cell); const m = mkById()[bc?.[1]];
  const row = (l, v, w) => `<tr><td>${l}</td><td>${v}</td>${w !== undefined ? `<td class="muted">${w}</td>` : ""}</tr>`;
  p.bindPopup(`<div class="pop"><h4>${esc(m?.market_name || "")} · <span class="muted">${p._cell}</span></h4><table>
    <tr><td></td><td>${esc(a.meta.scenario_name.split(" · ")[0])}</td><td class="muted">ref</td></tr>
    ${row("Orders/day", num(r?.[9], 1), num(q?.[9], 1))}
    ${row("Primary source", r ? SRC[r[1]]?.label || "—" : "—", q ? SRC[q[1]]?.label || "—" : "—")}
    ${row("Avg delivery days", num(r?.[2], 2), num(q?.[2], 2))}
    ${row("Cost / order", money(r?.[3]), money(q?.[3]))}
    ${row("≤ 2-day share", pct(r?.[5], 0), pct(q?.[5], 0))}
    ${row("Ship-from-store share", pct(r?.[6], 0), pct(q?.[6], 0))}
    ${row("2-day air share", pct(r?.[7], 0), pct(q?.[7], 0))}
  </table></div>`).openPopup();
}
function drawOverlays(a) {
  const map = S.map, fac = facById();
  const flowGrp = L.layerGroup().addTo(map), storeGrp = L.layerGroup().addTo(map), dcGrp = L.layerGroup().addTo(map);
  const agg = {};
  a.lane_flows.forEach((f) => { const k = f.node_id + "|" + f.market_id + "|" + f.source; agg[k] = (agg[k] || 0) + f.orders; });
  const mk = mkById();
  Object.entries(agg).sort((x, y) => x[1] - y[1]).forEach(([k, v]) => {
    const [nid, mid, src] = k.split("|"); const n = fac[nid], m = mk[mid];
    if (!n || !m || v < (src === "DC_AIR2" ? 40 : 150)) return;
    L.polyline([[n.lat, n.lon], [m.lat, m.lon]], { renderer: S._rend, color: src === "DC_AIR2" ? C.air : C.plum, weight: Math.min(6, 0.5 + Math.sqrt(v) / 11), opacity: 0.38, dashArray: src === "DC_AIR2" ? "4 5" : null, interactive: false }).addTo(flowGrp);
  });
  const su = Object.fromEntries(a.stores.map((r) => [r[0], r]));
  S.boot.stores.forEach(([id, lat, lon, sfs, cap, mid]) => {
    const r = su[id]; const shipping = r && r[1] > 0.5;
    L.circleMarker([lat, lon], { renderer: S._rend, radius: shipping ? 3.4 : 2, weight: shipping ? 0.8 : 0, color: "#fff", fillColor: sfs ? C.sfs : "#b5aab3", fillOpacity: shipping ? 0.95 : 0.55 })
      .bindTooltip(`${id} · ${mk[mid]?.market_name || ""}<br>${sfs ? `SFS: ${r ? num(r[1], 1) + " / " + num(r[2], 0) + " orders/day" : "idle"}` : "No ship-from-store"}`).addTo(storeGrp);
  });
  const res = Object.fromEntries(a.facilities.map((f) => [f.node_id, f]));
  S.boot.facilities.forEach((f) => {
    const r = res[f.node_id]; const cand = f.node_type === "CANDIDATE_FC"; const on = r && r.active;
    const cls = cand ? `cand ${on ? "on" : ""}` : on ? "" : "off";
    const icon = L.divIcon({ className: "", html: `<div class="dc-icon ${cls}"></div>`, iconSize: [16, 16], iconAnchor: [8, 8] });
    const mkr = L.marker([f.lat, f.lon], { icon, zIndexOffset: 1000 }).addTo(dcGrp);
    mkr.bindTooltip(`${f.node_name.replace(" (candidate)", "")}${on ? " · " + pct(r.utilization, 0) : cand ? " · candidate" : " · off"}`, { permanent: !cand || on, direction: "right", offset: [9, 0], className: "dc-label" });
    mkr.bindPopup(`<div class="pop"><h4>${esc(f.node_name)}</h4><table>
      <tr><td>Role</td><td>${esc(f.role)}</td></tr><tr><td>Capacity</td><td>${num(r?.capacity || f.ship_capacity_day)} orders/day</td></tr>
      <tr><td>Shipped</td><td>${num(r?.orders)} orders/day</td></tr><tr><td>Utilization</td><td>${pct(r?.utilization)}</td></tr>
      <tr><td>2-day air</td><td>${num(r?.air_orders)} orders/day</td></tr><tr><td>Ship cost</td><td>${money(r?.ship_cost, 0)}/day</td></tr></table></div>`);
  });
  $("#tg-flows").onchange = (e) => (e.target.checked ? flowGrp.addTo(map) : flowGrp.remove());
  $("#tg-stores").onchange = (e) => (e.target.checked ? storeGrp.addTo(map) : storeGrp.remove());
}
function marketTable(a, b) {
  const q = ($("#mk-q")?.value || "").toLowerCase(), tier = $("#mk-tier")?.value;
  const B = Object.fromEntries(b.markets.map((m) => [m.market_id, m]));
  const key = S._mkSort || "demand", dir = S._mkDir || -1;
  let rows = a.markets.filter((m) => (!q || m.market_name.toLowerCase().includes(q)) && (!tier || String(m.tier) === tier));
  rows.sort((x, y) => dir * ((x[key] ?? -1) - (y[key] ?? -1)));
  const th = (k, l, cls = "num") => `<th class="${cls}" data-k="${k}">${l}${key === k ? (dir < 0 ? " ↓" : " ↑") : ""}</th>`;
  const dlt = (v, w, f, better) => { if (v == null || w == null) return ""; const d = v - w; if (Math.abs(d) < 1e-3) return ""; const good = better === "down" ? d < 0 : d > 0; return ` <span class="${good ? "neg" : "pos"}" style="font-size:11px">${d > 0 ? "+" : "−"}${f(Math.abs(d))}</span>`; };
  $("#mk-table").innerHTML = `<table class="t"><thead><tr><th data-k="market_name" class="">Market</th><th>Promise</th>${th("demand", "Orders/day")}${th("two_day_pct", "≤ 2-day")}${th("on_target_pct", "On promise")}${th("cost_per_order", "Cost/order")}${th("avg_days", "Avg days")}<th>Mix · DC / air / SFS</th>${th("unmet", "Shortfall")}</tr></thead><tbody>
    ${rows.map((m) => { const r = B[m.market_id] || {}; return `<tr data-m="${m.market_id}" class="${S.marketSel === m.market_id ? "sel" : ""}">
      <td><b>${esc(m.market_name)}</b></td><td><span class="tier ${m.tier === 1 ? "t1" : ""}">T${m.tier} · ${m.target_days}d</span></td>
      <td class="num">${num(m.demand)}</td>
      <td class="num">${pct(m.two_day_pct, 0)}${dlt(m.two_day_pct, r.two_day_pct, (x) => (x * 100).toFixed(0) + "pt", "up")}</td>
      <td class="num">${pct(m.on_target_pct, 0)}</td>
      <td class="num">${money(m.cost_per_order)}${dlt(m.cost_per_order, r.cost_per_order, (x) => "$" + x.toFixed(2), "down")}</td>
      <td class="num">${num(m.avg_days, 2)}</td><td>${mixBar(m)}</td><td class="num">${m.unmet > 0.5 ? num(m.unmet) : "—"}</td></tr>`; }).join("")}
  </tbody></table>`;
  $$("#mk-table th[data-k]").forEach((t) => (t.onclick = () => { const k = t.dataset.k; if (k === "market_name") return; S._mkDir = S._mkSort === k ? -(S._mkDir || -1) : -1; S._mkSort = k; marketTable(a, b); }));
  $$("#mk-table tr[data-m]").forEach((tr) => (tr.onclick = () => { S.marketSel = tr.dataset.m; const m = mkById()[tr.dataset.m]; if (m && S.map) S.map.flyTo([m.lat, m.lon], m.market_type === "Metro" ? 7.5 : 6, { duration: 0.8 }); $$("#mk-table tr").forEach((x) => x.classList.toggle("sel", x === tr)); }));
}

/* ---------------- SCENARIO STUDIO ---------------- */
const LEVERS = [
  { sec: "Service policy", n: 1, fields: [
    { k: "tier1_markets", label: "Markets on the fast promise", type: "range", min: 0, max: 120, step: 1, fmt: (v) => (v == 0 ? "none" : "Top " + v), hint: () => topMarketsHint() },
    { k: "tier1_target_days", label: "Fast-tier promise", type: "seg", opts: [1, 2, 3], fmt: (v) => v + "-day" },
    { k: "tier2_target_days", label: "Everyone else", type: "seg", opts: [2, 3, 4, 5], fmt: (v) => v + "-day" },
    { k: "late_penalty", label: "Penalty per order-day late", type: "range", min: 0, max: 40, step: 1, fmt: (v) => "$" + v, hint: () => "How hard the promise is enforced. $0 = cost-only; $40 ≈ hard constraint." },
  ] },
  { sec: "Demand", n: 2, fields: [
    { k: "ecom_multiplier", label: "E-commerce demand vs today", type: "range", min: 0.5, max: 4, step: 0.05, fmt: (v) => (v >= 1 ? "+" : "−") + Math.abs(Math.round((v - 1) * 100)) + "%" },
    { k: "market_surge", label: "Market-specific surge", type: "marketmult", map: "market_multipliers", min: 1, max: 3, step: 0.1 },
  ] },
  { sec: "Ship-from-store", n: 3, fields: [
    { k: "sfs_enabled", label: "Ship-from-store enabled", type: "toggle" },
    { k: "sfs_capacity_multiplier", label: "Store ship capacity (all stores)", type: "range", min: 0.25, max: 3, step: 0.05, fmt: (v) => v.toFixed(2) + "×" },
    { k: "sfs_cap", label: "Constrain one market's stores", type: "marketmult", map: "sfs_market_caps", min: 0, max: 1, step: 0.05 },
    { k: "sfs_max_share", label: "Max share of orders shippable from store", type: "range", min: 0.2, max: 1, step: 0.05, fmt: (v) => pct(v, 0), hint: () => "Share of a basket that's fully in stock at a store (assortment depth)." },
    { k: "store_pick_cost", label: "Store pick & pack cost", type: "range", min: 2, max: 8, step: 0.1, fmt: (v) => "$" + v.toFixed(2) },
  ] },
  { sec: "Network nodes", n: 4, fields: [
    { k: "nodes", label: "Facilities", type: "nodes" },
    { k: "dc_capacity_multiplier", label: "DC capacity vs today", type: "range", min: 0.5, max: 2, step: 0.05, fmt: (v) => v.toFixed(2) + "×" },
    { k: "dc_pick_cost", label: "DC pick & pack cost", type: "range", min: 1, max: 4, step: 0.05, fmt: (v) => "$" + v.toFixed(2) },
  ] },
  { sec: "Transportation", n: 5, fields: [
    { k: "air_enabled", label: "2-day air allowed", type: "toggle" },
    { k: "air_cost_multiplier", label: "Air rate vs rate card", type: "range", min: 0.5, max: 2, step: 0.05, fmt: (v) => v.toFixed(2) + "×" },
    { k: "unmet_penalty", label: "Cost of a capacity shortfall order", type: "range", min: 10, max: 100, step: 1, fmt: (v) => "$" + v },
  ] },
];
function topMarketsHint() {
  const n = S.form?.tier1_markets || 0; if (!n) return "No market gets a faster promise.";
  const ms = S.boot.markets.filter((m) => m.metro_rank && m.metro_rank <= n).sort((a, b) => a.metro_rank - b.metro_rank);
  const share = ms.reduce((s, m) => s + m.ecom_orders_day, 0) / S.boot.stats.orders_day;
  return `${ms.slice(0, 5).map((m) => m.market_name).join(", ")}${n > 5 ? ` + ${n - 5} more` : ""} · ${pct(share, 0)} of demand`;
}
function marketOptions(sel) {
  return S.boot.markets.slice(0, 60).map((m) => `<option value="${m.market_id}" ${m.market_id === sel ? "selected" : ""}>${esc(m.market_name)}</option>`).join("");
}
function fieldHtml(f) {
  const v = S.form[f.k];
  if (f.type === "range") return `<div class="field"><div class="fl"><span>${f.label}</span><output id="o-${f.k}">${f.fmt(v)}</output></div><input type="range" data-k="${f.k}" min="${f.min}" max="${f.max}" step="${f.step}" value="${v}" style="--p:${((v - f.min) / (f.max - f.min)) * 100}%">${f.hint ? `<div class="fh" id="h-${f.k}">${f.hint()}</div>` : ""}</div>`;
  if (f.type === "seg") return `<div class="field"><div class="fl"><span>${f.label}</span></div><div class="seg" data-k="${f.k}">${f.opts.map((o) => `<button class="${o == v ? "on" : ""}" data-v="${o}">${f.fmt(o)}</button>`).join("")}</div></div>`;
  if (f.type === "toggle") return `<div class="tog"><span>${f.label}</span><label class="switch"><input type="checkbox" data-k="${f.k}" ${v ? "checked" : ""}><span></span></label></div>`;
  if (f.type === "marketmult") {
    const entries = Object.entries(S.form[f.map] || {}); const [mid, mv] = entries[0] || ["", f.k === "sfs_cap" ? 0.5 : 1.5];
    return `<div class="field"><div class="fl"><span>${f.label}</span><output id="o-${f.k}">${mid ? (f.k === "sfs_cap" ? "−" + Math.round((1 - mv) * 100) + "%" : "+" + Math.round((mv - 1) * 100) + "%") : "off"}</output></div>
      <div class="row"><select data-mm="${f.k}"><option value="">— none —</option>${marketOptions(mid)}</select><input type="range" data-mmv="${f.k}" min="${f.min}" max="${f.max}" step="${f.step}" value="${mv}" style="--p:${((mv - f.min) / (f.max - f.min)) * 100}%" ${mid ? "" : "disabled"}></div></div>`;
  }
  if (f.type === "nodes") {
    const fac = S.boot.facilities;
    return `<div class="field"><div class="fl"><span>${f.label}</span></div><div class="nodes-grid">${fac.map((n) => {
      const cand = n.node_type === "CANDIDATE_FC"; const on = cand ? S.form.nodes_on.includes(n.node_id) : !S.form.nodes_off.includes(n.node_id);
      return `<label class="nodecheck ${cand ? "cand" : ""} ${on ? "on" : ""}"><input type="checkbox" data-node="${n.node_id}" ${on ? "checked" : ""}>${esc(n.node_name.replace(" (candidate)", ""))}${cand ? " <span class='muted'>new</span>" : ""}</label>`;
    }).join("")}</div><div class="fh">Dashed = candidate fulfillment center (15K orders/day). Fixed/opening costs are a network-design question — see How it works.</div></div>`;
  }
  return "";
}
function builderHtml() {
  return `
    <div class="ask"><div class="fl" style="font-weight:700;margin-bottom:6px">✨ Describe a scenario</div>
      <textarea id="ask-q" placeholder="e.g. Top 40 markets on 2-day, e-com up 80%, and Miami stores can only ship half their usual volume"></textarea>
      <div class="row ex" style="justify-content:space-between"><div class="chips">
        <span class="chip sm" data-ex="Next-day for the top 10 markets, everyone else 3-day">Next-day top 10</span>
        <span class="chip sm" data-ex="E-com triples and we open Lakeland and Kent FCs">E-com 3× + 2 FCs</span>
        <span class="chip sm" data-ex="Turn off ship-from-store entirely with the top 25 on 2-day">No SFS</span></div>
        <button class="btn dark" id="ask-go" style="flex:none">Ask</button></div>
      <div id="ask-out"></div></div>
    <div class="sec"><div class="row"><span style="flex:none;font-size:12px;font-weight:600">Start from</span><select id="start-from">${S.boot.scenarios.filter((s) => s.scenario_group !== "Sweep").map((s) => `<option value="${s.scenario_id}">${esc(s.scenario_name)}</option>`).join("")}</select></div></div>
    ${LEVERS.map((g) => `<div class="sec"><h4><b>${g.n}</b>${g.sec}</h4>${g.fields.map(fieldHtml).join("")}</div>`).join("")}
    <div class="run-bar"><input type="text" id="run-name" placeholder="Scenario name" value="${esc(S.form._name || "My scenario")}">
      <button class="btn lg" id="run-go" style="width:100%;justify-content:center">Solve with HiGHS →</button></div>`;
}
function bindBuilder() {
  const el = $("#builder");
  el.oninput = (e) => {
    const t = e.target;
    if (t.type === "range") t.style.setProperty("--p", ((t.value - t.min) / (t.max - t.min)) * 100 + "%");
    if (t.matches("input[type=range][data-k]")) { const k = t.dataset.k; S.form[k] = parseFloat(t.value); const f = LEVERS.flatMap((g) => g.fields).find((x) => x.k === k); $("#o-" + k).textContent = f.fmt(S.form[k]); if (f.hint) $("#h-" + k).textContent = f.hint(); }
    if (t.matches("input[type=range][data-mmv]")) { const k = t.dataset.mmv; const f = LEVERS.flatMap((g) => g.fields).find((x) => x.k === k); const mid = $(`select[data-mm=${k}]`).value; if (mid) { S.form[f.map] = { [mid]: parseFloat(t.value) }; $("#o-" + k).textContent = k === "sfs_cap" ? "−" + Math.round((1 - t.value) * 100) + "%" : "+" + Math.round((t.value - 1) * 100) + "%"; } }
  };
  el.onchange = (e) => {
    const t = e.target;
    if (t.matches("input[type=checkbox][data-k]")) S.form[t.dataset.k] = t.checked;
    if (t.matches("select[data-mm]")) { const k = t.dataset.mm; const f = LEVERS.flatMap((g) => g.fields).find((x) => x.k === k); const rng = $(`input[data-mmv=${k}]`); rng.disabled = !t.value; S.form[f.map] = t.value ? { [t.value]: parseFloat(rng.value) } : {}; $("#o-" + k).textContent = t.value ? (k === "sfs_cap" ? "−" + Math.round((1 - rng.value) * 100) + "%" : "+" + Math.round((rng.value - 1) * 100) + "%") : "off"; }
    if (t.matches("input[data-node]")) { const id = t.dataset.node; const cand = id.startsWith("FC-"); const lab = t.closest(".nodecheck"); lab.classList.toggle("on", t.checked);
      if (cand) S.form.nodes_on = t.checked ? [...new Set([...S.form.nodes_on, id])] : S.form.nodes_on.filter((x) => x !== id);
      else S.form.nodes_off = t.checked ? S.form.nodes_off.filter((x) => x !== id) : [...new Set([...S.form.nodes_off, id])]; }
    if (t.id === "start-from") loadForm(t.value);
  };
  el.onclick = (e) => {
    const b = e.target.closest(".seg button"); if (b) { const seg = b.parentElement; S.form[seg.dataset.k] = parseFloat(b.dataset.v); $$("button", seg).forEach((x) => x.classList.toggle("on", x === b)); }
    const ex = e.target.closest("[data-ex]"); if (ex) $("#ask-q").value = ex.dataset.ex;
  };
  $("#ask-go").onclick = askAssistant;
  $("#run-go").onclick = runScenario;
}
async function loadForm(id) {
  const s = scenMeta(id); const p = { ...S.boot.defaults, ...JSON.parse(s.params_json) };
  S.form = { ...p, _name: s.scenario_name.split(" · ").slice(-1)[0] + " (copy)" };
  $("#builder").innerHTML = builderHtml(); $("#start-from").value = id; bindBuilder();
}
function formParams() { const p = { ...S.form }; delete p._name; return p; }
async function askAssistant() {
  const q = $("#ask-q").value.trim(); if (!q) return;
  const btn = $("#ask-go"); btn.disabled = true; btn.textContent = "Thinking…";
  try {
    const r = await api("/api/assistant/scenario", { method: "POST", body: { message: q, current: formParams() } });
    S.form = { ...S.boot.defaults, ...r.params, _name: r.name };
    const keep = $("#start-from").value; $("#builder").innerHTML = builderHtml(); $("#start-from").value = keep; bindBuilder();
    $("#ask-q").value = q; $("#run-name").value = r.name;
    $("#ask-out").innerHTML = `<div class="ai-note"><b>${esc(r.name)}</b><br>${esc(r.explanation || "")}<br><span class="muted">Levers updated below — review, then solve.</span></div>`;
  } catch (e) { toast("Assistant: " + e.message); } finally { btn.disabled = false; btn.textContent = "Ask"; }
}
async function renderStudio(view) {
  if (!S.form) { const s = scenMeta("S01_DIFF_SERVICE"); S.form = { ...S.boot.defaults, ...JSON.parse(s.params_json), _name: "My scenario" }; }
  view.innerHTML = `<div class="grid g-studio"><div class="card builder" id="builder">${builderHtml()}</div><div id="results"></div></div>`;
  bindBuilder();
  if (S.lastRun?.scenario_id && S.scen[S.lastRun.scenario_id]) showResult(S.lastRun.scenario_id); else showEmpty();
}
function showEmpty() {
  const users = S.boot.scenarios.filter((s) => s.scenario_group === "User");
  $("#results").innerHTML = `<div class="card empty"><div class="big">Build a scenario, then solve it</div>
    <p>The engine assigns every H3 demand cell's orders to the cheapest DC, 2-day air or ship-from-store option that keeps the promise, within node capacity.</p>
    <div class="lp-size">${num(S.boot.stats.cells)} demand cells × ${num(S.boot.stats.nodes)} nodes · ${num(S.boot.stats.lanes)} candidate lanes → linear program, solved with HiGHS</div></div>
    ${users.length ? `<div class="card mt"><h3>Your saved scenarios</h3><p class="hint">Stored in <code>${S.boot.catalog}.${S.boot.schema}.scenarios</code> — visible to Genie, dashboards and every planner</p>${userTable(users)}</div>` : ""}`;
  bindUserTable();
}
function userTable(users) {
  return `<table class="t"><thead><tr><th>Scenario</th><th>By</th><th class="num">Cost/order</th><th class="num">≤ 2-day</th><th class="num">SFS</th><th></th></tr></thead><tbody>
  ${users.map((s) => `<tr><td><b>${esc(s.scenario_name)}</b></td><td class="muted">${esc((s.created_by || "").split("@")[0])}</td><td class="num">${money(s.cost_per_order)}</td><td class="num">${pct(s.two_day_pct)}</td><td class="num">${pct(s.sfs_share)}</td>
  <td class="num"><button class="tablink" data-open="${s.scenario_id}">Open</button> · <button class="tablink" data-del="${s.scenario_id}">Archive</button></td></tr>`).join("")}</tbody></table>`;
}
function bindUserTable() {
  $$("[data-open]").forEach((b) => (b.onclick = async () => { await getScen(b.dataset.open); S.lastRun = { scenario_id: b.dataset.open }; showResult(b.dataset.open); }));
  $$("[data-del]").forEach((b) => (b.onclick = async () => { if (!confirm("Archive this scenario? It stays in the Lakebase registry and audit trail.")) return; await api(`/api/scenarios/${b.dataset.del}`, { method: "DELETE" }); delete S.scen[b.dataset.del]; await refreshScenarios(); showEmpty(); toast("Scenario archived in Lakebase"); }));
}
async function runScenario() {
  const name = $("#run-name").value.trim() || "My scenario";
  const btn = $("#run-go"); btn.disabled = true;
  const out = $("#results");
  const lpVars = Math.round(S.boot.stats.lanes * 0.27);
  out.innerHTML = `<div class="card"><h3>Solving “${esc(name)}”</h3><p class="hint">Same engine as the scheduled Databricks job — netopt_core.py + HiGHS</p>
    <div class="steps" id="steps">
      <div class="step" data-s="queued"><div class="dot"></div>Assemble inputs from Unity Catalog · ${num(S.boot.stats.cells)} cells, ${num(S.boot.stats.nodes)} nodes</div>
      <div class="step" data-s="solving"><div class="dot"></div>Build & solve the fulfillment-flow LP with HiGHS</div>
      <div class="step" data-s="persisting"><div class="dot"></div>Write results to Delta · scenarios, KPIs, node, market, flow & cell tables</div>
      <div class="step" data-s="done"><div class="dot"></div>Ready</div></div>
    <div class="lp-size" id="lp-size">≈ ${num(lpVars)}–${num(lpVars * 1.5)} decision variables after lane pruning · ${num(S.boot.stats.cells * 2 + S.boot.stats.nodes)} constraints</div>
    <div class="muted" id="elapsed" style="margin-top:8px"></div></div>`;
  try {
    const run = await api("/api/runs", { method: "POST", body: { name, description: describeForm(), params: formParams() } });
    const order = ["queued", "solving", "persisting", "done"];
    let st;
    while (true) {
      st = await api(`/api/runs/${run.run_id}`);
      const i = order.indexOf(st.stage);
      $$("#steps .step").forEach((el, j) => { el.classList.toggle("done", j < i || st.stage === "done"); el.classList.toggle("on", j === i && st.stage !== "done"); });
      $("#elapsed").textContent = `${st.elapsed}s elapsed` + (st.kpis ? ` · solved in ${st.kpis.solve_seconds}s (${st.kpis.solver}, ${num(st.kpis.n_arcs)} lanes, ${st.kpis.status})` : "");
      if (st.stage === "error") throw new Error(st.error);
      if (st.kpis && !S.scen[run.scenario_id]) { try { S.scen[run.scenario_id] = await api(`/api/scenarios/${run.scenario_id}`); } catch (e) {} }
      if (st.stage === "persisting" && S.scen[run.scenario_id] && !S._shown) { S._shown = true; }
      if (st.stage === "done") break;
      await new Promise((r) => setTimeout(r, 700));
    }
    S._shown = false;
    await refreshScenarios();
    delete S.scen[run.scenario_id];
    await getScen(run.scenario_id);
    S.lastRun = { scenario_id: run.scenario_id };
    showResult(run.scenario_id, st);
    toast(`Scenario ${run.scenario_id} captured in Lakebase · results in Unity Catalog`);
  } catch (e) { out.innerHTML = `<div class="card empty"><div class="big">Run failed</div>${esc(e.message)}</div>`; }
  finally { btn.disabled = false; }
}
function describeForm() {
  const f = S.form; const bits = [];
  bits.push(f.tier1_markets ? `Top-${f.tier1_markets} on ${f.tier1_target_days}-day, others ${f.tier2_target_days}-day` : `${f.tier2_target_days}-day promise everywhere`);
  if (f.ecom_multiplier != 1) bits.push(`e-com ${f.ecom_multiplier >= 1 ? "+" : "−"}${Math.abs(Math.round((f.ecom_multiplier - 1) * 100))}%`);
  Object.entries(f.sfs_market_caps || {}).forEach(([m, v]) => bits.push(`SFS ${mkById()[m]?.market_name} ×${v}`));
  if (!f.sfs_enabled) bits.push("no ship-from-store");
  if (f.nodes_on.length) bits.push("+" + f.nodes_on.join(", "));
  if (f.nodes_off.length) bits.push("closed " + f.nodes_off.join(", "));
  return bits.join(" · ");
}
async function showResult(sid, st) {
  const [a, b] = await Promise.all([getScen(sid), getScen("S00_BASELINE")]);
  const s1 = await getScen("S01_DIFF_SERVICE");
  $("#results").innerHTML = `
    <div class="card" style="margin-bottom:16px"><div class="card-head"><div><h3>${esc(a.meta.scenario_name)}</h3><p class="hint" style="margin:0">${esc(a.meta.description || "")} · ${a.kpis.status} in ${a.kpis.solve_seconds}s with HiGHS ${a.kpis.solver || ""} · scenario ID <code>${sid}</code> captured in Lakebase · results in Unity Catalog</p></div>
      <div class="row" style="flex:none"><button class="btn ghost" id="r-reg">Registry</button><button class="btn ghost" id="r-map">Open on map</button><button class="btn ghost" id="r-cmp">Compare</button><button class="btn dark" id="r-ai">✨ Explain</button></div></div>
      <div id="ai-box"></div></div>
    ${kpiRow(a.kpis, b.kpis)}
    <div class="grid g-2 mt">
      <div class="card"><h3>Fulfillment flow</h3><p class="hint">Origin → mode → promise tier · orders/day</p><div class="chart" id="r-sankey"></div></div>
      <div class="card"><h3>Node utilization</h3><p class="hint">Where capacity binds</p><div class="chart" id="r-util"></div></div>
    </div>
    <div class="card mt"><h3>Biggest market moves vs baseline</h3><p class="hint">Cost per order change, top 12 markets by impact</p><div class="chart" id="r-moves" style="height:300px"></div></div>`;
  chart($("#r-sankey"), sankeyOption(a.flows, a.params));
  chart($("#r-util"), utilOption(a.facilities, a.kpis));
  const B = Object.fromEntries(b.markets.map((m) => [m.market_id, m]));
  const mv = a.markets.map((m) => ({ n: m.market_name, d: (m.cost_per_order || 0) - (B[m.market_id]?.cost_per_order || 0), w: m.demand, t2: m.two_day_pct, t2b: B[m.market_id]?.two_day_pct }))
    .sort((x, y) => Math.abs(y.d * y.w) - Math.abs(x.d * x.w)).slice(0, 12).sort((x, y) => y.d - x.d);
  chart($("#r-moves"), {
    grid: { left: 170, right: 70, top: 6, bottom: 24 },
    tooltip: { ...TT, trigger: "item", formatter: (p) => { const r = mv[p.dataIndex]; return `<b>${esc(r.n)}</b><br>Cost/order ${r.d >= 0 ? "+" : "−"}${money(Math.abs(r.d))}<br>≤ 2-day ${pct(r.t2b, 0)} → ${pct(r.t2, 0)}<br>${num(r.w)} orders/day`; } },
    xAxis: { type: "value", ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => (v >= 0 ? "+$" : "−$") + Math.abs(v).toFixed(2) } },
    yAxis: { type: "category", data: mv.map((r) => r.n), inverse: true, ...AX, axisLabel: { color: C.ink2 } },
    series: [{ type: "bar", barWidth: 12, data: mv.map((r) => ({ value: r.d, itemStyle: { color: r.d > 0 ? "#de6346" : "#4ea77a", borderRadius: r.d > 0 ? [0, 4, 4, 0] : [4, 0, 0, 4] } })),
      label: { show: true, position: "right", fontSize: 11, color: C.ink2, formatter: (p) => { const r = mv[p.dataIndex]; return `≤2d ${pct(r.t2, 0)}`; } } }],
  });
  $("#r-reg").onclick = () => { S.regSel = sid; location.hash = "registry"; };
  $("#r-map").onclick = () => { S.active = sid; S.ref = "S00_BASELINE"; fillPickers(); location.hash = "network"; };
  $("#r-cmp").onclick = () => { S.compareSel = ["S00_BASELINE", "S01_DIFF_SERVICE", sid]; location.hash = "compare"; };
  $("#r-ai").onclick = () => explainInto($("#ai-box"), sid, "S00_BASELINE");
}
async function explainInto(box, sid, ref) {
  box.innerHTML = `<div class="ai-note">✨ Briefing the result…</div>`;
  try { const r = await api("/api/assistant/explain", { method: "POST", body: { scenario_id: sid, compare_id: ref } }); box.innerHTML = `<div class="ai-note md">${md(r.markdown)}</div>`; }
  catch (e) { box.innerHTML = `<div class="ai-note">Couldn't reach the model: ${esc(e.message)}</div>`; }
}
function md(s) {
  const lines = esc(s).split(/\n/); let out = "", inList = false;
  lines.forEach((l) => { l = l.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
    if (/^\s*[-*•]\s+/.test(l)) { if (!inList) { out += "<ul>"; inList = true; } out += `<li>${l.replace(/^\s*[-*•]\s+/, "")}</li>`; }
    else { if (inList) { out += "</ul>"; inList = false; } if (l.trim()) out += `<p>${l.replace(/^#+\s*/, "")}</p>`; } });
  return out + (inList ? "</ul>" : "");
}

/* ---------------- COMPARE ---------------- */
async function renderCompare(view) {
  const demo = ["S00_BASELINE", "S01_DIFF_SERVICE", "S02_STRESS_ECOM", "S03_STRESS_SFS", "S04_STRESS_COMBINED", "S05_NETWORK_OPTION"];
  if (!S.compareSel) S.compareSel = demo;
  const pool = S.boot.scenarios.filter((s) => s.scenario_group !== "Sweep" || s.sweep_id === "SW_FC");
  const sel = S.compareSel.filter((id) => pool.some((s) => s.scenario_id === id));
  const data = await Promise.all(sel.map(getScen));
  const stressMkt = Object.keys(data.find((d) => d.meta.scenario_id === "S03_STRESS_SFS")?.params.sfs_market_caps || {})[0] || "M008";
  if (!S.marketSel) S.marketSel = stressMkt;
  view.innerHTML = `
    <div class="card"><div class="card-head"><div><h3>Scenarios</h3><p class="hint" style="margin:0">Click to add or remove · first selected is the reference for deltas</p></div></div>
      <div class="chips" id="cmp-chips">${pool.map((s) => `<span class="chip sm ${sel.includes(s.scenario_id) ? "on" : ""}" data-id="${s.scenario_id}">${esc(s.scenario_name)}</span>`).join("")}</div></div>
    <div class="card mt"><h3>KPI matrix</h3><p class="hint">Δ vs ${esc(data[0]?.meta.scenario_name || "")}</p><div style="overflow-x:auto" id="cmp-matrix"></div></div>
    <div class="grid g-2 mt">
      <div class="card"><h3>Cost per order vs reference</h3><p class="hint">Change in fulfillment cost (ship + pick & pack) per order served · labels show the absolute value</p><div class="chart" id="c-cpo"></div></div>
      <div class="card"><h3>Fulfillment mix</h3><p class="hint">Share of orders by source</p><div class="chart" id="c-mix"></div></div>
    </div>
    <div class="card mt"><div class="card-head"><div><h3>Market drill-down</h3><p class="hint" style="margin:0">How one market responds across scenarios</p></div><select id="c-mkt">${marketOptions(S.marketSel)}</select></div>
      <div class="grid g-2"><div class="chart" id="c-mk1"></div><div class="chart" id="c-mk2"></div></div></div>
    <div class="card mt ai-card"><div class="card-head"><div><h3>✨ Executive readout</h3><p class="hint" style="margin:0">LLM briefing grounded in the solved KPIs (Databricks Foundation Model API)</p></div>
      <div class="row" style="flex:none"><select id="ai-a">${sel.map((id) => `<option value="${id}">${esc(scenName(id))}</option>`).join("")}</select><span class="muted" style="flex:none">vs</span><select id="ai-b">${sel.map((id) => `<option value="${id}">${esc(scenName(id))}</option>`).join("")}</select><button class="btn dark" id="ai-go" style="flex:none">Explain</button></div></div><div id="ai-out"></div></div>`;
  $("#cmp-chips").onclick = (e) => { const c = e.target.closest(".chip"); if (!c) return; const id = c.dataset.id; S.compareSel = sel.includes(id) ? sel.filter((x) => x !== id) : [...sel, id]; if (!S.compareSel.length) S.compareSel = [id]; route(); };
  const keys = [...KPIS, { k: "air_share", label: "2-day air share", f: pct }, { k: "sfs_utilization", label: "SFS store utilization", f: pct }, { k: "tier1_two_day_pct", label: "Fast-tier ≤ 2-day", f: pct, better: "up" }, { k: "demand_orders", label: "Demand (orders/day)", f: (v) => num(v) }, { k: "solve_seconds", label: "Solve time (s)", f: (v) => num(v, 1) }];
  const ref = data[0].kpis;
  $("#cmp-matrix").innerHTML = `<table class="t"><thead><tr><th>KPI</th>${data.map((d) => `<th class="num" style="white-space:normal;min-width:120px">${esc(d.meta.scenario_name)}</th>`).join("")}</tr></thead><tbody>
    ${keys.map((k) => `<tr><td>${k.label}</td>${data.map((d, i) => `<td class="num"><b>${k.f(d.kpis[k.k])}</b>${i ? deltaHtml(k, d.kpis[k.k], ref[k.k]).replace("vs ref", "") : ""}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
  const names = data.map((d) => d.meta.scenario_name.split(" · ").slice(-1)[0]);
  const cpo0 = data[0].kpis.cost_per_order;
  chart($("#c-cpo"), {
    grid: { left: 56, right: 20, top: 24, bottom: 70 },
    tooltip: { ...TT, trigger: "axis", axisPointer: { type: "shadow" }, formatter: (ps) => { const d = data[ps[0].dataIndex]; return `<b>${esc(d.meta.scenario_name)}</b><br>Cost/order ${money(d.kpis.cost_per_order)} (${ps[0].value >= 0 ? "+" : "−"}${money(Math.abs(ps[0].value))})`; } },
    xAxis: { type: "category", data: names, ...AX, axisLabel: { ...AX.axisLabel, interval: 0, width: 90, overflow: "break" } },
    yAxis: { type: "value", ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => (v >= 0 ? "+$" : "−$") + Math.abs(v).toFixed(2) } },
    series: [{ type: "bar", barWidth: 26, data: data.map((d) => ({ value: +(d.kpis.cost_per_order - cpo0).toFixed(4), itemStyle: { color: d.kpis.cost_per_order >= cpo0 ? C.plum : C.good, borderRadius: d.kpis.cost_per_order >= cpo0 ? [4, 4, 0, 0] : [0, 0, 4, 4] } })),
      label: { show: true, position: "top", fontSize: 11, color: C.ink2, formatter: (p) => money(data[p.dataIndex].kpis.cost_per_order) } }],
  });
  const mixS = [["DC_GROUND", "dc_ground_share"], ["DC_AIR2", "air_share"], ["SFS", "sfs_share"]];
  chart($("#c-mix"), {
    grid: { left: 50, right: 20, top: 34, bottom: 70 }, legend: { top: 0, textStyle: { color: C.ink2, fontSize: 11 }, itemWidth: 10, itemHeight: 10 },
    tooltip: { ...TT, trigger: "axis", axisPointer: { type: "shadow" }, valueFormatter: (v) => pct(v) },
    xAxis: { type: "category", data: names, ...AX, axisLabel: { ...AX.axisLabel, interval: 0, width: 90, overflow: "break" } },
    yAxis: { type: "value", max: 1, ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => v * 100 + "%" } },
    series: mixS.map(([s, k]) => ({ name: SRC[s].label, type: "bar", stack: "m", barWidth: 26, data: data.map((d) => d.kpis[k]), itemStyle: { color: SRC[s].color, borderColor: "#fff", borderWidth: 1 } })),
  });
  const drawMk = () => {
    const mid = $("#c-mkt").value; S.marketSel = mid;
    const rows = data.map((d) => d.markets.find((m) => m.market_id === mid) || {});
    chart($("#c-mk1"), {
      title: { text: `${mkById()[mid]?.market_name} · cost per order`, textStyle: { fontSize: 12, color: C.ink2, fontWeight: 600 } },
      grid: { left: 50, right: 20, top: 34, bottom: 70 }, tooltip: { ...TT, trigger: "axis", axisPointer: { type: "shadow" }, valueFormatter: (v) => money(v) },
      xAxis: { type: "category", data: names, ...AX, axisLabel: { ...AX.axisLabel, interval: 0, width: 90, overflow: "break" } },
      yAxis: { type: "value", ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => "$" + v } },
      series: [{ type: "bar", barWidth: 26, data: rows.map((r) => r.cost_per_order), itemStyle: { color: C.brand, borderRadius: [4, 4, 0, 0] }, label: { show: true, position: "top", fontSize: 11, color: C.ink2, formatter: (p) => money(p.value) } }],
    });
    chart($("#c-mk2"), {
      title: { text: `${mkById()[mid]?.market_name} · how orders are fulfilled`, textStyle: { fontSize: 12, color: C.ink2, fontWeight: 600 } },
      grid: { left: 50, right: 20, top: 50, bottom: 70 }, legend: { top: 20, textStyle: { color: C.ink2, fontSize: 11 }, itemWidth: 10, itemHeight: 10 },
      tooltip: { ...TT, trigger: "axis", axisPointer: { type: "shadow" }, valueFormatter: (v) => pct(v) },
      xAxis: { type: "category", data: names, ...AX, axisLabel: { ...AX.axisLabel, interval: 0, width: 90, overflow: "break" } },
      yAxis: { type: "value", max: 1, ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => v * 100 + "%" } },
      series: [["DC_GROUND", (r) => Math.max(0, 1 - (r.sfs_share || 0) - (r.air_share || 0))], ["DC_AIR2", (r) => r.air_share], ["SFS", (r) => r.sfs_share]].map(([s, fn]) => ({ name: SRC[s].label, type: "bar", stack: "m", barWidth: 26, data: rows.map(fn), itemStyle: { color: SRC[s].color, borderColor: "#fff", borderWidth: 1 } })),
    });
  };
  drawMk();
  $("#c-mkt").onchange = () => { S.charts.splice(-2).forEach((c) => c.dispose()); drawMk(); };
  if (sel.length > 1) $("#ai-a").value = sel[sel.length - 1];
  $("#ai-b").value = sel[0];
  $("#ai-go").onclick = () => explainInto($("#ai-out"), $("#ai-a").value, $("#ai-b").value);
}

/* ---------------- GENIE CHAT (floating, every page) ---------------- */
const G = { open: false, cid: null, turns: [], charts: [], meta: null };
function genieMount() {
  document.body.insertAdjacentHTML("beforeend", `
    <button id="genie-fab" title="Ask Genie"><span>✨</span>Ask Genie</button>
    <div id="genie-panel" aria-hidden="true">
      <div class="gp-head"><div><b>Genie</b><span>Ask anything about your network</span></div>
        <div class="gp-actions"><button id="gp-new" title="New conversation">↺</button><button id="gp-max" title="Expand">⤢</button><button id="gp-close" title="Close">✕</button></div></div>
      <div id="gp-thread"></div>
      <div class="gp-input"><input type="text" id="gp-in" placeholder="Ask about scenarios, markets, DCs, decisions…"><button id="gp-send" class="btn">↑</button></div>
    </div>`);
  $("#genie-fab").onclick = () => genieOpen();
  $("#gp-close").onclick = () => genieShow(false);
  $("#gp-max").onclick = () => { $("#genie-panel").classList.toggle("max"); G.charts.forEach((c) => c.resize()); };
  $("#gp-new").onclick = () => { G.cid = null; G.turns = []; genieDraw(); };
  $("#gp-send").onclick = () => genieAsk($("#gp-in").value);
  $("#gp-in").onkeydown = (e) => { if (e.key === "Enter") genieAsk(e.target.value); };
}
function genieShow(on) { G.open = on; $("#genie-panel").classList.toggle("on", on); $("#genie-fab").classList.toggle("hide", on); if (on) setTimeout(() => $("#gp-in").focus(), 150); }
async function genieOpen(q) {
  genieShow(true);
  if (!G.meta) { try { G.meta = await api("/api/genie"); } catch (e) { G.meta = { sample_questions: [] }; } }
  genieDraw();
  if (q && !G.turns.some((t) => t.q === q)) genieAsk(q);
}
function genieDraw() {
  const th = $("#gp-thread"); G.charts.forEach((c) => c.dispose()); G.charts = [];
  th.innerHTML = G.turns.length ? G.turns.map((t, i) => turnHtml(t, i)).join("") :
    `<div class="gp-empty"><div class="gp-hello">Hi${S.boot?.user ? " " + esc(S.boot.user.split("@")[0].split(".")[0].replace(/^./, (c) => c.toUpperCase())) : ""} 👋</div>
      <p>I can answer questions about every scenario, market, DC, store, sweep and decision — and show you the SQL behind each answer.</p>
      <div class="gp-sugg">${(G.meta?.sample_questions || []).slice(0, 5).map((q) => `<button data-fq="${esc(q)}">${esc(q)}</button>`).join("")}</div></div>`;
  G.turns.forEach((t, i) => { if (t.res && t.res.rows && t.res.rows.length) drawGenieChart(i, t.res); });
  $$("[data-sqlt]", th).forEach((b) => (b.onclick = () => { const el = $("#sql-" + b.dataset.sqlt); el.style.display = el.style.display === "none" ? "block" : "none"; }));
  $$("[data-fq]", th).forEach((b) => (b.onclick = () => genieAsk(b.dataset.fq)));
  th.scrollTop = th.scrollHeight;
}
async function genieAsk(q) {
  if (!q || !q.trim()) return;
  $("#gp-in").value = ""; const t = { q, status: "SUBMITTED" }; G.turns.push(t); genieDraw();
  try {
    const r = await api("/api/genie/ask", { method: "POST", body: { question: q, conversation_id: G.cid } });
    G.cid = r.conversation_id;
    while (true) {
      const m = await api(`/api/genie/${r.conversation_id}/${r.message_id}`);
      t.status = m.status; t.res = m;
      if (["COMPLETED", "FAILED", "CANCELLED"].includes(m.status)) break;
      genieDraw(); await new Promise((z) => setTimeout(z, 1500));
    }
  } catch (e) { t.status = "FAILED"; t.res = { error: e.message, rows: [], columns: [] }; }
  genieDraw();
}
function turnHtml(t, i) {
  const r = t.res || {};
  const busy = !["COMPLETED", "FAILED", "CANCELLED"].includes(t.status);
  const stage = { SUBMITTED: "Understanding the question", FILTERING_CONTEXT: "Finding the right tables", ASKING_AI: "Writing SQL", PENDING_WAREHOUSE: "Waiting for the warehouse", EXECUTING_QUERY: "Running SQL on the warehouse" }[t.status] || "Working";
  const fmtCell = (v) => { if (v == null) return "—"; const n = Number(v); return v !== "" && !isNaN(n) && /^-?\d/.test(v) ? n.toLocaleString("en-US", { maximumFractionDigits: 2 }) : esc(v); };
  return `<div class="turn"><div class="q">${esc(t.q)}</div>
    <div class="a">${busy ? `<div class="row muted" style="justify-content:flex-start;gap:10px"><div class="spinner" style="width:16px;height:16px;border-width:2px;flex:none"></div>${stage}…</div>` : ""}
      ${r.error ? `<div class="ai-note">Genie couldn't answer: ${esc(r.error)}</div>` : ""}
      ${r.text ? `<div class="md">${md(r.text)}</div>` : ""}
      ${!busy && r.rows && r.rows.length ? `<div class="chart short" id="gch-${i}" style="height:220px;margin-top:6px"></div>
        <div class="scroll" style="max-height:260px;margin-top:6px"><table class="t"><thead><tr>${r.columns.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${r.rows.slice(0, 50).map((row) => `<tr>${row.map((v) => `<td>${fmtCell(v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>` : ""}
      ${r.sql ? `<div style="margin-top:8px"><button class="tablink" data-sqlt="${i}">Show SQL${r.sql_description ? " · " + esc(r.sql_description).slice(0, 90) : ""}</button><pre class="lp-size" id="sql-${i}" style="display:none;white-space:pre-wrap">${esc(r.sql)}</pre></div>` : ""}
      ${!busy && r.suggested && r.suggested.length ? `<div class="chips" style="margin-top:10px">${r.suggested.map((q) => `<span class="chip sm" data-fq="${esc(q)}">${esc(q)}</span>`).join("")}</div>` : ""}
    </div></div>`;
}
function drawGenieChart(i, r) {
  const el = $("#gch-" + i); if (!el) return;
  const isNum = (j) => r.rows.every((row) => row[j] == null || (row[j] !== "" && !isNaN(Number(row[j]))));
  const lab = r.columns.findIndex((c, j) => !isNum(j)); const val = r.columns.findIndex((c, j) => isNum(j) && j !== lab);
  if (lab < 0 || val < 0 || r.rows.length < 2 || r.rows.length > 30) { el.remove(); return; }
  const rows = r.rows.map((x) => ({ k: String(x[lab]), v: Number(x[val]) }));
  const c = echarts.init(el); G.charts.push(c);
  c.setOption({ textStyle: { fontFamily: "Inter" }, grid: { left: 120, right: 56, top: 6, bottom: 20 }, tooltip: { ...TT, trigger: "item", formatter: (p) => `<b>${esc(p.name)}</b><br>${esc(r.columns[val])}: ${num(p.value, 2)}` },
    xAxis: { type: "value", ...AX }, yAxis: { type: "category", data: rows.map((x) => x.k.length > 20 ? x.k.slice(0, 19) + "…" : x.k), inverse: true, ...AX, axisLabel: { color: C.ink2, fontSize: 11 } },
    series: [{ type: "bar", barWidth: 10, data: rows.map((x) => x.v), itemStyle: { color: C.plum, borderRadius: [0, 4, 4, 0] }, label: { show: true, position: "right", fontSize: 10.5, color: C.ink2, formatter: (p) => num(p.value, Number.isInteger(p.value) ? 0 : 2) } }] });
}
window.addEventListener("resize", () => G.charts.forEach((c) => c.resize()));

/* ---------------- SCENARIO REGISTRY (Lakebase) ---------------- */
const DEC = {
  draft: { label: "Draft", color: "#8b838e" }, shortlisted: { label: "Shortlisted", color: "#2a78d6" },
  proposed: { label: "Proposed to leadership", color: "#c98500" }, approved: { label: "Approved", color: "#1f8a5b" },
  rejected: { label: "Rejected", color: "#d23b3a" }, archived: { label: "Archived", color: "#b5aab3" },
};
const GROUP_LABEL = { Demo: "Planning", User: "Planner runs", Sweep: "Sweeps" };
const decPill = (d) => `<span class="dec" style="--c:${(DEC[d] || DEC.draft).color}">${(DEC[d] || DEC.draft).label}</span>`;
async function renderRegistry(view) {
  const reg = await api(`/api/registry?include_archived=${S.regArch ? "true" : "false"}`);
  const st = reg.stats; const by = Object.fromEntries(st.by_decision.map((x) => [x.decision_status, x.n]));
  const groups = S.regGroups || (S.regGroups = new Set(["Demo", "User"]));
  const decF = S.regDec || null;
  const rows = reg.rows.filter((r) => groups.has(r.scenario_group) && (!decF || r.decision_status === decF));
  view.innerHTML = `
    <div class="grid g-kpi" style="grid-template-columns:repeat(6,minmax(0,1fr))">
      <div class="card kpi"><div class="lab">Scenarios captured</div><div class="val">${num(st.scenarios)}</div><div class="delta">by scenario ID</div></div>
      <div class="card kpi"><div class="lab">Solver runs logged</div><div class="val">${num(st.runs)}</div><div class="delta">in-app + jobs</div></div>
      <div class="card kpi"><div class="lab">Audit events</div><div class="val">${num(st.events)}</div><div class="delta">last ${st.last_event ? new Date(st.last_event).toLocaleString() : "—"}</div></div>
      <div class="card kpi"><div class="lab">Shortlisted</div><div class="val">${num(by.shortlisted || 0)}</div><div class="delta">&nbsp;</div></div>
      <div class="card kpi"><div class="lab">Proposed to leadership</div><div class="val">${num(by.proposed || 0)}</div><div class="delta">&nbsp;</div></div>
      <div class="card kpi hero"><div class="lab">Approved</div><div class="val">${num(by.approved || 0)}</div><div class="delta">&nbsp;</div></div>
    </div>
    <div class="grid mt" style="grid-template-columns:minmax(0,1.5fr) minmax(380px,1fr);align-items:start">
      <div class="card"><div class="card-head"><div><h3>Registry</h3><p class="hint" style="margin:0">Lakebase · synced to Unity Catalog · click a row for details & decisions</p></div>
        <div class="row" style="flex:none;gap:14px"><div class="chips" id="rg-g">${["Demo", "User", "Sweep"].map((g) => `<span class="chip sm ${groups.has(g) ? "on" : ""}" data-g="${g}">${GROUP_LABEL[g]}</span>`).join("")}</div>
        <select id="rg-d"><option value="">All decisions</option>${reg.decisions.map((d) => `<option value="${d}" ${decF === d ? "selected" : ""}>${DEC[d].label}</option>`).join("")}</select>
        <label class="row" style="flex:none;gap:6px;font-size:12px"><input type="checkbox" id="rg-a" ${S.regArch ? "checked" : ""}> archived</label></div></div>
        <div class="scroll" style="max-height:640px"><table class="t"><thead><tr><th>Scenario ID</th><th>Scenario</th><th>Decision</th><th class="num">Cost/order</th><th class="num">≤ 2-day</th><th class="num">Runs</th><th>Created</th><th>By</th></tr></thead><tbody>
        ${rows.map((r) => `<tr data-sid="${r.scenario_id}" class="${S.regSel === r.scenario_id ? "sel" : ""}"><td><code style="font-size:11.5px">${r.scenario_id}</code></td><td><b>${esc(r.scenario_name)}</b><div class="muted" style="font-size:11px">${GROUP_LABEL[r.scenario_group] || esc(r.scenario_group)}${r.sweep_id ? " · " + r.sweep_id : ""}</div></td>
          <td>${decPill(r.decision_status)}</td><td class="num">${money(r.cost_per_order)}</td><td class="num">${pct(r.two_day_pct)}</td><td class="num">${r.n_runs}</td>
          <td class="muted">${(r.created_at || "").slice(0, 16).replace("T", " ")}</td><td class="muted">${esc((r.created_by || "").split("@")[0])}</td></tr>`).join("")}
        </tbody></table></div></div>
      <div class="card" id="rg-detail" style="position:sticky;top:92px"><div class="empty"><div class="big">Select a scenario</div>See its parameters, KPIs, run history and audit trail — and move it through the decision workflow.</div></div>
    </div>`;
  $("#rg-g").onclick = (e) => { const c = e.target.closest(".chip"); if (!c) return; const g = c.dataset.g; groups.has(g) ? groups.delete(g) : groups.add(g); route(); };
  $("#rg-d").onchange = (e) => { S.regDec = e.target.value || null; route(); };
  $("#rg-a").onchange = (e) => { S.regArch = e.target.checked; route(); };
  $$("tr[data-sid]").forEach((tr) => (tr.onclick = () => { S.regSel = tr.dataset.sid; $$("tr[data-sid]").forEach((x) => x.classList.toggle("sel", x === tr)); regDetail(tr.dataset.sid); }));
  if (S.regSel && reg.rows.some((r) => r.scenario_id === S.regSel)) regDetail(S.regSel);
}
async function regDetail(sid) {
  const box = $("#rg-detail"); box.innerHTML = `<div class="loading-big" style="height:240px"><div class="spinner"></div></div>`;
  const d = await api(`/api/registry/${encodeURIComponent(sid)}`); const r = d.scenario; const p = JSON.parse(r.params_json);
  const changed = Object.entries(p).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify(S.boot.defaults[k]));
  box.innerHTML = `
    <div class="card-head"><div><div class="muted" style="font-size:11.5px"><code>${r.scenario_id}</code> · ${GROUP_LABEL[r.scenario_group] || esc(r.scenario_group)} · ${r.solve_status}${r.delta_results ? " · results in UC" : ""}</div><h3 style="font-size:16px;margin-top:3px">${esc(r.scenario_name)}</h3><p class="hint" style="margin:2px 0 0">${esc(r.description || "")}</p></div>${decPill(r.decision_status)}</div>
    <div class="grid" style="grid-template-columns:repeat(3,1fr);gap:8px;margin:10px 0">
      ${[["Cost/order", money(r.cost_per_order)], ["Annual cost", moneyM(r.ops_cost_annual)], ["≤ 2-day", pct(r.two_day_pct)], ["On promise", pct(r.on_target_pct)], ["SFS share", pct(r.sfs_share)], ["Shortfall/day", num(r.unmet_orders)]].map(([l, v]) => `<div style="background:var(--line-2);border-radius:9px;padding:8px 10px"><div class="muted" style="font-size:11px">${l}</div><b>${v}</b></div>`).join("")}</div>
    <div class="field"><div class="fl"><span>Decision</span></div><div class="chips" id="rd-dec">${Object.entries(DEC).map(([k, v]) => `<span class="chip sm ${r.decision_status === k ? "on" : ""}" data-d="${k}">${v.label}</span>`).join("")}</div></div>
    <div class="field"><div class="fl"><span>Planner notes</span></div><textarea id="rd-notes" style="width:100%;height:64px" placeholder="Rationale, open questions, next steps…">${esc(r.notes || "")}</textarea>
      <div class="row" style="justify-content:flex-end;margin-top:6px"><button class="btn ghost" id="rd-open" style="flex:none">Open on map</button><button class="btn dark" id="rd-save" style="flex:none">Save to Lakebase</button></div></div>
    <div class="field"><div class="fl"><span>Parameters changed from defaults</span></div><div class="lp-size" style="margin:0;max-height:120px;overflow:auto">${changed.length ? changed.map(([k, v]) => `${k} = ${esc(JSON.stringify(v))}`).join("<br>") : "none — engine defaults"}</div></div>
    <div class="field"><div class="fl"><span>Run history · scenario_runs</span></div><table class="t"><thead><tr><th>Run</th><th>Type</th><th>Stage</th><th class="num">Solve</th><th>Started</th></tr></thead><tbody>
      ${d.runs.map((x) => `<tr><td><code style="font-size:11px">${esc(x.run_id).slice(0, 22)}</code></td><td>${x.run_type}</td><td><span class="state ${x.stage === "done" ? "SUCCESS" : x.stage === "error" ? "FAILED" : "RUNNING"}">${x.stage}</span></td><td class="num">${x.solve_seconds != null ? num(x.solve_seconds, 1) + "s " + (x.solver || "") : "—"}</td><td class="muted">${(x.started_at || "").slice(0, 16).replace("T", " ")}</td></tr>`).join("")}</tbody></table></div>
    <div class="field"><div class="fl"><span>Audit trail · scenario_audit</span></div><div class="audit">${d.audit.map((a) => `<div class="ev"><span class="when">${new Date(a.at).toLocaleString()}</span><b>${esc(a.action)}</b> · ${esc((a.actor || "").split("@")[0])}<div class="muted">${esc(auditText(a))}</div></div>`).join("")}</div></div>`;
  let dec = r.decision_status;
  $("#rd-dec").onclick = (e) => { const c = e.target.closest(".chip"); if (!c) return; dec = c.dataset.d; $$("#rd-dec .chip").forEach((x) => x.classList.toggle("on", x === c)); };
  $("#rd-save").onclick = async () => { await api(`/api/registry/${encodeURIComponent(sid)}`, { method: "PATCH", body: { decision_status: dec, notes: $("#rd-notes").value } }); toast("Saved to Lakebase · audit event recorded"); route(); };
  $("#rd-open").onclick = () => { S.active = sid; fillPickers(); location.hash = "network"; };
}
function auditText(a) {
  const d = a.detail || {};
  if (a.action === "decision" || a.action === "edited") return Object.entries(d).map(([k, v]) => `${k}: ${v.from ?? "—"} → ${v.to}`).join(" · ");
  if (a.action === "solved") return `${d.status} · ${d.solver} · ${d.solve_seconds}s · ${money(d.cost_per_order)}/order · ${pct(d.two_day_pct)} ≤ 2-day`;
  if (a.action === "created") return `run ${d.run_id || ""}`;
  if (a.action === "registered") return `${d.source || ""}${d.sweep_id ? " · " + d.sweep_id : ""}`;
  if (a.action === "sweep_launched") return `job run ${d.job_run_id}`;
  return JSON.stringify(d).slice(0, 140);
}

/* ---------------- SENSITIVITY LAB ---------------- */
const LAB_METRICS = { landed_cpo: ["Cost per demanded order (shortfall @ $40)", (v) => money(v)], cost_per_order: ["Cost per order served", (v) => money(v)], two_day_pct: ["≤ 2-day delivered", pct], on_target_pct: ["On promise", pct], unmet_orders: ["Shortfall orders/day", (v) => num(v)], sfs_utilization: ["SFS utilization", pct], ops_cost_annual: ["Annual cost", moneyM] };
const SWEEP_LEVERS = { ecom_multiplier: "E-com demand multiplier", sfs_capacity_multiplier: "SFS capacity multiplier", dc_capacity_multiplier: "DC capacity multiplier", tier1_markets: "Markets on fast promise", late_penalty: "Late penalty ($/order-day)", store_pick_cost: "Store pick cost ($)", air_cost_multiplier: "Air rate multiplier", sfs_max_share: "Max SFS share" };
async function renderLab(view) {
  const landed = (rows) => rows.forEach((r) => { const p = JSON.parse(r.params_json); r.landed_cpo = (r.ops_cost_day + r.unmet_orders * (p.unmet_penalty ?? 40)) / r.demand_orders; });
  const [fr, st, fc] = await Promise.all([api("/api/sweeps/SW_FRONTIER"), api("/api/sweeps/SW_STRESS"), api("/api/sweeps/SW_FC")]);
  [fr, st, fc].forEach(landed);
  const sweeps = await api("/api/sweeps");
  const demo = S.boot.scenarios.filter((s) => s.scenario_group === "Demo" || s.scenario_group === "User");
  view.innerHTML = `
    <div class="grid g-2">
      <div class="card"><h3>Cost-vs-speed frontier</h3><p class="hint">Each point = one optimization: top-N metros promised 2-day, rest 3-day. The leadership trade-off curve.</p><div class="chart tall" id="l-front"></div></div>
      <div class="card"><div class="card-head"><div><h3>Stress grid · e-com demand × SFS capacity</h3><p class="hint" style="margin:0">16 solves under the Top-25 2-day policy, run in parallel on Spark</p></div>
        <select id="l-metric">${Object.entries(LAB_METRICS).map(([k, [l]]) => `<option value="${k}" ${k === S.labMetric ? "selected" : ""}>${l}</option>`).join("")}</select></div><div class="chart tall" id="l-heat"></div></div>
    </div>
    <div class="grid g-2 mt">
      <div class="card"><h3>Candidate fulfillment centers</h3><p class="hint">Annual variable fulfillment cost saved vs. no new FC, under the combined stress case (e-com +50%, Miami SFS −50%) — before site fixed & opening costs</p><div class="chart" id="l-fc"></div></div>
      <div class="card"><h3>Launch a sweep on Databricks</h3><p class="hint">Runs <code>04_run_sweep</code> as a Lakeflow Job: one HiGHS solve per Spark task, results written back to Unity Catalog.</p>
        <div class="field"><div class="fl"><span>Sweep name</span></div><input type="text" id="sw-name" value="Demand × DC capacity" style="width:100%"></div>
        <div class="field"><div class="fl"><span>Base scenario</span></div><select id="sw-base" style="width:100%">${demo.map((s) => `<option value="${s.scenario_id}" ${s.scenario_id === "S01_DIFF_SERVICE" ? "selected" : ""}>${esc(s.scenario_name)}</option>`).join("")}</select></div>
        <div class="row field"><div><div class="fl"><span>Lever X</span></div><select id="sw-x" style="width:100%">${Object.entries(SWEEP_LEVERS).map(([k, l]) => `<option value="${k}" ${k === "ecom_multiplier" ? "selected" : ""}>${l}</option>`).join("")}</select></div><div><div class="fl"><span>Values</span></div><input type="text" id="sw-xv" value="1, 1.25, 1.5, 2" style="width:100%"></div></div>
        <div class="row field"><div><div class="fl"><span>Lever Y (optional)</span></div><select id="sw-y" style="width:100%"><option value="">— none —</option>${Object.entries(SWEEP_LEVERS).map(([k, l]) => `<option value="${k}" ${k === "dc_capacity_multiplier" ? "selected" : ""}>${l}</option>`).join("")}</select></div><div><div class="fl"><span>Values</span></div><input type="text" id="sw-yv" value="0.9, 1, 1.2" style="width:100%"></div></div>
        <div class="row"><button class="btn" id="sw-go" style="flex:none">Launch sweep job →</button><div id="sw-status" class="muted"></div></div></div>
    </div>
    <div class="card mt"><div class="card-head"><div><h3>Sweep explorer</h3><p class="hint" style="margin:0">Every sweep ever run, from Unity Catalog</p></div><select id="sw-pick">${sweeps.map((s) => `<option value="${s.sweep_id}">${s.sweep_id} · ${s.n} scenarios${s.created_by && s.created_by !== "job" ? " · " + esc(s.created_by.split("@")[0]) : ""}</option>`).join("")}</select></div><div class="chart" id="l-explore"></div></div>`;

  // frontier
  const fp = fr.map((r) => ({ ...r, n: JSON.parse(r.params_json).tier1_markets })).sort((a, b) => a.n - b.n);
  chart($("#l-front"), {
    grid: { left: 60, right: 30, top: 34, bottom: 46 }, legend: { top: 0, textStyle: { color: C.ink2, fontSize: 11 } },
    tooltip: { ...TT, trigger: "item", formatter: (p) => { const r = p.data.r; return `<b>${esc(r.scenario_name)}</b><br>≤ 2-day ${pct(r.two_day_pct)}<br>Cost/order ${money(r.cost_per_order)}<br>Annual ${moneyM(r.ops_cost_annual)}<br>SFS ${pct(r.sfs_share)} · air ${pct(r.air_share)}`; } },
    xAxis: { type: "value", name: "Orders delivered ≤ 2 days", nameLocation: "middle", nameGap: 28, nameTextStyle: { color: C.ink3 }, min: 0.6, max: 0.95, ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => Math.round(v * 100) + "%" } },
    yAxis: { type: "value", name: "Cost per order", nameTextStyle: { color: C.ink3 }, min: 8.5, ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => "$" + v.toFixed(2) } },
    series: [
      { name: "Frontier · top-N on 2-day", type: "line", smooth: 0.2, symbolSize: 9, lineStyle: { width: 2, color: C.brand }, itemStyle: { color: C.brand, borderColor: "#fff", borderWidth: 2 },
        data: fp.map((r) => ({ value: [r.two_day_pct, r.cost_per_order], r })), label: { show: true, position: "top", fontSize: 10.5, color: C.ink2, formatter: (p) => (p.data.r.n === 0 ? "Today" : p.data.r.n === 5 ? "" : "Top " + p.data.r.n) } },
      { name: "Planning & saved scenarios", type: "scatter", symbol: "diamond", symbolSize: 11, itemStyle: { color: C.plum, borderColor: "#fff", borderWidth: 1.5 },
        data: demo.filter((s) => s.scenario_id !== "S00_BASELINE").map((r) => ({ value: [r.two_day_pct, r.cost_per_order], r })) },
    ],
  });
  // heatmap
  const drawHeat = () => {
    const m = S.labMetric; const [lab, fmt] = LAB_METRICS[m];
    const pts = st.map((r) => { const p = JSON.parse(r.params_json); return { x: p.ecom_multiplier, y: p.sfs_capacity_multiplier, v: r[m], r }; });
    const xs = [...new Set(pts.map((p) => p.x))].sort((a, b) => a - b), ys = [...new Set(pts.map((p) => p.y))].sort((a, b) => a - b);
    const vals = pts.map((p) => p.v); const lo = Math.min(...vals), hi = Math.max(...vals);
    const bad = ["landed_cpo", "cost_per_order", "unmet_orders", "ops_cost_annual"].includes(m);
    chart($("#l-heat"), {
      grid: { left: 70, right: 20, top: 10, bottom: 70 },
      tooltip: { ...TT, formatter: (p) => { const r = pts.find((q) => q.x === xs[p.value[0]] && q.y === ys[p.value[1]]).r; return `<b>E-com ${xs[p.value[0]]}× · SFS cap ${ys[p.value[1]]}×</b><br>Cost per demanded order ${money(r.landed_cpo)}<br>Cost/order ${money(r.cost_per_order)}<br>≤ 2-day ${pct(r.two_day_pct)} · on promise ${pct(r.on_target_pct)}<br>Shortfall ${num(r.unmet_orders)}/day<br>DC util ${pct(r.dc_utilization, 0)} · SFS util ${pct(r.sfs_utilization, 0)}`; } },
      xAxis: { type: "category", data: xs.map((x) => x + "×"), name: "E-com demand vs today", nameLocation: "middle", nameGap: 30, nameTextStyle: { color: C.ink3 }, ...AX },
      yAxis: { type: "category", data: ys.map((y) => y + "×"), name: "Store ship capacity", nameLocation: "middle", nameGap: 46, nameTextStyle: { color: C.ink3 }, ...AX },
      visualMap: { min: lo, max: hi === lo ? lo + 1 : hi, calculable: false, orient: "horizontal", left: "center", bottom: 0, itemHeight: 160, itemWidth: 10, textStyle: { color: C.ink3, fontSize: 10 }, inRange: { color: bad ? ["#fdebdd", "#f4a06c", "#d2561c", "#7a2d0c"] : ["#7a2d0c", "#d2561c", "#f4a06c", "#fdebdd"] }, formatter: (v) => fmt(v) },
      series: [{ type: "heatmap", data: pts.map((p) => { const t = (p.v - lo) / (hi - lo || 1); const dark = bad ? t > 0.55 : t < 0.45; return { value: [xs.indexOf(p.x), ys.indexOf(p.y), p.v], label: { color: dark ? "#fff" : C.ink } }; }), itemStyle: { borderColor: "#fff", borderWidth: 2, borderRadius: 6 },
        label: { show: true, fontSize: 11.5, fontWeight: 600, formatter: (p) => fmt(p.value[2]) } }],
    });
  };
  drawHeat();
  $("#l-metric").onchange = (e) => { S.labMetric = e.target.value; S.charts.find((c) => c.getDom().id === "l-heat")?.dispose(); S.charts = S.charts.filter((c) => !c.isDisposed()); drawHeat(); };
  // FC options
  const base = S.boot.scenarios.find((s) => s.scenario_id === "S04_STRESS_COMBINED");
  const fcs = fc.map((r) => ({ name: r.scenario_name.replace("FC option · + ", ""), v: r.ops_cost_annual, r })).sort((a, b) => a.v - b.v);
  chart($("#l-fc"), {
    grid: { left: 120, right: 150, top: 10, bottom: 30 },
    tooltip: { ...TT, trigger: "item", formatter: (p) => { const r = fcs[p.dataIndex]?.r; return r ? `<b>${esc(r.scenario_name)}</b><br>Annual ${moneyM(r.ops_cost_annual)} vs ${moneyM(base.ops_cost_annual)} with no new FC<br>≤ 2-day ${pct(r.two_day_pct)} · cost/order ${money(r.cost_per_order)}` : ""; } },
    xAxis: { type: "value", ...AX, axisLabel: { ...AX.axisLabel, formatter: (v) => "$" + (v / 1e6).toFixed(0) + "M" } },
    yAxis: { type: "category", data: fcs.map((f) => f.name), inverse: true, ...AX, axisLabel: { color: C.ink2 } },
    series: [{ type: "bar", barWidth: 14, data: fcs.map((f, i) => ({ value: base.ops_cost_annual - f.v, itemStyle: { color: i === 0 ? C.brand : "#c9b8c9", borderRadius: [0, 4, 4, 0] } })),
      label: { show: true, position: "right", fontSize: 11, color: C.ink2, formatter: (p) => `${moneyM(p.value)} saved · ≤2d ${pct(fcs[p.dataIndex].r.two_day_pct, 0)}` } }],
  });
  // launch
  $("#sw-go").onclick = async () => {
    const parse = (s) => s.split(",").map((x) => parseFloat(x)).filter((x) => !isNaN(x));
    const baseS = scenMeta($("#sw-base").value);
    const body = { name: $("#sw-name").value, base_params: JSON.parse(baseS.params_json), x_param: $("#sw-x").value, x_values: parse($("#sw-xv").value), y_param: $("#sw-y").value, y_values: $("#sw-y").value ? parse($("#sw-yv").value) : [] };
    const btn = $("#sw-go"); btn.disabled = true;
    try {
      const r = await api("/api/sweeps", { method: "POST", body });
      const n = body.x_values.length * Math.max(1, body.y_values.length);
      const poll = async () => {
        const j = await api(`/api/jobs/runs/${r.run_id}`);
        const stt = j.result_state || j.life_cycle_state;
        $("#sw-status").innerHTML = `<span class="state ${stt}">${stt}</span> ${n} solves · <a href="${r.url}" target="_blank">open job run ↗</a>`;
        if (j.life_cycle_state === "TERMINATED" || j.life_cycle_state === "INTERNAL_ERROR") { btn.disabled = false; if (j.result_state === "SUCCESS") { toast("Sweep complete — results in Unity Catalog"); await refreshScenarios(); const sw = await api("/api/sweeps"); $("#sw-pick").innerHTML = sw.map((s) => `<option value="${s.sweep_id}">${s.sweep_id} · ${s.n} scenarios</option>`).join(""); $("#sw-pick").value = r.sweep_id; drawExplore(); } return; }
        setTimeout(poll, 5000);
      };
      poll();
    } catch (e) { toast(e.message); btn.disabled = false; }
  };
  const drawExplore = async () => {
    const id = $("#sw-pick").value; if (!id) return;
    const rows = await api(`/api/sweeps/${id}`);
    const old = S.charts.find((c) => c.getDom().id === "l-explore"); if (old) { old.dispose(); S.charts = S.charts.filter((c) => c !== old); }
    const P = rows.map((r) => ({ r, p: JSON.parse(r.params_json) }));
    const varying = Object.keys(SWEEP_LEVERS).filter((k) => new Set(P.map((x) => JSON.stringify(x.p[k]))).size > 1);
    const xk = varying[0] || "ecom_multiplier", yk = varying[1];
    const m = S.labMetric; const [lab, fmt] = LAB_METRICS[m];
    if (!yk) {
      const pts = P.map((x) => [x.p[xk], x.r[m]]).sort((a, b) => a[0] - b[0]);
      chart($("#l-explore"), { grid: { left: 70, right: 30, top: 20, bottom: 40 }, tooltip: { ...TT, trigger: "axis", valueFormatter: fmt },
        xAxis: { type: "value", name: SWEEP_LEVERS[xk], nameLocation: "middle", nameGap: 26, nameTextStyle: { color: C.ink3 }, scale: true, ...AX },
        yAxis: { type: "value", name: lab, nameTextStyle: { color: C.ink3 }, scale: true, ...AX, axisLabel: { ...AX.axisLabel, formatter: fmt } },
        series: [{ type: "line", data: pts, symbolSize: 8, lineStyle: { width: 2, color: C.plum }, itemStyle: { color: C.plum } }] });
    } else {
      const xs = [...new Set(P.map((x) => x.p[xk]))].sort((a, b) => a - b);
      const ys = [...new Set(P.map((x) => x.p[yk]))].sort((a, b) => a - b);
      const lines = ys.map((y) => ({ name: `${SWEEP_LEVERS[yk]} = ${y}`, type: "line", symbolSize: 7, lineStyle: { width: 2 }, data: xs.map((x) => { const q = P.find((z) => z.p[xk] === x && z.p[yk] === y); return [x, q ? q.r[m] : null]; }) }));
      const pal = [C.dc, C.sfs, C.air, C.plum];
      chart($("#l-explore"), { color: pal, grid: { left: 70, right: 30, top: 40, bottom: 40 }, legend: { top: 0, textStyle: { color: C.ink2, fontSize: 11 } }, tooltip: { ...TT, trigger: "axis", valueFormatter: fmt },
        xAxis: { type: "value", name: SWEEP_LEVERS[xk], nameLocation: "middle", nameGap: 26, nameTextStyle: { color: C.ink3 }, scale: true, ...AX },
        yAxis: { type: "value", name: lab, nameTextStyle: { color: C.ink3 }, scale: true, ...AX, axisLabel: { ...AX.axisLabel, formatter: fmt } },
        series: lines.slice(0, 4) });
    }
  };
  $("#sw-pick").onchange = drawExplore;
  drawExplore();
}

/* ---------------- HOW IT WORKS ---------------- */
function cronText(sc) {
  const m = sc.cron.split(" "); const days = { MON: "Mondays", TUE: "Tuesdays", WED: "Wednesdays", THU: "Thursdays", FRI: "Fridays", SAT: "Saturdays", SUN: "Sundays" };
  const when = m[5] in days ? days[m[5]] : m[5] === "*" ? "Daily" : m[5];
  return `Scheduled: ${when} ${String(m[2]).padStart(2, "0")}:${String(m[1]).padStart(2, "0")} ${sc.tz.split("/").pop().replace("_", " ")} time${sc.paused ? " (paused)" : ""}`;
}
async function renderArch(view) {
  view.innerHTML = `<div class="loading-big"><div class="spinner"></div></div>`;
  const p = await api("/api/pipeline");
  const host = S.boot.host;
  const L = (name, sub, color, chips, who) => `<div class="layer"><div class="ln" style="background:${color}"><b>${name}</b><span>${sub}</span></div>
    <div class="lc">${chips.map(([t, d]) => `<span class="tag ${d ? "dbx" : ""}">${t}</span>`).join("")}</div><div class="lw" style="background:${who[1]}">${who[0]}</div></div>`;
  const inputs = ["markets", "nodes", "demand_pixels", "demand_cells", "cell_boundaries", "rate_card", "lanes", "ecom_orders_daily"];
  const hidden = ["oos_recovery_events"];
  const tbl = (names) => `<table class="t"><thead><tr><th>Table</th><th class="num">Rows</th><th>Last updated</th></tr></thead><tbody>${p.tables.filter((t) => names.includes(t.table_name)).map((t) => `<tr title="${esc(t.comment || "")}"><td><a href="${host}/explore/data/${S.boot.catalog}/${S.boot.schema}/${t.table_name}" target="_blank">${t.table_name}</a></td><td class="num">${num(t.rows)}</td><td class="muted">${(t.last_altered || "").replace("T", " ").slice(0, 16)}</td></tr>`).join("")}</tbody></table>`;
  view.innerHTML = `
    <div class="card"><h3>What sits where</h3><p class="hint">Highlighted = running on Databricks. The optimization layer is pluggable: HiGHS (open source) for fulfillment flow, Gurobi / commercial solver for network-design MIPs.</p>
      <div class="layers">
        ${L("Decision layer", "planners & leadership", "#2a1a2e", [["Scenario studio", 1], ["Genie chat", 1], ["Decision workflow · Lakebase", 1], ["Cost-vs-speed frontier", 1], ["AI readouts", 1], ["Power BI / AI/BI dashboards", 0]], ["<b>Self-serve.</b> Planners change levers and run scenarios without code.", "#f6f0f7"])}
        ${L("Optimization layer", "best network / flow decision", "#5a3b61", [["Fulfillment-flow LP · HiGHS", 1], ["Lane pruning & auto-algorithm", 1], ["Network design MIP · Gurobi / commercial solver (pluggable)", 0], ["Inventory positioning (next)", 0]], ["<b>Databricks runs the solver.</b> Same model, swap HiGHS → gurobipy for site selection with fixed costs.", "#f6f0f7"])}
        ${L("Simulation layer", "what-if & sensitivity", "#d4541a", [["Scenario registry · Lakebase Postgres (by scenario ID)", 1], ["Lakehouse Sync → Unity Catalog", 1], ["Parallel sweeps · Spark applyInPandas", 1], ["Stress grids & frontiers", 1], ["Service-policy simulation", 1]], ["<b>Replaces hand-compiled runs.</b> 29 scenarios in one job; any planner can launch more.", "#fff0e8"])}
        ${L("Data layer", "automated, governed inputs", "#f26b21", [["Lakeflow ingestion from GCP / BigQuery", 0], ["H3 pixel demand (native SQL)", 1], ["Network master · DCs & stores", 1], ["Lanes · rate card · transit days", 1], ["Unity Catalog lineage & access", 1]], ["<b>No Excel loads.</b> Inputs refresh on schedule; any optimizer can read the same tables.", "#fff0e8"])}
      </div></div>
    <div class="card mt"><h3>Common questions</h3>
      <div class="qa mt">
        <div><div class="q">1 · What can Databricks do directly through data, simulation and analytics?</div><div class="a">All of the data prep (network master, H3 demand at pixel level, lanes, rates), the service-policy simulation, the stress tests and sweeps, and the reporting — coverage, DC/SFS flow, utilization, cost. That includes solving the fulfillment-flow optimization itself.</div></div>
        <div><div class="q">2 · What needs a separate optimization engine?</div><div class="a">Large mixed-integer network design — opening/closing sites with fixed costs, multi-echelon inventory, 2030 footprint. Keep a commercial MIP solver (e.g. Gurobi) there, but call it from Databricks on governed inputs; the scenario registry, sweeps and readouts stay the same.</div></div>
        <div><div class="q">3 · How much prep, transformation and scenario setup can be automated?</div><div class="a">End to end: ingestion → H3 roll-ups → lane generation with service-reach pruning → scenario build → solve → results tables. One Lakeflow Job rebuilds the baseline in ~8 minutes; scenarios are parameter sets, not spreadsheets.</div></div>
        <div><div class="q">4 · Can this be a reusable simulation environment?</div><div class="a">Yes — every scenario is stored with its full parameters and results in Unity Catalog. Rerun on refreshed data, share across teams, query with Genie, chart in Power BI. The app is just one client of those tables.</div></div>
      </div></div>
    <div class="card mt"><h3>The pipeline, end to end</h3><p class="hint">Declarative Automation Bundle · two Lakeflow Jobs · serverless compute</p>
      <div class="flowline">
        <div class="fs">Source systems<small>orders, stores, DCs, carrier rates · GCP</small></div><span class="arr">→</span>
        <div class="fs">01 Build network data<small>H3 pixels, cells, lanes</small></div><span class="arr">→</span>
        <div class="fs">02 Run scenarios<small>planning scenarios + sweeps</small></div><span class="arr">→</span>
        <div class="fs">Unity Catalog<small>${p.tables.length} governed tables</small></div><span class="arr">→</span>
        <div class="fs">Studio · Genie · BI<small>planners decide</small></div><span class="arr">⇄</span>
        <div class="fs">Lakebase registry<small>scenario ID · decisions · audit</small></div>
      </div>
      <div class="grid g-2 mt">${p.jobs.map((j) => `<div><div class="row" style="justify-content:space-between"><b style="flex:none">${esc(j.name || j.job_id)}</b><a href="${j.url}" target="_blank" style="flex:none;font-size:12px">open job ↗</a></div>
        <div class="muted" style="font-size:12px;margin:4px 0 8px">Tasks: ${(j.tasks || []).join(" → ")} · ${j.schedule ? `<b style="color:var(--ink)">${cronText(j.schedule)}</b>` : "on demand (launched from the app)"}</div>
        <table class="t"><thead><tr><th>Run</th><th>Started</th><th>Duration</th><th>State</th></tr></thead><tbody>${(j.runs || []).map((r) => `<tr><td><a href="${r.url}" target="_blank">${r.run_id}</a></td><td>${r.start_time ? new Date(r.start_time).toLocaleString() : ""}</td><td>${r.end_time && r.start_time ? Math.round((r.end_time - r.start_time) / 60000) + " min" : "…"}</td><td><span class="state ${r.state}">${r.state}</span></td></tr>`).join("")}</tbody></table></div>`).join("")}</div></div>
    <div class="grid g-2 mt">
      <div class="card"><h3>Inputs · data & simulation layer</h3><p class="hint"><a href="${p.catalog_url}" target="_blank">${S.boot.catalog}.${S.boot.schema} ↗</a></p>${tbl(inputs)}</div>
      <div class="card"><h3>Outputs · scenario results</h3><p class="hint">Written by jobs and by every studio run</p>${tbl(p.tables.map((t) => t.table_name).filter((n) => !inputs.includes(n) && !hidden.includes(n) && !n.startsWith("v_")))}</div>
    </div>
    <div class="card mt"><h3>The model</h3><p class="hint">netopt_core.py — shared by the jobs and this app</p>
      <div class="lp-size" style="line-height:1.7">min Σ x<sub>a</sub>·(ship<sub>a</sub> + pick<sub>a</sub> + late_penalty·max(0, days<sub>a</sub> − promise<sub>c</sub>)) + Σ u<sub>c</sub>·shortfall_penalty<br>
      s.t. Σ<sub>a∈c</sub> x<sub>a</sub> + u<sub>c</sub> = demand<sub>c</sub> &nbsp;·&nbsp; Σ<sub>a∈n</sub> x<sub>a</sub> ≤ capacity<sub>n</sub> &nbsp;·&nbsp; Σ<sub>a∈c, store</sub> x<sub>a</sub> ≤ sfs_max_share·demand<sub>c</sub><br>
      ${num(S.boot.stats.cells)} demand cells (from ${num(S.boot.stats.pixels)} H3 pixels) · ${num(S.boot.stats.nodes)} nodes · ${num(S.boot.stats.lanes)} lanes · solved in 3–20 s</div></div>`;
}

boot().catch((e) => { $("#view").innerHTML = `<div class="card empty"><div class="big">Couldn't load the network</div>${esc(e.message)}</div>`; });
