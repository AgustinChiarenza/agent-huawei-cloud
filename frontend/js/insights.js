// AI Insights — agente FinOps/SRE proactivo.
// Daily report + feed de alertas (SSE) + ask al agente con datos live.
import { api } from "./api.js";
import { esc } from "./dom.js";
import DOMPurify from "../vendor/dompurify.js";

// Allowlist estricto para el markdown del daily report / ask.
const MD_ALLOWED = {
  ALLOWED_TAGS: ["h1", "h2", "h3", "p", "strong", "code", "ul", "ol", "li", "br", "blockquote", "span"],
  ALLOWED_ATTR: [],
};

let bellSSE = null;
let feedPoll = null;
let askHistory = [];
let lastReportDate = null;

export function initInsights() {
  const bell = document.getElementById("insights-bell");
  if (bell) bell.addEventListener("click", () => switchToInsightsView());
  const gen = document.getElementById("insights-gen-report");
  if (gen) gen.addEventListener("click", () => generateReport());
  const send = document.getElementById("insights-send");
  const input = document.getElementById("insights-input");
  if (send && input) {
    send.addEventListener("click", () => sendAsk());
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendAsk(); }
    });
  }
  startBell();
  loadLoopStatus();
}

export async function showInsightsView() {
  const v = document.getElementById("insights-view");
  if (v) v.style.display = "";
  loadDailyReport();
  loadAlerts();
  if (!feedPoll) feedPoll = setInterval(loadAlerts, 15000);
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
    box.innerHTML = renderMarkdown(r.body_md || "");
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
    if (box) box.innerHTML = renderMarkdown(r.body_md || "");
  } catch (err) {
    if (box) box.innerHTML = `<p class="muted">Falló la generación: ${esc(String(err)).slice(0, 200)}</p>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "✦ Generar reporte de hoy"; }
  }
}

// --- Alert feed ---
async function loadAlerts() {
  const box = document.getElementById("insights-alerts");
  if (!box) return;
  // Skeleton sólo en la primera carga (sin cards aún) → evita flash en poll.
  if (!box.querySelector(".insight-card") && !box.querySelector(".muted")) {
    box.innerHTML = alertsSkeleton();
  }
  let items = [];
  try {
    const r = await api("/insights/feed");
    items = r.items || [];
  } catch {
    return;
  }
  const countEl = document.getElementById("insights-alert-count");
  if (countEl) countEl.textContent = items.length ? `(${items.length})` : "";
  if (!items.length) {
    box.innerHTML = '<p class="muted">Sin alertas. El agente monitorea cada pocos minutos.</p>';
    return;
  }
  box.innerHTML = items.map(alertCardHtml).join("");
  box.querySelectorAll("[data-ack]").forEach((b) => {
    b.addEventListener("click", async () => {
      const id = b.dataset.ack;
      try { await api(`/insights/${id}/ack`, { method: "POST" }); } catch { /* noop */ }
      loadAlerts(); updateBellCount();
    });
  });
}

function sevIcon(sev) {
  // severity no se comunica sólo por color: ícono + barra + label.
  if (sev === "critical") return `<svg class="insight-sev-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/></svg>`;
  if (sev === "warn") return `<svg class="insight-sev-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/></svg>`;
  return `<svg class="insight-sev-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>`;
}

function alertCardHtml(a) {
  const sev = a.severity || "info";
  const time = (a.created_at || "").replace("T", " ").slice(0, 16);
  return `
    <div class="insight-card ${esc(sev)} ${a.acknowledged ? "acked" : ""}">
      <div class="insight-card-head">
        <span class="insight-title">${sevIcon(sev)}${esc(a.title)}</span>
        <span class="insight-sev ${esc(sev)}">${esc(sev)}</span>
      </div>
      <div class="insight-body">${renderMarkdown(a.body || "")}</div>
      <div class="insight-meta">
        <span class="insight-time">${esc(time)}</span>
        ${a.acknowledged ? "" : `<button class="insight-ack" data-ack="${esc(String(a.id))}">Marcar leída</button>`}
      </div>
    </div>`;
}

// --- Bell (SSE) ---
function startBell() {
  if (bellSSE) return;
  try {
    bellSSE = new EventSource("/api/insights/stream");
    bellSSE.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        if (data.error) return;
        setBellCount(data.count || 0);
      } catch { /* noop */ }
    };
    bellSSE.onerror = () => { /* el navegador reconecta solo */ };
  } catch { /* SSE no soportado → fallback poll */ setInterval(updateBellCount, 20000); }
  updateBellCount();
}

async function updateBellCount() {
  try {
    const r = await api("/insights/unread");
    setBellCount(r.count || 0);
  } catch { /* noop */ }
}

function setBellCount(n) {
  const badge = document.getElementById("bell-badge");
  const bell = document.getElementById("insights-bell");
  if (!badge || !bell) return;
  if (n > 0) {
    badge.textContent = n > 99 ? "99+" : String(n);
    badge.style.display = "";
    bell.classList.add("has-unread");
  } else {
    badge.style.display = "none";
    bell.classList.remove("has-unread");
  }
}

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

// --- Markdown mínimo y seguro (escape primero) ---
function renderMarkdown(text) {
  let html = esc(text || "");
  // headings
  html = html.replace(/^### (.*)$/gm, "<h3>$1</h3>");
  html = html.replace(/^## (.*)$/gm, "<h2>$1</h2>");
  html = html.replace(/^# (.*)$/gm, "<h1>$1</h1>");
  // bold + code
  html = html.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/`(.+?)`/g, "<code>$1</code>");
  // listas
  html = html.replace(/^(?:- |\* )(.*)$/gm, "<li>$1</li>");
  html = html.replace(/(<li>[\s\S]*?<\/li>)(?!\s*<li>)/g, "<ul>$1</ul>");
  // saltos de línea sueltos → <br> (fuera de bloques)
  html = html.replace(/\n/g, "<br>");
  // limpiar <br> entre elementos de lista
  html = html.replace(/<li><br>/g, "<li>").replace(/<br><\/li>/g, "</li>");
  return DOMPurify.sanitize(html, MD_ALLOWED);
}
