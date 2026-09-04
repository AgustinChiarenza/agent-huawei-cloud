// =========================================================================
// Pulse — capa reactiva del copilot. El agente "vive" aunque no escribas.
// (1) Pulse strip bajo el topbar: estado del loop + última revisión + alertas.
// (2) SSE de alertas → actualiza la campana Y tuesta los insights nuevos
//     in-context (no te enterás solo si vas a la tab Insights). Va por
//     fetch+ReadableStream, no EventSource: EventSource no manda headers y el
//     endpoint requiere el bearer JWT.
// (3) Status poll cada 15s para last_scan_ts.
// =========================================================================
import { api, authHeaders } from "./api.js";
import { esc } from "./dom.js";

let statusPoll = null;
let alertStream = null;   // AbortController de la conexión SSE activa
let alertRetryMs = 2000;
const seenIds = new Set();
let booted = false;

/** Arranca la capa reactiva. Idempotente. */
export function initPulse() {
  if (booted) return;
  booted = true;
  renderPulseIdle();
  startStatusPoll();
  startAlertSSE();
}

// --- Pulse strip ---------------------------------------------------------
function renderPulseIdle() {
  const el = document.getElementById("pulse-strip");
  if (!el) return;
  el.innerHTML = `<span class="pulse-dot"></span><span class="pulse-text">Conectando con el copilot…</span>`;
}

function renderPulse(status, unread) {
  const el = document.getElementById("pulse-strip");
  if (!el) return;
  if (!status || !status.enabled) {
    el.innerHTML = `<span class="pulse-dot off"></span><span class="pulse-text">Monitoreo desactivado</span>`;
    return;
  }
  const ago = formatAgo(status.last_scan_ts);
  const dotClass = status.running ? "" : "off";
  const parts = [
    `<span class="pulse-dot ${dotClass}"></span>`,
    `<span class="pulse-text">Monitoreando<span class="pulse-sep">·</span>revisión ${ago}<span class="pulse-sep">·</span><strong>${unread}</strong> alerta${unread === 1 ? "" : "s"}</span>`,
  ];
  el.innerHTML = parts.join("");
}

function formatAgo(ts) {
  if (!ts) return "—";
  const s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (s < 5) return "ahora";
  if (s < 60) return `hace ${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `hace ${m} min`;
  const h = Math.floor(m / 60);
  return `hace ${h} h`;
}

async function startStatusPoll() {
  const tick = async () => {
    let status = null, unread = 0;
    try { status = await api("/insights/status"); } catch { /* sin creds aún */ }
    try { const r = await api("/insights/unread"); unread = r.count || 0; } catch { /* noop */ }
    renderPulse(status, unread);
  };
  await tick();
  if (statusPoll) clearInterval(statusPoll);
  statusPoll = setInterval(tick, 15000);
}

// --- Alert SSE → bell + toasts ------------------------------------------
// No toestar el backlog al cargar la página (ya están en la campana + feed).
// Sólo toestar alertas genuinely nuevas que lleguen después.
let firstBatch = true;
const MAX_TOASTS = 3;

function startAlertSSE() {
  if (alertStream) return;
  connectAlertStream();
  pollUnread();
}

/** Abre el stream de alertas y lo mantiene abierto, reconectando con backoff.
 *
 * No usamos EventSource: no permite mandar headers, así que el JWT nunca
 * viajaba, el endpoint devolvía 401 y el navegador reintentaba para siempre —
 * la campana y las toasts nunca funcionaron. Con fetch mandamos el bearer
 * (mismo patrón que chat.js) y manejamos la reconexión a mano.
 */
async function connectAlertStream() {
  const ctrl = new AbortController();
  alertStream = ctrl;
  try {
    const res = await fetch("/api/insights/stream", {
      headers: authHeaders(),
      signal: ctrl.signal,
    });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
    alertRetryMs = 2000;  // conexión sana → reset del backoff

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let sep;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const rawEvent = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        const dataLine = rawEvent.split("\n").find((l) => l.startsWith("data:"));
        if (!dataLine) continue;
        let data;
        try { data = JSON.parse(dataLine.slice(5).trim()); } catch { continue; }
        handleAlertEvent(data);
      }
    }
  } catch { /* red caída, 401 por token vencido, etc. → reconectamos abajo */ }
  finally {
    if (alertStream === ctrl) alertStream = null;
  }
  if (ctrl.signal.aborted) return;
  // El server corta a las SSE_MAX_SEC (1h) además de los cortes de red: mientras
  // esperamos, el poll mantiene el contador de la campana vivo.
  pollUnread();
  setTimeout(connectAlertStream, alertRetryMs);
  alertRetryMs = Math.min(alertRetryMs * 2, 60000);
}

/** Cierra el stream (logout / teardown). */
export function stopAlertSSE() {
  if (alertStream) alertStream.abort();
  alertStream = null;
}

function handleAlertEvent(data) {
  if (!data || data.error || data.type === "close") return;
  setBellCount(data.count || 0);
  const items = data.items || [];
  const fresh = [];
  for (const it of items) {
    if (!it || it.acknowledged) continue;
    const id = String(it.id);
    if (seenIds.has(id)) continue;
    seenIds.add(id);
    fresh.push(it);
  }
  if (!fresh.length) return;
  // Primer batch (backlog al abrir la app) → no spamear toasts.
  if (firstBatch) { firstBatch = false; return; }
  // Si llegan muchas juntas → una sola toast agregada.
  if (fresh.length > MAX_TOASTS) {
    toastAggregate(fresh.length);
    return;
  }
  for (const it of fresh) toastAlert(it);
}

async function pollUnread() {
  try { const r = await api("/insights/unread"); setBellCount(r.count || 0); } catch { /* noop */ }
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

// --- Toast --------------------------------------------------------------
function trimStack() {
  const stack = document.getElementById("toast-stack");
  if (!stack) return;
  // Mantener sólo las MAX_TOASTS más recientes (las últimas del DOM).
  const toasts = stack.querySelectorAll(".toast:not(.out)");
  if (toasts.length <= MAX_TOASTS) return;
  const excess = toasts.length - MAX_TOASTS;
  for (let i = 0; i < excess; i++) toasts[i].classList.add("out");
  setTimeout(() => {
    stack.querySelectorAll(".toast.out").forEach((n) => n.remove());
  }, 300);
}

function toastAlert(it) {
  const stack = document.getElementById("toast-stack");
  if (!stack) return;
  const sev = it.severity || "info";
  const t = document.createElement("div");
  t.className = `toast ${sev}`;
  t.innerHTML = `
    <span class="toast-ico">${sevIcon(sev)}</span>
    <div class="toast-body">
      <div class="toast-title">${esc(it.title || "Alerta del copilot")}</div>
      <div class="toast-sev">${esc(sev)}</div>
    </div>
    <button class="toast-view" title="Ver en Insights">Ver →</button>
    <button class="toast-close" title="Cerrar">✕</button>
  `;
  stack.appendChild(t);
  trimStack();
  // Auto-dismiss tras 8s.
  const timer = setTimeout(() => dismiss(t), 8000);
  const dismiss = (node) => { clearTimeout(timer); if (node.parentNode) node.classList.add("out"); setTimeout(() => node.remove(), 300); };
  t.querySelector(".toast-close").addEventListener("click", () => dismiss(t));
  t.querySelector(".toast-view").addEventListener("click", () => {
    dismiss(t);
    const bell = document.getElementById("insights-bell");
    if (bell) bell.click();
  });
}

function toastAggregate(n) {
  const stack = document.getElementById("toast-stack");
  if (!stack) return;
  const t = document.createElement("div");
  t.className = "toast info";
  t.innerHTML = `
    <span class="toast-ico">${sevIcon("info")}</span>
    <div class="toast-body">
      <div class="toast-title">${n} alertas nuevas del copilot</div>
      <div class="toast-sev">revisar en Insights</div>
    </div>
    <button class="toast-view" title="Ver en Insights">Ver →</button>
    <button class="toast-close" title="Cerrar">✕</button>
  `;
  stack.appendChild(t);
  trimStack();
  const timer = setTimeout(() => dismiss(t), 8000);
  const dismiss = (node) => { clearTimeout(timer); if (node.parentNode) node.classList.add("out"); setTimeout(() => node.remove(), 300); };
  t.querySelector(".toast-close").addEventListener("click", () => dismiss(t));
  t.querySelector(".toast-view").addEventListener("click", () => {
    dismiss(t);
    const bell = document.getElementById("insights-bell");
    if (bell) bell.click();
  });
}

function sevIcon(sev) {
  if (sev === "critical" || sev === "warn")
    return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4M12 17h.01"/></svg>`;
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>`;
}
