// =========================================================================
// Observabilidad en tiempo real de Huawei Cloud.
// Dashboard: overview + inventario de recursos (listers ricos o RMS = toda la
// cuenta) + métricas live (CloudEye/CES). Filtros por servicio, tag, región y
// nombre. Polling cuando "Live" está activo. Gráficos SVG hand-rolled.
// =========================================================================
import { api } from "./api.js";
import { showLogin } from "./auth.js";

let resTimer = null;   // poll de resources/overview (lento, 20s)
let metricTimer = null; // poll de métricas del recurso seleccionado (4s, near real-time)
let selected = null; // { type, id, name }
let lastItems = [];
let lastItemIds = "";
let tagsLoaded = false;
let searchTimer = null;
let billingOverview = null; // KPIs de facturación ECS (flota)
let billingRow = null; // recurso ECS con panel de facturación abierto
let billingCycle = ""; // ciclo YYYY-MM seleccionado ("" = mes corriente)
let fleetHistory = null; // serie mensual de costo de la flota (BSS)
let breakdownData = null; // breakdown por servicio del ciclo seleccionado (BSS)
let breakdownSvc = null; // servicio seleccionado en el breakdown (string service_type)

const TYPE_LABEL = {
  ecs: "ECS", rds: "RDS", elb: "ELB", vpc: "VPC", cce: "CCE",
  evs: "EVS", dcs: "DCS", nat: "NAT", obs: "OBS", dns: "DNS", iam: "IAM",
};
const STATUS_CLASS = {
  ACTIVE: "ok", RUNNING: "ok", IN_SERVICE: "ok", AVAILABLE: "ok", OK: "ok",
  STOPPED: "warn", PAUSED: "warn", PENDING: "warn", CREATING: "warn",
  ERROR: "bad", FAILED: "bad", DOWN: "bad", DELETED: "bad",
};
const METRIC_TYPES = ["ecs", "rds", "elb", "cce"];
const MODE_LABEL = { "0": "yearly_monthly", "1": "pay_per_use", pay_per_use: "pay_per_use", yearly_monthly: "yearly_monthly", ri: "ri" };
const MODE_SHORT = { "0": "anual/mes", "1": "ppu", pay_per_use: "ppu", yearly_monthly: "anual/mes", ri: "ri" };
const MODE_LONG = { pay_per_use: "Pay-per-use", yearly_monthly: "Yearly/Monthly (prepaid)", ri: "Reserved Instance" };

export function initObs() {
  document.getElementById("obs-refresh").addEventListener("click", refreshAll);
  document.getElementById("obs-live").addEventListener("change", (e) => {
    if (e.target.checked) startLive(); else stopLive();
  });
  document.getElementById("obs-mode-rms").addEventListener("change", () => refreshAll());
  document.getElementById("obs-filter-service").addEventListener("change", () => refreshAll());
  document.getElementById("obs-filter-tag").addEventListener("change", () => refreshAll());
  document.getElementById("obs-filter-region").addEventListener("change", () => refreshAll());
  document.getElementById("obs-search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(applyClientFilters, 250);
  });
  document.getElementById("obs-clear-filters").addEventListener("click", clearFilters);
  buildCycleSelect();
  document.getElementById("obs-billing-cycle").addEventListener("change", (e) => {
    billingCycle = e.target.value;
    breakdownSvc = null;
    refreshAll();
  });
}

/** Dropdown de los últimos 12 meses (YYYY-MM) + "Mes corriente". */
function buildCycleSelect() {
  const sel = document.getElementById("obs-billing-cycle");
  const now = new Date();
  const opts = [`<option value="">Mes corriente</option>`];
  for (let i = 0; i < 12; i++) {
    const d = new Date(now.getFullYear(), now.getMonth() - i, 1);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const cyc = `${y}-${m}`;
    const label = `${cyc}${i === 0 ? " (actual)" : ""}`;
    opts.push(`<option value="${cyc}">${label}</option>`);
  }
  sel.innerHTML = opts.join("");
  sel.value = billingCycle || "";
}

export async function showObsView() {
  document.querySelector(".chat-area").style.display = "none";
  document.getElementById("obs-view").style.display = "flex";
  if (!tagsLoaded) await loadTags();
  buildCycleSelect();
  await Promise.allSettled([refreshAll(), loadFleetHistory()]);
  startLive();
}

export function hideObsView() {
  document.getElementById("obs-view").style.display = "none";
  document.querySelector(".chat-area").style.display = "";
  stopLive();
}

// --- Vista FinOps (breakdown + historial, promovidos a nav propia) ---
let finopsWired = false;
function buildFinopsCycleSelect() {
  const sel = document.getElementById("finops-cycle");
  if (!sel) return;
  const now = new Date();
  const opts = [`<option value="">Mes corriente</option>`];
  for (let i = 0; i < 12; i++) {
    const d = new Date(now.getFullYear(), now.getMonth() - i, 1);
    const cyc = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    opts.push(`<option value="${cyc}">${cyc}${i === 0 ? " (actual)" : ""}</option>`);
  }
  sel.innerHTML = opts.join("");
  sel.value = billingCycle || "";
}
async function refreshFinops() {
  const cyc = billingCycle ? `?cycle=${billingCycle}` : "";
  try {
    const [bd] = await Promise.allSettled([
      api("/obs/billing/breakdown" + cyc),
      loadFleetHistory(),
    ]);
    if (bd.status === "fulfilled" && bd.value) { breakdownData = bd.value; renderBreakdown(bd.value); }
    else { renderBreakdown(null); }
  } catch (err) {
    const box = document.getElementById("obs-finops-breakdown");
    if (box) box.innerHTML = `<p class="muted">Error: ${esc(err.message)}</p>`;
  }
}
export async function showFinopsView() {
  document.querySelector(".chat-area").style.display = "none";
  document.getElementById("finops-view").style.display = "flex";
  if (!finopsWired) {
    const sel = document.getElementById("finops-cycle");
    sel.addEventListener("change", (e) => { billingCycle = e.target.value; breakdownSvc = null; refreshFinops(); });
    document.getElementById("finops-refresh").addEventListener("click", refreshFinops);
    finopsWired = true;
  }
  buildFinopsCycleSelect();
  await refreshFinops();
}
export function hideFinopsView() {
  document.getElementById("finops-view").style.display = "none";
  document.querySelector(".chat-area").style.display = "";
}

function startLive() {
  stopLive();
  if (!document.getElementById("obs-live").checked) return;
  if (document.getElementById("obs-view").style.display === "none") return;
  resTimer = setInterval(refreshAll, 20000);     // resources/overview: lento
  metricTimer = setInterval(tickMetrics, 4000);   // métricas: near real-time
}
function stopLive() {
  if (resTimer) clearInterval(resTimer);
  if (metricTimer) clearInterval(metricTimer);
  resTimer = null;
  metricTimer = null;
}

/** Tick de métricas: solo refresca el recurso seleccionado, in-place. */
function tickMetrics() {
  if (!selected) return;
  if (document.getElementById("obs-view").style.display === "none") return;
  loadMetrics(selected.type, selected.id, selected.name);
}

function isRmsMode() { return document.getElementById("obs-mode-rms").checked; }

async function loadTags() {
  try {
    const res = await api("/obs/tags");
    const sel = document.getElementById("obs-filter-tag");
    const opts = ['<option value="">Todas las tags</option>'];
    for (const t of res.tags || []) {
      const key = t.key;
      for (const v of t.values || [null]) {
        const val = v != null ? `${key}=${v}` : `${key}=`;
        const label = v != null ? `${key}: ${v}` : `${key}: *`;
        opts.push(`<option value="${esc(val)}">${esc(label)}</option>`);
      }
    }
    sel.innerHTML = opts.join("");
    tagsLoaded = true;
  } catch { /* sin tags no es fatal */ }
}

async function refreshAll() {
  try {
    const st = await api("/obs/status");
    if (!st.configured) { showNoCreds(); return; }
  } catch { /* sigue intentando */ }

  // Skeleton inicial: sólo si las cards aún no se renderizaron (evita flash en refresh live).
  const cardsEl = document.getElementById("obs-cards");
  if (cardsEl && !cardsEl.querySelector(".obs-card")) {
    cardsEl.innerHTML = skeletonCards(5);
  }
  const resEl = document.getElementById("obs-resources");
  if (resEl && !resEl.querySelector("table")) {
    resEl.innerHTML = skeletonCards(3);
  }

  try {
    const [ov, bill, bd] = await Promise.allSettled([
      api("/obs/overview?window_min=15"),
      api("/obs/ecs/billing/overview" + (billingCycle ? `?cycle=${billingCycle}` : "")).catch(() => null),
      api("/obs/billing/breakdown" + (billingCycle ? `?cycle=${billingCycle}` : "")).catch(() => null),
    ]);
    if (ov.status === "fulfilled" && ov.value) {
      if (bill.status === "fulfilled" && bill.value) billingOverview = bill.value;
      if (bd.status === "fulfilled" && bd.value) { breakdownData = bd.value; renderBreakdown(bd.value); }
      renderCards(ov.value, billingOverview);
      document.getElementById("obs-region").textContent = `Región: ${ov.value.region || "—"}`;
    } else if (String(ov.reason?.message).includes("400")) {
      showNoCreds(); return;
    }
  } catch (err) {
    if (String(err.message).includes("400")) { showNoCreds(); return; }
  }

  try {
    const items = await fetchResources();
    lastItems = items;
    renderResources(items);
    if (selected && !metricTimer) loadMetrics(selected.type, selected.id, selected.name);
  } catch (err) {
    if (String(err.message).includes("400")) { showNoCreds(); return; }
    document.getElementById("obs-resources").innerHTML =
      `<p class="muted">Error: ${esc(err.message)}</p>`;
  }
}

async function fetchResources() {
  const svc = document.getElementById("obs-filter-service").value;
  const tag = document.getElementById("obs-filter-tag").value;
  const region = document.getElementById("obs-filter-region").value.trim();
  if (isRmsMode()) {
    const params = new URLSearchParams();
    if (region) params.set("region", region);
    if (svc) params.set("type", svc);
    if (tag) params.set("tags", tag);
    const res = await api("/obs/resources/all?" + params.toString());
    return res.items || [];
  }
  const params = new URLSearchParams();
  if (svc) params.set("types", svc);
  if (tag) params.set("tag", tag);
  const res = await api("/obs/resources?" + params.toString());
  return res.items || [];
}

function applyClientFilters() {
  const q = document.getElementById("obs-search").value.trim().toLowerCase();
  if (!q) { renderResources(lastItems); return; }
  renderResources(lastItems.filter((r) =>
    String(r.name || r.id || "").toLowerCase().includes(q)));
}

function clearFilters() {
  document.getElementById("obs-search").value = "";
  document.getElementById("obs-filter-service").value = "";
  document.getElementById("obs-filter-tag").value = "";
  document.getElementById("obs-filter-region").value = "";
  refreshAll();
}

function showNoCreds() {
  stopLive();
  document.getElementById("obs-cards").innerHTML =
    `<div class="obs-card obs-card-error">Sesión no iniciada o caducada.
      <button class="view-btn" id="obs-relogin" style="margin-left:12px">Iniciar sesión</button>
    </div>`;
  document.getElementById("obs-resources").innerHTML = "";
  document.getElementById("obs-metrics").innerHTML = `<p class="muted">Iniciá sesión para ver métricas.</p>`;
  const btn = document.getElementById("obs-relogin");
  if (btn) btn.addEventListener("click", () => showLogin());
}

function renderCards(o, bill) {
  const cards = document.getElementById("obs-cards");
  const typeBadges = Object.entries(o.by_type || {})
    .map(([t, n]) => `<span class="obs-chip">${TYPE_LABEL[t] || t}: ${n}</span>`).join("");
  const statusBadges = Object.entries(o.by_status || {})
    .map(([s, n]) => `<span class="obs-chip obs-chip-${STATUS_CLASS[s] || "neutral"}">${s}: ${n}</span>`).join("");
  const finops = bill ? finopsCardsHtml(bill) : "";
  cards.innerHTML = `
    <div class="obs-card"><div class="obs-card-val">${o.total ?? 0}</div><div class="obs-card-lbl">Recursos totales</div></div>
    <div class="obs-card"><div class="obs-card-val">${o.by_type?.ecs ?? 0}</div><div class="obs-card-lbl">ECS</div></div>
    <div class="obs-card"><div class="obs-card-val">${o.by_type?.rds ?? 0}</div><div class="obs-card-lbl">RDS</div></div>
    <div class="obs-card"><div class="obs-card-val">${o.by_type?.elb ?? 0}</div><div class="obs-card-lbl">ELB</div></div>
    <div class="obs-card"><div class="obs-card-val">${o.tagged_count ?? 0}</div><div class="obs-card-lbl">Con tags</div></div>
    ${finops}
    <div class="obs-card obs-card-wide"><div class="obs-card-lbl">Tipos</div><div class="obs-chips">${typeBadges || "—"}</div></div>
    <div class="obs-card obs-card-wide"><div class="obs-card-lbl">Estado</div><div class="obs-chips">${statusBadges || "—"}</div></div>
  `;
}

function finopsCardsHtml(bill) {
  const modeBadges = Object.entries(bill.by_mode || {})
    .map(([m, v]) => `<span class="obs-chip obs-chip-${m === "pay_per_use" ? "neutral" : "ok"}">${MODE_LABEL[m] || m}: ${v.count} · ${money(v.spend)}</span>`).join("");
  const srcTag = bill.source === "bss" && !bill.estimated
    ? '<span class="obs-billing-flag obs-billing-flag-ok">BSS exacto</span>'
    : '<span class="obs-billing-flag obs-billing-flag-warn">CES est.</span>';
  const cyc = bill.cycle ? `${bill.cycle}${bill.is_current_month ? "" : " (cerrado)"}` : "mes";
  const projLbl = bill.is_current_month === false ? "ECS · total del mes" : "ECS · proyectado mes";

  // Cards extra desde el breakdown (total todos los servicios + ModelArts/MaaS).
  let extra = "";
  if (breakdownData && breakdownData.available) {
    const maas = (breakdownData.by_service || []).find((s) => s.service_type === "hws.service.type.modelarts");
    extra = `
      <div class="obs-card obs-card-finops obs-card-allsvc"><div class="obs-card-val">${money(breakdownData.total)}</div><div class="obs-card-lbl">Total ${breakdownData.cycle} · todos los servicios</div></div>
      <div class="obs-card obs-card-finops obs-card-maas"><div class="obs-card-val">${money(maas ? maas.amount : 0)}</div><div class="obs-card-lbl">ModelArts / MaaS ${breakdownData.cycle}</div></div>
    `;
  }

  return `
    ${extra}
    <div class="obs-card obs-card-finops"><div class="obs-card-val">${money(bill.total_month)}</div><div class="obs-card-lbl">ECS · gasto ${cyc} ${srcTag}</div></div>
    <div class="obs-card obs-card-finops"><div class="obs-card-val">${money(bill.projected_month)}</div><div class="obs-card-lbl">${projLbl}</div></div>
    <div class="obs-card obs-card-finops"><div class="obs-card-val">${bill.priced_count ?? 0}/${bill.ecs_count ?? 0}</div><div class="obs-card-lbl">ECS con precio</div></div>
    <div class="obs-card obs-card-wide obs-card-finops"><div class="obs-card-lbl">ECS por modo</div><div class="obs-chips">${modeBadges || "—"}</div></div>
  `;
}

function renderResources(items) {
  const box = document.getElementById("obs-resources");
  if (!items.length) {
    box.innerHTML = `<p class="muted">No se encontraron recursos.</p>`;
    lastItemIds = "";
    return;
  }
  // Diff por conjunto de ids: si es el mismo, actualizar status in-place (sin flash).
  const ids = items.map((r) => r.id).join("|");
  if (ids === lastItemIds && box.querySelector("table")) {
    items.forEach((r) => {
      const row = box.querySelector(`tr[data-row-id="${CSS.escape(String(r.id))}"]`);
      if (!row) return;
      const cell = row.querySelector(".obs-status-cell");
      if (cell) cell.innerHTML = `<span class="obs-status obs-status-${STATUS_CLASS[r.status] || "neutral"}">${r.status || "—"}</span>`;
    });
    return;
  }
  lastItemIds = ids;
  box.innerHTML = `<table class="obs-table"><thead><tr>
    <th>Tipo</th><th>Nombre</th><th>Estado</th><th>Región</th><th>Tags</th><th>Costo/mes</th><th>Detalle</th><th></th>
  </tr></thead><tbody>${items.map(rowHtml).join("")}</tbody></table>`;

  box.querySelectorAll("[data-obs-select]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const { type, id, name } = btn.dataset;
      selected = { type, id, name };
      billingRow = null;
      box.querySelectorAll("tr").forEach((tr) => tr.classList.remove("selected"));
      btn.closest("tr").classList.add("selected");
      loadMetrics(type, id, name);
    });
  });
  box.querySelectorAll("[data-obs-billing]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.id;
      const row = lastItems.find((r) => r.id === id);
      if (!row) return;
      billingRow = row;
      selected = null;
      box.querySelectorAll("tr").forEach((tr) => tr.classList.remove("selected"));
      btn.closest("tr").classList.add("selected");
      loadBilling(row);
    });
  });
  box.querySelectorAll("[data-tag-filter]").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.getElementById("obs-filter-tag").value = chip.dataset.tagFilter;
      refreshAll();
    });
  });
  box.querySelectorAll("[data-obs-import]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const { type, id, name, region } = btn.dataset;
      importResource(type, id, name, region);
    });
  });
  // Re-marcar la fila seleccionada tras re-render (Live repinta la tabla).
  if (selected) {
    const row = box.querySelector(`[data-obs-select][data-id="${CSS.escape(selected.id)}"]`)?.closest("tr");
    if (row) row.classList.add("selected");
  }
  if (billingRow) {
    const row = box.querySelector(`[data-obs-billing][data-id="${CSS.escape(billingRow.id)}"]`)?.closest("tr");
    if (row) row.classList.add("selected");
  }
}

function rowHtml(r) {
  // Detalle rico: combina varios campos disponibles.
  const parts = [];
  if (r.ip) parts.push(r.ip);
  if (r.flavor) parts.push(r.flavor);
  if (r.engine) parts.push(r.engine);
  if (r.cidr) parts.push(r.cidr);
  if (r.size != null) parts.push(r.size + "GB");
  if (r.image) parts.push(r.image);
  if (r.az) parts.push(r.az);
  const detail = parts.length ? parts.join(" · ") : "—";
  const label = TYPE_LABEL[r.type] || (r.provider && r.kind ? `${r.provider}/${r.kind}` : r.type || "—");
  const tags = r.tags || {};
  const tagChips = Object.entries(tags).slice(0, 4)
    .map(([k, v]) => `<span class="obs-tag-chip" data-tag-filter="${esc(k)}=${esc(v)}">${esc(k)}=${esc(v)}</span>`).join("");
  const mt = r.metric_type || (METRIC_TYPES.includes(r.type) ? r.type : null);
  const isEcs = r.type === "ecs";
  const IMPORTABLE = ["ecs", "vpc", "subnet", "evs", "eip", "elb", "rds", "nat"];
  const canImport = IMPORTABLE.includes(r.type);
  const costo = isEcs && billingOverview?.by_id?.[r.id] != null ? money(billingOverview.by_id[r.id]) : '<span class="muted">—</span>';
  const modeChip = isEcs ? `<span class="obs-mode-chip obs-mode-${(MODE_LABEL[r.charging_mode] || "pay_per_use")}">${esc(MODE_SHORT[r.charging_mode] || "ppu")}</span>` : "";
  return `<tr data-row-id="${esc(String(r.id))}">
    <td><span class="obs-type">${esc(label)}</span></td>
    <td>${esc(r.name || r.id)}</td>
    <td class="obs-status-cell"><span class="obs-status obs-status-${STATUS_CLASS[r.status] || "neutral"}">${r.status || "—"}</span></td>
    <td class="muted obs-region-col">${esc(r.region || "—")}</td>
    <td class="obs-tags-cell">${tagChips || '<span class="muted">—</span>'}</td>
    <td class="obs-cost-cell">${costo}${modeChip}</td>
    <td class="muted obs-detail-cell">${esc(detail)}</td>
    <td class="obs-actions-cell">
      ${mt ? `<button class="view-btn" data-obs-select data-type="${mt}" data-id="${r.id}" data-name="${esc(r.name || r.id)}">Métricas</button>` : ""}
      ${isEcs ? `<button class="view-btn view-btn-ghost" data-obs-billing data-id="${r.id}">Facturación</button>` : ""}
      ${canImport ? `<button class="view-btn view-btn-ghost" data-obs-import data-type="${r.type}" data-id="${r.id}" data-name="${esc(r.name || r.id)}" data-region="${esc(r.region || "")}" title="Traer a Terraform state">⬇ Import</button>` : ""}
    </td>
  </tr>`;
}

async function loadMetrics(type, id, name) {
  const box = document.getElementById("obs-metrics");
  const live = document.getElementById("obs-live").checked;
  document.getElementById("obs-metrics-title").innerHTML =
    `Métricas — ${esc(name)} ${live ? '<span class="obs-live-dot">●</span> live' : ""}`;
  // Solo mostrar "Cargando" si no hay cards todavía (evita flash en cada tick).
  if (!box.querySelector(".obs-metric-card")) {
    box.innerHTML = skeletonCards(2);
  }
  try {
    const res = await api("/obs/resources/metrics", {
      method: "POST", body: JSON.stringify({ resource_type: type, resource_id: id, window_min: 15, period: 1 }),
    });
    renderMetrics(res.metrics || []);
  } catch (err) {
    if (!box.querySelector(".obs-metric-card")) {
      box.innerHTML = `<p class="muted">Sin métricas: ${esc(err.message)}</p>`;
    }
  }
}

function renderMetrics(metrics) {
  const box = document.getElementById("obs-metrics");
  if (!metrics.length) {
    box.innerHTML = `<p class="muted">Este recurso no tiene métricas disponibles.</p>`;
    return;
  }
  // Update in-place por data-metric-name: si ya hay cards y el set coincide,
  // actualizar solo valor/footer/sparkline → cero flash, cero layout shift.
  const existing = box.querySelectorAll(".obs-metric-card");
  const names = metrics.map((m) => m.metric_name).join("|");
  const haveNames = Array.from(existing).map((c) => c.dataset.metricName).join("|");
  if (existing.length && names === haveNames) {
    metrics.forEach((m) => updateMetricCard(box, m));
    return;
  }
  // Build completo (primera carga o cambió el set de métricas).
  box.innerHTML = metrics.map((m) => metricCardHtml(m)).join("");
  attachCharts(box, metrics);
}

function metricCardHtml(m) {
  const points = (m.points || []).filter((p) => p.avg != null);
  return `<div class="obs-metric-card" data-metric-name="${esc(m.metric_name)}">
    <div class="obs-metric-head">
      <span class="obs-metric-label">${esc(m.label)}</span>
      <span class="obs-metric-last">${lastValHtml(points, m)}</span>
    </div>
    ${svgChart()}
    <div class="obs-metric-foot muted">${footHtml(points, m)}</div>
  </div>`;
}

/** Actualiza una card existente in-place (sin tear-down). */
function updateMetricCard(box, m) {
  const card = box.querySelector(`.obs-metric-card[data-metric-name="${CSS.escape(m.metric_name)}"]`);
  if (!card) return;
  const points = (m.points || []).filter((p) => p.avg != null);
  const lastEl = card.querySelector(".obs-metric-last");
  const footEl = card.querySelector(".obs-metric-foot");
  const prevLast = lastEl.dataset.val;
  const curLast = points.length ? String(points[points.length - 1].avg) : "";
  lastEl.innerHTML = lastValHtml(points, m);
  lastEl.dataset.val = curLast;
  // Tick sutil solo si el valor cambió.
  if (prevLast !== undefined && prevLast !== curLast && curLast !== "") {
    lastEl.classList.remove("tick");
    void lastEl.offsetWidth; // reflow para re-disparar la animación
    lastEl.classList.add("tick");
  }
  footEl.innerHTML = footHtml(points, m);
  const svg = card.querySelector(".obs-spark");
  if (svg) updateSpark(svg, points);
}

function lastValHtml(points, m) {
  const last = points.length ? points[points.length - 1].avg : null;
  return `${last != null ? fmt(last) : "—"} ${esc(m.unit || "")}`;
}
function footHtml(points, m) {
  const lastT = points.length ? points[points.length - 1].t : null;
  const age = lastT != null ? Math.max(0, Math.round((Date.now() - lastT) / 1000)) : null;
  const fetched = m.fetched_at ? new Date(m.fetched_at).toLocaleTimeString("es") : "";
  return `${points.length} pts · ${age != null ? "hace " + age + "s" : "sin datos"} · ${esc(m.metric_name)}${fetched ? " · ↻ " + fetched : ""}`;
}

// --- Facturación ECS (FinOps por instancia) ---

function money(n) {
  if (n == null || Number.isNaN(+n)) return "—";
  return Number(n).toLocaleString("es", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

async function loadBilling(row) {
  const box = document.getElementById("obs-metrics");
  const title = document.getElementById("obs-metrics-title");
  title.innerHTML = `Facturación — ${esc(row.name || row.id)} <span class="obs-mode-chip obs-mode-${MODE_LABEL[row.charging_mode] || "pay_per_use"}">${esc(MODE_SHORT[row.charging_mode] || "ppu")}</span>`;
  box.innerHTML = skeletonCards(2);
  try {
    const [res, hist] = await Promise.allSettled([
      api("/obs/ecs/billing", {
        method: "POST",
        body: JSON.stringify({
          id: row.id, name: row.name, flavor: row.flavor, region: row.region,
          created: row.created, charging_mode: row.charging_mode, status: row.status,
          cycle: billingCycle || undefined,
        }),
      }),
      api("/obs/ecs/billing/resource/history", {
        method: "POST",
        body: JSON.stringify({ id: row.id, name: row.name, flavor: row.flavor, region: row.region, months: 12 }),
      }).catch(() => null),
    ]);
    renderBilling(res.status === "fulfilled" ? res.value : null,
                  hist.status === "fulfilled" ? hist.value : null, row);
  } catch (err) {
    box.innerHTML = `<p class="muted">Sin datos de facturación: ${esc(err.message)}</p>`;
  }
}

function renderBilling(b, hist, row) {
  const box = document.getElementById("obs-metrics");
  if (!b) { box.innerHTML = `<p class="muted">Sin datos de facturación.</p>`; return; }
  const mode = MODE_LONG[b.mode] || b.mode;
  const inferred = b.mode_inferred ? '<span class="obs-billing-flag">modo inferido</span>' : "";
  const noPrice = !b.prices_found ? '<span class="obs-billing-flag obs-billing-flag-warn">flavor sin precio en el catálogo</span>' : "";
  const r = (k, v, sub) => `<div class="obs-bill-row"><span class="obs-bill-k">${k}</span><span class="obs-bill-v">${v}${sub ? `<span class="muted obs-bill-sub"> ${sub}</span>` : ""}</span></div>`;
  const hoursOn = b.hours_on_month != null ? `${b.hours_on_month} h` : "—";
  const cycLbl = b.cycle ? `${b.cycle}${b.is_current_month ? " (abierto)" : " (cerrado)"}` : "este mes";
  const projLbl = b.is_current_month === false ? "Total del mes (cerrado)" : "Proyectado fin de mes";
  const histHtml = hist ? renderResourceHistoryBars(hist) : "";
  box.innerHTML = `
    <div class="obs-billing-card">
      <div class="obs-billing-head">
        <span class="obs-billing-mode">${esc(mode)}</span>${inferred}${noPrice}
      </div>
      <div class="obs-billing-grid">
        <div class="obs-bill-kpi"><div class="obs-bill-kpi-val">${money(b.consumed_month)}</div><div class="obs-bill-kpi-lbl">Consumido ${esc(cycLbl)}</div></div>
        <div class="obs-bill-kpi"><div class="obs-bill-kpi-val">${money(b.projected_month)}</div><div class="obs-bill-kpi-lbl">${projLbl}</div></div>
        <div class="obs-bill-kpi"><div class="obs-bill-kpi-val">${money(b.total_since_creation)}</div><div class="obs-bill-kpi-lbl">Total desde creación</div></div>
      </div>
      <div class="obs-billing-detail">
        ${r("Flavor", esc(b.flavor || "—"))}
        ${r("Spec catálogo", esc(b.resource_spec || "—"))}
        ${r("Región", esc(b.region || "—"))}
        ${r("Estado", esc(b.status || "—"))}
        ${r("Creada", esc(b.created || "—"))}
        ${r("Precio unitario", b.unit_price != null ? `${money(b.unit_price)} / ${esc(b.unit_label)}` : "—")}
        ${r("Horas encendida (mes)", hoursOn, b.mode === "pay_per_use" || b.mode === "ri" ? `de ${b.hours_elapsed_month} h transcurridas` : "")}
        ${r("Horas totales del mes", `${b.hours_total_month} h`)}
      </div>
      ${histHtml}
      <div class="obs-billing-foot muted">${b.source === "bss" ? "Horas y costo <strong>exactos</strong> desde BSS (billing real de Huawei)." : "Estimado desde CES cpu_util (±5 min por ciclo on/off) + catálogo local."} ${b.mode === "yearly_monthly" ? "Prepaid: fee fijo mensual." : ""}</div>
    </div>
  `;
}

/** Mini bar chart mensual para un recurso (BSS exacto por ciclo). */
function renderResourceHistoryBars(hist) {
  const series = (hist.series || []).filter((s) => s.amount > 0 || s.hours);
  if (!series.length) return "";
  const max = Math.max(...series.map((s) => s.amount), 0.01);
  const total = hist.total ?? 0;
  const peak = hist.peak ? `${hist.peak.cycle} · $${money(hist.peak.amount)}` : "—";
  const bars = series.map((s) => {
    const h = Math.max(2, (s.amount / max) * 100);
    const cur = (hist.peak && s.cycle === hist.peak.cycle) ? " obs-bar-peak" : "";
    return `<div class="obs-bar-col" title="${s.cycle}: $${money(s.amount)} · ${s.hours != null ? s.hours + "h" : "—"}">
      <div class="obs-bar-val">$${money(s.amount)}</div>
      <div class="obs-bar${cur}" style="height:${h}%"></div>
      <div class="obs-bar-lbl">${s.cycle.slice(5)}</div>
    </div>`;
  }).join("");
  return `
    <div class="obs-billing-history">
      <div class="obs-billing-history-head">
        <span>Historial mensual (BSS)</span>
        <span class="muted">Total ${hist.cycles?.length || 0}m: $${money(total)} · pico ${esc(peak)}</span>
      </div>
      <div class="obs-bars">${bars}</div>
    </div>
  `;
}

/** Carga la serie mensual de la flota y la renderiza en el panel FinOps. */
async function loadFleetHistory() {
  const box = document.getElementById("obs-finops-history");
  if (!box) return;
  box.innerHTML = `<p class="muted">Cargando historial…</p>`;
  try {
    const h = await api("/obs/ecs/billing/history?months=12");
    fleetHistory = h;
    renderFleetHistory(h);
  } catch (err) {
    box.innerHTML = `<p class="muted">Sin historial: ${esc(err.message)}</p>`;
  }
}

function renderFleetHistory(h) {
  const box = document.getElementById("obs-finops-history");
  if (!box) return;
  const series = h.series || [];
  if (!series.length) { box.innerHTML = `<p class="muted">Sin datos.</p>`; return; }
  const max = Math.max(...series.map((s) => s.total || 0), 0.01);
  const bars = series.map((s) => {
    const tot = s.total || 0;
    const hh = Math.max(2, (tot / max) * 100);
    const cur = (h.peak && s.cycle === h.peak.cycle) ? " obs-bar-peak" : "";
    return `<div class="obs-bar-col" title="${s.cycle}: $${money(tot)} · ${s.hours != null ? s.hours + "h" : "—"} · ${s.resource_count} recursos">
      <div class="obs-bar-val">$${money(tot)}</div>
      <div class="obs-bar${cur}" style="height:${hh}%"></div>
      <div class="obs-bar-lbl">${s.cycle.slice(5)}</div>
    </div>`;
  }).join("");
  const top = (h.per_resource || []).slice(0, 5)
    .map((r) => `<span class="obs-chip">${esc(r.name || r.id)}: $${money(r.total)}</span>`).join("");
  box.innerHTML = `
    <div class="obs-finops-summary">
      <span class="obs-chip obs-chip-ok">Total ${(h.cycles || []).length}m: $${money(h.total)}</span>
      ${h.peak ? `<span class="obs-chip">Pico: ${esc(h.peak.cycle)} · $${money(h.peak.total)}</span>` : ""}
      <span class="muted">BSS exacto por ciclo · incluye recursos dados de baja</span>
    </div>
    <div class="obs-bars obs-bars-fleet">${bars}</div>
    <div class="obs-finops-top"><span class="muted">Top spenders (período):</span> ${top || "—"}</div>
  `;
}

// --- Breakdown por servicio del ciclo seleccionado (BSS, todos los servicios) ---

// Color estable por service_type (hash → HSL).
const _SVC_COLORS = {};
function svcColor(type) {
  if (_SVC_COLORS[type]) return _SVC_COLORS[type];
  let h = 0;
  for (let i = 0; i < (type || "").length; i++) h = (h * 31 + type.charCodeAt(i)) % 360;
  const c = `hsl(${h}, 62%, 52%)`;
  _SVC_COLORS[type] = c;
  return c;
}

function renderBreakdown(d) {
  const box = document.getElementById("obs-finops-breakdown");
  if (!box) return;
  if (!d || !d.available) {
    box.innerHTML = `<p class="muted">Breakdown no disponible (BSS).</p>`;
    return;
  }
  const svcs = d.by_service || [];
  if (!svcs.length) { box.innerHTML = `<p class="muted">Sin consumo en ${esc(d.cycle)}.</p>`; return; }

  // Servicio seleccionado (default: el top spender).
  if (!breakdownSvc || !svcs.some((s) => s.service_type === breakdownSvc)) {
    breakdownSvc = svcs[0].service_type;
  }
  const sel = svcs.find((s) => s.service_type === breakdownSvc) || svcs[0];

  // Pills de servicios (click → cambiar selección).
  const pills = svcs.map((s) => {
    const active = s.service_type === breakdownSvc ? " obs-svc-pill-active" : "";
    const c = svcColor(s.service_type);
    return `<button class="obs-svc-pill${active}" data-svc="${esc(s.service_type)}"
      style="--svc:${c}; border-color:${active ? c : "var(--border-2)"}">
      <span class="obs-svc-dot" style="background:${c}"></span>
      <span class="obs-svc-name">${esc(s.label)}</span>
      <span class="obs-svc-amt">$${money(s.amount)}</span>
      <span class="obs-svc-n">${s.resource_count}</span>
    </button>`;
  }).join("");

  // Tabla de recursos del servicio seleccionado.
  const res = sel.resources || [];
  const rows = res.map((r) => {
    const del = r.deleted ? '<span class="obs-del-badge">dado de baja</span>' : "";
    const hrs = r.hours != null ? `${r.hours}h` : "—";
    const up = r.unit_price != null ? `$${money(r.unit_price)}` : "—";
    return `<tr>
      <td class="obs-res-name">${esc(r.name || r.id)}${del}</td>
      <td class="obs-res-amt">$${money(r.amount)}</td>
      <td>${hrs}</td>
      <td>${up}</td>
      <td class="muted">${esc(r.region || "—")}</td>
    </tr>`;
  }).join("");

  box.innerHTML = `
    <div class="obs-breakdown-head">
      <h3>Detalle del ciclo <span class="obs-cycle-tag">${esc(d.cycle)}</span></h3>
      <span class="muted">Total: $${money(d.total)} · ${d.resource_count} recursos · BSS exacto</span>
    </div>
    <div class="obs-svc-pills">${pills}</div>
    <div class="obs-svc-detail">
      <div class="obs-svc-detail-head">
        <span style="color:${svcColor(sel.service_type)};font-weight:700">● ${esc(sel.label)}</span>
        <span class="muted">${sel.resource_count} recursos · $${money(sel.amount)}</span>
      </div>
      <table class="obs-table obs-breakdown-table"><thead><tr>
        <th>Recurso</th><th>Monto</th><th>Horas</th><th>Precio unit.</th><th>Región</th>
      </tr></thead><tbody>${rows || `<tr><td colspan="5" class="muted">Sin recursos.</td></tr>`}</tbody></table>
    </div>
  `;
  box.querySelectorAll(".obs-svc-pill").forEach((b) => {
    b.addEventListener("click", () => {
      breakdownSvc = b.dataset.svc;
      renderBreakdown(breakdownData);
    });
  });
}

// --- SVG area chart (hand-rolled, sin dependencias) ---
// Area chart con curva suave (monotone cubic Hermite, anti-overshoot),
// gradiente, gridlines, ejes con min/max y marcas temporales, y punto live
// pulsante. Se mide al ancho real del contenedor (ResizeObserver) → sin
// distorsión de stroke ni de texto.
const CHART = { H: 150, PAD_L: 42, PAD_R: 14, PAD_T: 16, PAD_B: 22 };
let gradId = 0;
const chartRO = new ResizeObserver((entries) => {
  for (const e of entries) {
    const svg = e.target;
    if (svg.__pts) renderChartGeometry(svg, svg.__pts);
  }
});

/** Tangentes monotone (Fritsch-Carlson): suave pero sin rebotes fuera de rango. */
function smoothPath(pts) {
  const n = pts.length;
  if (n < 2) return "";
  if (n === 2) return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)} L ${pts[1].x.toFixed(1)} ${pts[1].y.toFixed(1)}`;
  const h = [], m = [];
  for (let i = 0; i < n - 1; i++) {
    h[i] = pts[i + 1].x - pts[i].x;
    m[i] = h[i] !== 0 ? (pts[i + 1].y - pts[i].y) / h[i] : 0;
  }
  const t = new Array(n);
  t[0] = m[0];
  t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) {
    if (m[i - 1] * m[i] <= 0) t[i] = 0;
    else {
      const w0 = 2 * h[i - 1] + h[i];
      const w1 = h[i - 1] + 2 * h[i];
      t[i] = (w0 + w1) / (w0 / m[i - 1] + w1 / m[i]);
    }
  }
  let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const hh = h[i];
    const cp1x = pts[i].x + hh / 3, cp1y = pts[i].y + t[i] * hh / 3;
    const cp2x = pts[i + 1].x - hh / 3, cp2y = pts[i + 1].y - t[i + 1] * hh / 3;
    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)} ${cp2x.toFixed(1)} ${cp2y.toFixed(1)} ${pts[i + 1].x.toFixed(1)} ${pts[i + 1].y.toFixed(1)}`;
  }
  return d;
}

function buildGeom(points, W) {
  const { H, PAD_L, PAD_R, PAD_T, PAD_B } = CHART;
  const pw = Math.max(1, W - PAD_L - PAD_R);
  const ph = Math.max(1, H - PAD_T - PAD_B);
  const xs = points.map((p) => p.t);
  const ys = points.map((p) => Number(p.avg));
  const xMin = Math.min(...xs), xMax = Math.max(...xs);
  const yMin = Math.min(...ys), yMax = Math.max(...ys);
  const yRange = (yMax - yMin) || Math.abs(yMax) || 1;
  const yLo = yMin - yRange * 0.12;
  const yHi = yMax + yRange * 0.12;
  const sx = (t) => PAD_L + ((t - xMin) / (xMax - xMin || 1)) * pw;
  const sy = (v) => PAD_T + ((yHi - v) / (yHi - yLo || 1)) * ph;
  const pts = points.map((p) => ({ x: sx(p.t), y: sy(Number(p.avg)) }));
  const line = smoothPath(pts);
  const baseY = H - PAD_B;
  const first = pts[0], last = pts[pts.length - 1];
  const area = line ? `${line} L ${last.x.toFixed(1)} ${baseY} L ${first.x.toFixed(1)} ${baseY} Z` : "";
  const grid = [
    { y: PAD_T, v: yHi },
    { y: PAD_T + ph / 2, v: (yHi + yLo) / 2 },
    { y: baseY, v: yLo },
  ];
  return { area, line, dot: last, grid, xMin, xMax };
}

function svgChart() {
  const id = `obsGrad${gradId++}`;
  return `<svg class="obs-spark" viewBox="0 0 320 ${CHART.H}" role="img" aria-label="gráfico de métrica">
    <defs>
      <linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" class="obs-grad-top"/>
        <stop offset="100%" class="obs-grad-bot"/>
      </linearGradient>
    </defs>
    <g class="obs-grid"></g>
    <path class="obs-area" fill="url(#${id})"/>
    <path class="obs-line"/>
    <circle class="obs-dot-pulse" r="3.2"/>
    <circle class="obs-dot" r="3.2"/>
    <g class="obs-axis"></g>
  </svg>`;
}

function renderChartGeometry(svg, points) {
  const { H, PAD_L, PAD_R } = CHART;
  const pts = (points || []).filter((p) => p.avg != null && Number.isFinite(+p.avg));
  const W = svg.clientWidth || svg.parentElement?.clientWidth || 320;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const area = svg.querySelector(".obs-area");
  const line = svg.querySelector(".obs-line");
  const grid = svg.querySelector(".obs-grid");
  const axis = svg.querySelector(".obs-axis");
  const dot = svg.querySelector(".obs-dot");
  const dotPulse = svg.querySelector(".obs-dot-pulse");
  if (pts.length < 2) {
    area?.removeAttribute("d");
    line?.removeAttribute("d");
    dot?.setAttribute("opacity", "0");
    dotPulse?.setAttribute("opacity", "0");
    if (grid) grid.innerHTML = "";
    if (axis) axis.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" class="obs-empty">sin datos</text>`;
    return;
  }
  const g = buildGeom(pts, W);
  area?.setAttribute("d", g.area);
  line?.setAttribute("d", g.line);
  for (const c of [dot, dotPulse]) {
    if (!c) continue;
    c.setAttribute("cx", g.dot.x.toFixed(1));
    c.setAttribute("cy", g.dot.y.toFixed(1));
    c.setAttribute("opacity", "1");
  }
  if (grid) {
    grid.innerHTML = g.grid.map((gr) =>
      `<line x1="${PAD_L}" y1="${gr.y.toFixed(1)}" x2="${(W - PAD_R).toFixed(1)}" y2="${gr.y.toFixed(1)}" class="obs-gridline"/>`).join("");
  }
  if (axis) {
    const tFmt = (t) => new Date(t).toLocaleTimeString("es", { hour: "2-digit", minute: "2-digit" });
    const top = g.grid[0], bot = g.grid[2];
    axis.innerHTML =
      `<text x="${PAD_L - 6}" y="${(top.y + 3).toFixed(1)}" text-anchor="end" class="obs-axis-y">${fmt(top.v)}</text>` +
      `<text x="${PAD_L - 6}" y="${(bot.y + 3).toFixed(1)}" text-anchor="end" class="obs-axis-y">${fmt(bot.v)}</text>` +
      `<text x="${PAD_L}" y="${(H - 6).toFixed(1)}" text-anchor="start" class="obs-axis-x">${esc(tFmt(g.xMin))}</text>` +
      `<text x="${(W - PAD_R).toFixed(1)}" y="${(H - 6).toFixed(1)}" text-anchor="end" class="obs-axis-x">${esc(tFmt(g.xMax))}</text>`;
  }
}

/** Vincula cada svg recién creado: mide ancho, pinta geometría y observa resize. */
function attachCharts(box, metrics) {
  box.querySelectorAll(".obs-spark").forEach((svg) => {
    const card = svg.closest(".obs-metric-card");
    const m = metrics.find((mm) => mm.metric_name === card?.dataset.metricName);
    const pts = (m?.points || []).filter((p) => p.avg != null);
    svg.__pts = pts;
    renderChartGeometry(svg, pts);
    chartRO.observe(svg);
  });
}

/** Actualiza un SVG existente in-place (sin tear-down). */
function updateSpark(svg, points) {
  svg.__pts = points;
  renderChartGeometry(svg, points);
}

function fmt(n) { return Number(n).toLocaleString("es", { maximumFractionDigits: 2 }); }
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }

/** Skeleton de carga coherente con las superficies (shimmer sobre .obs-card-val). */
function skeletonCards(n) {
  return Array.from({ length: n }, () =>
    '<div class="obs-skeleton"><div class="obs-card-val">000</div></div>').join("");
}

// --- Import asistido: traer recurso existente a Terraform state ---
async function importResource(type, id, name, region) {
  const modal = document.getElementById("import-modal");
  const body = document.getElementById("import-modal-body");
  if (!modal || !body) return;
  modal.classList.add("open");
  body.innerHTML = `<p class="muted">Importando <b>${esc(type)}</b> ${esc(id)} al state de Terraform…</p>`;
  try {
    const res = await api("/tf/import", {
      method: "POST",
      body: JSON.stringify({ resource_type: type, resource_id: id, name: name || id, region: region || undefined }),
      timeoutMs: Infinity,
    });
    if (!res.ok) {
      body.innerHTML = `<div class="import-error">❌ Error en paso <b>${esc(res.step || "?")}</b>: ${esc(res.error || "desconocido")}</div>
        <pre class="import-steps">${esc(JSON.stringify(res.steps || [], null, 2))}</pre>
        <button class="view-btn" id="import-close">Cerrar</button>`;
    } else if (res.hcl) {
      body.innerHTML = `
        <p class="import-ok">✅ <b>${esc(res.address)}</b> importado. HCL generado:</p>
        <pre class="import-hcl">${esc(res.hcl)}</pre>
        <div class="import-actions">
          <button class="view-btn" id="import-copy">📋 Copiar</button>
          <button class="view-btn view-btn-ghost" id="import-to-chat">Abrir en chat</button>
          <button class="view-btn view-btn-ghost" id="import-close">Cerrar</button>
        </div>`;
      const hcl = res.hcl;
      document.getElementById("import-copy").addEventListener("click", () => {
        navigator.clipboard.writeText(hcl).then(() => toastImport("HCL copiado"));
      });
      document.getElementById("import-to-chat").addEventListener("click", () => {
        const input = document.getElementById("user-input");
        input.value = `Importé ${type} ${id} a Terraform. HCL generado:\n\n\`\`\`hcl\n${hcl}\n\`\`\``;
        modal.classList.remove("open");
        input.focus();
      });
    } else {
      body.innerHTML = `<p class="import-ok">⚠️ Import parcial: ${esc(res.warning || "sin HCL generado")}</p>
        <pre class="import-steps">${esc(JSON.stringify(res.steps || [], null, 2))}</pre>
        <button class="view-btn" id="import-close">Cerrar</button>`;
    }
    const closeBtn = document.getElementById("import-close");
    if (closeBtn) closeBtn.addEventListener("click", () => modal.classList.remove("open"));
  } catch (err) {
    body.innerHTML = `<div class="import-error">❌ ${esc(err.message)}</div><button class="view-btn" id="import-close">Cerrar</button>`;
    document.getElementById("import-close").addEventListener("click", () => modal.classList.remove("open"));
  }
}

function toastImport(msg) {
  const el = document.createElement("div");
  el.className = "import-toast";
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 2000);
}
