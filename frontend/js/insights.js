// AI Insights — agente FinOps/SRE proactivo.
// Daily report + feed de alertas (SSE) + ask al agente con datos live.
import { api } from "./api.js";
import { esc } from "./dom.js";
import DOMPurify from "../vendor/dompurify.js";

// Allowlist estricto para el markdown del daily report / ask.
const MD_ALLOWED = {
  ALLOWED_TAGS: ["h1", "h2", "h3", "p", "strong", "code", "ul", "ol", "li", "blockquote", "span"],
  ALLOWED_ATTR: [],
};

let feedPoll = null;
let askHistory = [];
let lastReportDate = null;

export function initInsights() {
  const bell = document.getElementById("insights-bell");
  if (bell) bell.addEventListener("click", () => switchToInsightsView());
  const gen = document.getElementById("insights-gen-report");
  if (gen) gen.addEventListener("click", () => generateReport());
  const budgetBtn = document.getElementById("insights-budget-btn");
  if (budgetBtn) budgetBtn.addEventListener("click", () => openBudgetDialog());
  const send = document.getElementById("insights-send");
  const input = document.getElementById("insights-input");
  if (send && input) {
    send.addEventListener("click", () => sendAsk());
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendAsk(); }
    });
  }
  // Filtros del feed.
  const sevSel = document.getElementById("insights-filter-sev");
  const kindSel = document.getElementById("insights-filter-kind");
  const unreadChk = document.getElementById("insights-filter-unread");
  if (sevSel) sevSel.addEventListener("change", () => loadAlerts());
  if (kindSel) kindSel.addEventListener("change", () => loadAlerts());
  if (unreadChk) unreadChk.addEventListener("change", () => loadAlerts());
  const ackAll = document.getElementById("insights-ack-all");
  if (ackAll) ackAll.addEventListener("click", () => ackAllAlerts());
  // El SSE de la campana + toasts lo maneja pulse.js (capa reactiva).
  loadLoopStatus();
  loadFilterKinds();
}

export async function showInsightsView() {
  const v = document.getElementById("insights-view");
  if (v) v.style.display = "";
  loadDailyReport();
  loadAlerts();
  loadActions();
  if (!feedPoll) feedPoll = setInterval(() => { loadAlerts(); loadActions(); }, 15000);
}
export function hideInsightsView() {
  const v = document.getElementById("insights-view");
  if (v) v.style.display = "none";
  if (feedPoll) { clearInterval(feedPoll); feedPoll = null; }
}

function switchToInsightsView() {
  document.querySelectorAll(".nav-btn[data-view]").forEach((b) =>
    b.classList.toggle("active", b.dataset.view === "insights"));
  // hide other views
  document.querySelector(".chat-area").style.display = "none";
  const obs = document.getElementById("obs-view"); if (obs) obs.style.display = "none";
  const sol = document.getElementById("solution-view"); if (sol) sol.style.display = "none";
  showInsightsView();
}

// --- Loop status badge ---
async function loadLoopStatus() {
  const el = document.getElementById("insights-loop-status");
  if (!el) return;
  try {
    const s = await api("/insights/status");
    if (!s.enabled) { el.textContent = "loop off"; el.className = "insights-loop-badge warn"; return; }
    el.textContent = s.running ? `loop · tick ${s.tick_sec}s` : "loop detenido";
    el.className = `insights-loop-badge ${s.running ? "ok" : "warn"}`;
  } catch { el.textContent = ""; }
}

// --- Daily report ---
async function loadDailyReport() {
  const box = document.getElementById("insights-report");
  if (!box) return;
  box.innerHTML = reportSkeleton();
  try {
    const r = await api("/insights/report");
    lastReportDate = r.date;
    box.innerHTML = renderReport(r);
  } catch (err) {
    if (String(err).includes("404")) {
      box.innerHTML = '<p class="muted">Todavía no hay reporte de hoy. </p><button class="view-btn" id="insights-gen-empty">✦ Generar ahora</button>';
      const b = document.getElementById("insights-gen-empty");
      if (b) b.addEventListener("click", () => generateReport());
    } else {
      box.innerHTML = '<p class="muted">No se pudo cargar el reporte (¿loguéate con AK/SK).</p>';
    }
  }
}

async function generateReport() {
  const box = document.getElementById("insights-report");
  if (box) box.innerHTML = reportSkeleton();
  const btn = document.getElementById("insights-gen-report");
  if (btn) { btn.disabled = true; btn.textContent = "Generando…"; }
  try {
    const r = await api("/insights/report/generate", { method: "POST" });
    lastReportDate = r.date;
    if (box) box.innerHTML = renderReport(r);
  } catch (err) {
    if (box) box.innerHTML = `<p class="muted">Falló la generación: ${esc(String(err)).slice(0, 200)}</p>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "✦ Generar reporte de hoy"; }
  }
}

// --- Reporte híbrido: dashboard de KPIs reales + narrativa LLM ---
function renderReport(r) {
  const data = r.data || {};
  const struct = data.struct;
  let html = "";
  if (struct) {
    html += renderDashboard(struct, data.trend);
    html += `<div class="insights-narrative"><h3>Análisis & recomendaciones</h3>${renderMarkdown(r.body_md || "")}</div>`;
  } else {
    // Reporte legacy (sin struct) → sólo narrativa markdown.
    html += renderMarkdown(r.body_md || "");
  }
  return html;
}

const fmtMoney = (v) => (typeof v === "number" && !Number.isNaN(v)
  ? `$${v.toLocaleString("es-AR", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
  : "—");
const fmtNum = (v) => (typeof v === "number" && !Number.isNaN(v) ? v.toLocaleString("es-AR") : "—");

function renderDashboard(s, trend) {
  const cost = s.cost || {};
  const fleet = s.fleet || {};
  const partial = s.partial
    ? `<div class="insights-partial">⚠ Snapshot parcial: alguna fuente (BSS/CES/inventario) no respondió. Los KPIs disponibles se muestran igual.</div>`
    : "";
  return `${partial}
    <div class="insights-kpis">
      ${kpiCard("Costo del mes", cost.available ? fmtMoney(cost.total_month) : "s/d",
        cost.available ? `Proyección ${fmtMoney(cost.projected_month)}` : "fuente no disponible",
        cost.available ? "neutral" : "muted")}
      ${kpiCard("Run-rate diario", cost.available && cost.daily_run_rate != null ? fmtMoney(cost.daily_run_rate) : "s/d",
        cost.source ? `fuente: ${esc(cost.source)}` : "", "neutral")}
      ${kpiCard("Recursos", fmtNum(fleet.total),
        `${fleet.ecs_count != null ? fleet.ecs_count : "—"} ECS · ${fleet.running != null ? fleet.running : "—"} running`, "neutral")}
      ${kpiCard("Anomalías", fmtNum(s.anomalies_count),
        `${(s.idle || []).length} idle · ${(s.spikes || []).length} spike · ${(s.no_metrics || []).length} s/métricas`,
        s.anomalies_count > 0 ? "warn" : "ok")}
      ${securityKpi(s.security || {})}
      ${healthKpi(s.health || {})}
    </div>
    ${budgetBar(cost.budget)}
    ${trend && trend.available ? costTrendSvg(trend) : ""}
    ${spendersTable(s.top_spenders || [])}
    ${anomalySection(s)}
    ${securitySection(s.security || {})}
    ${healthSection(s.health || {})}`;
}

function healthKpi(h) {
  const total = (h.disk_full_count || 0) + (h.rds_cpu_high_count || 0) + (h.cce_cpu_high_count || 0);
  const sub = `${h.disk_full_count || 0} disco · ${h.rds_cpu_high_count || 0} RDS · ${h.cce_cpu_high_count || 0} CCE`;
  return kpiCard("Salud recursos", fmtNum(total), sub, total > 0 ? "warn" : "ok");
}

function healthSection(h) {
  if (!h || !(h.disk_full_count || (h.cpu_high || []).length)) return "";
  const parts = [];
  if (h.disk_full_count) {
    const lis = (h.disk_full || []).map((x) => `<li><span class="anom-name">${esc(x.title)}</span><span class="anom-detail">${esc(x.severity)}</span></li>`).join("");
    parts.push(`<div class="anom-block anom-critical"><div class="anom-title">Discos sobre umbral · ${h.disk_full_count}</div><ul>${lis}</ul></div>`);
  }
  if ((h.cpu_high || []).length) {
    const lis = h.cpu_high.map((x) => `<li><span class="anom-name">${esc(x.title)}</span></li>`).join("");
    parts.push(`<div class="anom-block anom-warn"><div class="anom-title">CPU alto (RDS/CCE)</div><ul>${lis}</ul></div>`);
  }
  return `<div class="insights-anomalies"><h3>Salud de recursos</h3>${parts.join("")}</div>`;
}

function securityKpi(sec) {
  const total = (sec.sg_open_count || 0) + (sec.elb_5xx_count || 0)
    + (sec.rare_ip_count || 0) + (sec.incident_count || 0) + (sec.cost_anomaly || []).length;
  const sub = `${sec.sg_open_count || 0} SG · ${sec.elb_5xx_count || 0} 5xx · ${sec.incident_count || 0} CTS`;
  return kpiCard("Seguridad", fmtNum(total), sub,
    total > 0 ? (sec.incident_count || sec.sg_open_count ? "critical" : "warn") : "ok");
}

function securitySection(sec) {
  if (!sec || !(sec.sg_open_count || sec.elb_5xx_count || sec.rare_ip_count || sec.incident_count || (sec.cost_anomaly || []).length)) {
    return "";
  }
  const parts = [];
  if (sec.sg_open_count) {
    const lis = (sec.sg_open || []).map((x) => `<li><span class="anom-name">${esc(x.title)}</span><span class="anom-detail">${esc(x.severity)}</span></li>`).join("");
    parts.push(`<div class="anom-block anom-critical"><div class="anom-title">Security groups abiertos · ${sec.sg_open_count}</div><ul>${lis}</ul></div>`);
  }
  if (sec.elb_5xx_count) {
    const lis = (sec.elb_5xx || []).map((x) => `<li><span class="anom-name">${esc(x.title)}</span></li>`).join("");
    parts.push(`<div class="anom-block anom-warn"><div class="anom-title">Spike de 5xx en ELB · ${sec.elb_5xx_count}</div><ul>${lis}</ul></div>`);
  }
  if (sec.rare_ip_count) {
    parts.push(`<div class="anom-block anom-warn"><div class="anom-title">IPs de origen nuevas (CTS) · ${sec.rare_ip_count}</div><ul>${(sec.rare_ips || []).map((ip) => `<li><span class="anom-name">${esc(ip)}</span></li>`).join("")}</ul></div>`);
  }
  if (sec.incident_count) {
    const lis = (sec.incidents || []).map((x) => `<li><span class="anom-name">${esc(x.title)}</span><span class="anom-detail">${esc(x.severity)}</span></li>`).join("");
    parts.push(`<div class="anom-block anom-critical"><div class="anom-title">Incidentes CTS · ${sec.incident_count}</div><ul>${lis}</ul></div>`);
  }
  if ((sec.cost_anomaly || []).length) {
    const lis = sec.cost_anomaly.map((x) => `<li><span class="anom-name">${esc(x.title)}</span><span class="anom-detail">${esc(x.severity)}</span></li>`).join("");
    parts.push(`<div class="anom-block anom-critical"><div class="anom-title">Anomalía de costo</div><ul>${lis}</ul></div>`);
  }
  return `<div class="insights-anomalies"><h3>Seguridad & costo</h3>${parts.join("")}</div>`;
}

function kpiCard(label, value, sub, tone = "neutral") {
  return `<div class="kpi-card kpi-${tone}">
    <div class="kpi-label">${esc(label)}</div>
    <div class="kpi-value">${esc(String(value))}</div>
    <div class="kpi-sub">${esc(sub || "")}</div>
  </div>`;
}

function budgetBar(b) {
  if (!b) return "";
  const pct = Math.min(100, Math.max(0, b.pct || 0));
  const over = b.status === "over";
  return `<div class="budget-bar ${over ? "over" : "ok"}">
    <div class="budget-bar-head">
      <span>Budget mensual</span>
      <span>${fmtMoney(b.projected)} / ${fmtMoney(b.budget)} · ${b.pct != null ? b.pct + "%" : "—"}</span>
    </div>
    <div class="budget-bar-track"><div class="budget-bar-fill" style="width:${pct}%"></div></div>
    ${over ? `<div class="budget-bar-over">Excedido por ${fmtMoney(b.over)}</div>` : ""}
  </div>`;
}

// Sparkline de tendencia mensual (SVG, sin deps).
function costTrendSvg(trend) {
  const pts = (trend.series || []).filter((p) => typeof p.total === "number");
  if (pts.length < 2) return "";
  const W = 320, H = 64, PAD = 6;
  const xs = pts.map((_, i) => PAD + (i * (W - 2 * PAD)) / (pts.length - 1));
  const ys = pts.map((p) => p.total);
  const maxY = Math.max(...ys, 1);
  const y = (v) => H - PAD - (v / maxY) * (H - 2 * PAD);
  const line = xs.map((x, i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y(ys[i]).toFixed(1)}`).join(" ");
  const area = `${line} L${xs[xs.length - 1].toFixed(1)},${H - PAD} L${xs[0].toFixed(1)},${H - PAD} Z`;
  const labels = pts.map((p, i) => `<text x="${xs[i].toFixed(1)}" y="${H - 1}" class="spark-label">${(p.cycle || "").slice(5)}</text>`).join("");
  return `<div class="insights-trend">
    <div class="insights-trend-head"><span>Tendencia de costo ECS</span><span class="muted">6 meses · BSS</span></div>
    <svg class="spark" viewBox="0 0 ${W} ${H + 12}" preserveAspectRatio="xMidYMid meet">
      <path d="${area}" class="spark-area"/>
      <path d="${line}" class="spark-line"/>
      ${xs.map((x, i) => `<circle cx="${x.toFixed(1)}" cy="${y(ys[i]).toFixed(1)}" r="2.5" class="spark-dot"/>`).join("")}
      ${labels}
    </svg>
  </div>`;
}

function spendersTable(rows) {
  if (!rows.length) return "";
  const body = rows.map((r) => `<tr>
    <td>${esc(r.name || "—")}</td>
    <td>${esc(r.mode || "—")}</td>
    <td class="num">${fmtMoney(r.spend)}</td>
    <td class="num">${fmtMoney(r.projected)}</td>
    <td class="num">${r.hours_on != null ? fmtNum(r.hours_on) + "h" : "—"}</td>
  </tr>`).join("");
  return `<div class="insights-spenders">
    <h3>Top spenders</h3>
    <table class="insights-table"><thead><tr>
      <th>Recurso</th><th>Modo</th><th class="num">Consumido</th><th class="num">Proyección</th><th class="num">Horas on</th>
    </tr></thead><tbody>${body}</tbody></table>
  </div>`;
}

function anomalySection(s) {
  const parts = [];
  if ((s.idle || []).length) {
    parts.push(anomalyList("Idle (CPU bajo)", s.idle, "warn", (x) => `CPU ${x.cpu_avg}%`));
  }
  if ((s.spikes || []).length) {
    parts.push(anomalyList("CPU elevado", s.spikes, "critical", (x) => `CPU ${x.cpu_avg}%`));
  }
  if ((s.no_metrics || []).length) {
    parts.push(anomalyList("Sin métricas (gap monitoring)", s.no_metrics, "muted", () => ""));
  }
  if (!parts.length) return "";
  return `<div class="insights-anomalies"><h3>Anomalías</h3>${parts.join("")}</div>`;
}

function anomalyList(title, items, tone, detail) {
  const lis = items.map((x) => `<li><span class="anom-name">${esc(x.name)}</span>${detail(x) ? `<span class="anom-detail">${esc(detail(x))}</span>` : ""}</li>`).join("");
  return `<div class="anom-block anom-${tone}"><div class="anom-title">${esc(title)} · ${items.length}</div><ul>${lis}</ul></div>`;
}

// --- Alert feed ---
function currentFilters() {
  const sev = (document.getElementById("insights-filter-sev") || {}).value || "";
  const kind = (document.getElementById("insights-filter-kind") || {}).value || "";
  const unread = !!(document.getElementById("insights-filter-unread") || {}).checked;
  return { severity: sev, kind, unread };
}

async function loadFilterKinds() {
  const sel = document.getElementById("insights-filter-kind");
  if (!sel) return;
  try {
    const r = await api("/insights/kinds");
    const cur = sel.value;
    sel.innerHTML = '<option value="">Todos tipos</option>' +
      (r.kinds || []).map((k) => `<option value="${esc(k)}">${esc(k)}</option>`).join("");
    if (cur) sel.value = cur;
  } catch { /* noop */ }
}

async function loadAlerts() {
  const box = document.getElementById("insights-alerts");
  if (!box) return;
  // Skeleton sólo en la primera carga (sin cards aún) → evita flash en poll.
  if (!box.querySelector(".insight-card") && !box.querySelector(".muted")) {
    box.innerHTML = alertsSkeleton();
  }
  const f = currentFilters();
  const qs = new URLSearchParams();
  if (f.severity) qs.set("severity", f.severity);
  if (f.kind) qs.set("kind", f.kind);
  if (f.unread) qs.set("unread", "1");
  let items = [];
  try {
    const r = await api(`/insights/feed${qs.toString() ? "?" + qs : ""}`);
    items = r.items || [];
  } catch {
    return;
  }
  const countEl = document.getElementById("insights-alert-count");
  if (countEl) countEl.textContent = items.length ? `(${items.length})` : "";
  if (!items.length) {
    box.innerHTML = '<p class="muted">Sin alertas para este filtro. El agente monitorea cada pocos minutos.</p>';
    return;
  }
  box.innerHTML = items.map(alertCardHtml).join("");
  // Click en la card → expande/colapsa el body. Botón ack no dispara toggle.
  box.querySelectorAll(".insight-card").forEach((c) => {
    c.addEventListener("click", (e) => {
      if (e.target.closest("[data-ack]")) return;
      c.classList.toggle("expanded");
    });
  });
  box.querySelectorAll("[data-ack]").forEach((b) => {
    b.addEventListener("click", async (e) => {
      e.stopPropagation();
      const id = b.dataset.ack;
      try { await api(`/insights/${id}/ack`, { method: "POST" }); } catch { /* noop */ }
      loadAlerts();
    });
  });
}

async function ackAllAlerts() {
  const f = currentFilters();
  const body = {};
  if (f.severity) body.severity = f.severity;
  if (f.kind) body.kind = f.kind;
  try {
    const r = await api("/insights/ack-all", { method: "POST", body: JSON.stringify(body) });
    toast(` ${r.acked || 0} alertas marcadas como leídas`);
    loadAlerts();
  } catch (err) {
    toast(`Error: ${String(err).slice(0, 120)}`);
  }
}

function toast(msg) {
  const stack = document.getElementById("toast-stack");
  if (!stack) return;
  const t = document.createElement("div");
  t.className = "toast info";
  t.innerHTML = `<div class="toast-body"><div class="toast-title">${esc(msg)}</div></div>`;
  stack.appendChild(t);
  setTimeout(() => { t.classList.add("out"); setTimeout(() => t.remove(), 300); }, 3000);
}

// --- Budget dialog ---
async function openBudgetDialog() {
  let current = null;
  try { current = await api("/insights/budget"); } catch { /* noop */ }
  const cur = current && typeof current.amount === "number" ? `$${current.amount.toFixed(2)}` : "no seteado";
  const raw = window.prompt(`Budget mensual (USD).\nActual: ${cur}\n\nIngresá un monto o dejá vacío para quitar el override y volver al default.`, current && current.amount != null ? String(current.amount) : "");
  if (raw === null) return;  // canceló
  const val = raw.trim() === "" ? null : Number(raw.replace(/[^\d.]/g, ""));
  if (val !== null && (Number.isNaN(val) || val < 0)) { toast("Monto inválido"); return; }
  try {
    await api("/insights/budget", { method: "POST", body: JSON.stringify({ amount: val }) });
    toast(val ? `Budget seteado en $${val.toFixed(2)}` : "Budget override quitado");
    loadDailyReport();
  } catch (err) {
    toast(`Error: ${String(err).slice(0, 120)}`);
  }
}

function sevIcon(sev) {
  // severity no se comunica sólo por color: ícono + barra + label.
  if (sev === "critical") return `<svg class="insight-sev-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/></svg>`;
  if (sev === "warn") return `<svg class="insight-sev-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/></svg>`;
  return `<svg class="insight-sev-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>`;
}

function alertCardHtml(a) {
  const sev = a.severity || "info";
  const time = (a.created_at || "").replace("T", " ").slice(11, 16);
  const hasBody = !!(a.body && a.body.trim());
  return `
    <div class="insight-card ${esc(sev)} ${a.acknowledged ? "acked" : ""}">
      <div class="insight-card-head">
        ${sevIcon(sev)}
        <span class="insight-title">${esc(a.title)}</span>
        <span class="insight-sev ${esc(sev)}">${esc(sev)}</span>
        <span class="insight-time">${esc(time)}</span>
        ${hasBody ? `<svg class="insight-chev" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>` : ""}
      </div>
      ${hasBody ? `<div class="insight-body">${renderMarkdown(a.body || "")}</div>` : ""}
      ${!a.acknowledged ? `<div class="insight-meta"><button class="insight-ack" data-ack="${esc(String(a.id))}">Marcar leída</button></div>` : ""}
    </div>`;
}

// (Bell SSE + toast → pulse.js, la capa reactiva.)

// --- Ask ---
async function sendAsk() {
  const input = document.getElementById("insights-input");
  const box = document.getElementById("insights-chat");
  if (!input || !box) return;
  const q = input.value.trim();
  if (!q) return;
  input.value = "";
  box.insertAdjacentHTML("beforeend", `<div class="insights-bubble user">${esc(q)}</div>`);
  const pending = document.createElement("div");
  pending.className = "insights-bubble assistant pending";
  pending.textContent = "Pensando con datos live…";
  box.appendChild(pending);
  box.scrollTop = box.scrollHeight;
  try {
    const r = await api("/insights/ask", {
      method: "POST", body: JSON.stringify({ question: q, history: askHistory }),
    });
    pending.classList.remove("pending");
    pending.innerHTML = renderMarkdown(r.answer || "");
    askHistory.push({ role: "user", content: q });
    askHistory.push({ role: "assistant", content: r.answer || "" });
    if (askHistory.length > 20) askHistory = askHistory.slice(-20);
  } catch (err) {
    pending.classList.remove("pending");
    pending.innerHTML = `<p class="muted">Error: ${esc(String(err)).slice(0, 200)}</p>`;
  }
  box.scrollTop = box.scrollHeight;
}

// --- Skeletons de carga (shimmer sobre .insights-skeleton) ---
function reportSkeleton() {
  // Párrafos + líneas de ancho variado para simular prosa del daily report.
  const line = (w) => `<div class="insights-skeleton" style="height:10px;width:${w}%"></div>`;
  return [
    '<div class="insights-skeleton" style="height:20px;width:55%"></div>',
    line(95), line(88), line(92), line(40),
    '<div style="height:8px"></div>',
    line(95), line(70),
  ].join("");
}
function alertsSkeleton() {
  return Array.from({ length: 3 }, () =>
    `<div class="insights-skeleton" style="height:64px;margin-bottom:8px"></div>`).join("");
}

// --- Markdown mínimo, seguro y block-aware (escape primero) ---
// Parser línea por línea: headings, listas (- /*), bloques de cita (>),
// párrafos. NO inyecta <br> entre bloques (eso rompía listas y cards).
function renderMarkdown(text) {
  const inline = (s) =>
    s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
     .replace(/`(.+?)`/g, "<code>$1</code>");
  const lines = (text || "").replace(/\r/g, "").split("\n");
  const out = [];
  let para = [];
  let list = [];
  const flushPara = () => {
    if (para.length) { out.push(`<p>${inline(para.join(" "))}</p>`); para = []; }
  };
  const flushList = () => {
    if (list.length) { out.push(`<ul>${list.map((i) => `<li>${inline(i)}</li>`).join("")}</ul>`); list = []; }
  };
  for (const raw of lines) {
    const line = raw.trimEnd();
    if (!line.trim()) { flushList(); flushPara(); continue; }
    const h3 = line.match(/^###\s+(.*)$/);
    const h2 = line.match(/^##\s+(.*)$/);
    const h1 = line.match(/^#\s+(.*)$/);
    const li = line.match(/^[-*]\s+(.*)$/);
    const bq = line.match(/^>\s?(.*)$/);
    if (h1 || h2 || h3) { flushList(); flushPara(); out.push(`<h${h1?1:h2?2:3}>${inline((h1||h2||h3)[1])}</h${h1?1:h2?2:3}>`); continue; }
    if (li) { flushPara(); list.push(li[1]); continue; }
    if (bq) { flushList(); flushPara(); out.push(`<blockquote>${inline(bq[1])}</blockquote>`); continue; }
    flushList(); para.push(line.trim());
  }
  flushList(); flushPara();
  return DOMPurify.sanitize(out.join(""), MD_ALLOWED);
}

// --- Acciones correctivas (FinOps accionable) ---

const ACTION_ICONS = {
  stop_ecs: "⏹", start_ecs: "▶", resize_ecs: "↕", delete_evs: "🗑", delete_elb: "🗑",
};
const ACTION_LABELS = {
  stop_ecs: "Detener ECS", start_ecs: "Iniciar ECS", resize_ecs: "Resizar ECS",
  delete_evs: "Eliminar volumen", delete_elb: "Eliminar ELB",
};

async function loadActions() {
  const list = document.getElementById("actions-list");
  const countEl = document.getElementById("actions-count");
  if (!list) return;
  try {
    const r = await api("/actions?status=pending");
    const rows = r.actions || [];
    if (countEl) countEl.textContent = rows.length ? String(rows.length) : "";
    if (!rows.length) {
      list.innerHTML = '<p class="muted">Sin acciones pendientes.</p>';
      return;
    }
    list.innerHTML = rows.map(actionCardHtml).join("");
    list.querySelectorAll("[data-approve]").forEach((b) =>
      b.addEventListener("click", () => approveAction(parseInt(b.dataset.approve, 10))));
    list.querySelectorAll("[data-reject]").forEach((b) =>
      b.addEventListener("click", () => rejectAction(parseInt(b.dataset.reject, 10))));
    list.querySelectorAll("[data-apply]").forEach((b) =>
      b.addEventListener("click", () => applyAction(parseInt(b.dataset.apply, 10))));
  } catch { /* noop */ }
}

function actionCardHtml(a) {
  const icon = ACTION_ICONS[a.kind] || "•";
  const label = ACTION_LABELS[a.kind] || a.kind;
  const target = esc(a.target_name || a.target_id);
  const savings = a.params && a.params.savings_monthly
    ? ` · ahorro ~$${a.params.savings_monthly}/mes` : "";
  const statusBadge = a.status === "approved"
    ? '<span class="action-status approved">aprobada</span>' : "";
  const buttons = a.status === "pending"
    ? `<button class="view-btn action-approve" data-approve="${a.id}">Aprobar</button>
       <button class="view-btn action-reject" data-reject="${a.id}">Rechazar</button>`
    : a.status === "approved"
    ? `<button class="view-btn action-apply" data-apply="${a.id}">Aplicar ahora</button>
       <button class="view-btn action-reject" data-reject="${a.id}">Cancelar</button>`
    : "";
  return `
    <div class="action-card ${esc(a.status)}">
      <div class="action-head">
        <span class="action-icon">${icon}</span>
        <span class="action-label">${esc(label)}</span>
        <span class="action-target">${target}</span>
        ${statusBadge}
      </div>
      <div class="action-reason">${esc(a.reason)}${savings}</div>
      ${buttons ? `<div class="action-buttons">${buttons}</div>` : ""}
      ${a.result && a.result.error ? `<div class="action-error">⚠ ${esc(a.result.error)}</div>` : ""}
    </div>`;
}

async function approveAction(id) {
  try {
    await api(`/actions/${id}/approve`, { method: "POST" });
    toast("Acción aprobada. Confirmá con Aplicar.");
    loadActions();
  } catch (e) { toast("Error al aprobar"); }
}

async function rejectAction(id) {
  try {
    await api(`/actions/${id}/reject`, { method: "POST" });
    loadActions();
  } catch (e) { toast("Error al rechazar"); }
}

async function applyAction(id) {
  if (!confirm("Confirmás la ejecución de esta acción sobre tu infra real?")) return;
  toast("Ejecutando…");
  try {
    const r = await api(`/actions/${id}/apply`, { method: "POST" });
    if (r.status === "applied") toast("✓ Acción aplicada");
    else toast("⚠ La acción falló — ver detalle");
    loadActions();
  } catch (e) { toast("Error al aplicar"); }
}

function toast(msg) {
  const stack = document.getElementById("toast-stack");
  if (!stack) return;
  const t = document.createElement("div");
  t.className = "toast";
  t.textContent = msg;
  stack.appendChild(t);
  setTimeout(() => t.remove(), 3500);
}
