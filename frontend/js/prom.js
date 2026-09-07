// =========================================================================
// Vista Observabilidad — Prometheus exporter + Grafana embebido.
// Status del exporter, config de scrape, iframe al dashboard y raw preview.
// =========================================================================
import { api, authHeaders } from "./api.js";

let statusTimer = null;

export function initProm() {
  const refresh = document.getElementById("prom-refresh");
  if (refresh && !refresh.dataset.wired) {
    refresh.dataset.wired = "1";
    refresh.addEventListener("click", () => loadPromStatus(true));
  }
}

export async function showPromView() {
  document.querySelector(".chat-area").style.display = "none";
  document.getElementById("prom-view").style.display = "flex";
  await Promise.allSettled([loadPromStatus(), loadPromRaw(), loadPromConfig()]);
  // Refresca el status cada 15s mientras la vista está abierta.
  if (!statusTimer) statusTimer = setInterval(() => {
    if (document.getElementById("prom-view").style.display === "none") return;
    loadPromStatus();
  }, 15000);
}

export function hidePromView() {
  document.getElementById("prom-view").style.display = "none";
  document.querySelector(".chat-area").style.display = "";
  if (statusTimer) { clearInterval(statusTimer); statusTimer = null; }
}

async function loadPromStatus(force = false) {
  const el = document.getElementById("prom-status");
  if (!el) return;
  let s;
  try {
    const url = force ? "/obs/prometheus/status?_=" + Date.now() : "/obs/prometheus/status";
    s = await api(url);
  } catch (e) {
    el.innerHTML = `<p class="policy-error">No se pudo obtener el estado del exporter. ¿Conectaste AK/SK?</p>`;
    return;
  }
  const up = s.up ? "ok" : "bad";
  const upLabel = s.up ? "UP" : "DOWN";
  const cached = s.cached ? "· cache" : "· live";
  const age = s.age_sec != null ? `${s.age_sec}s` : "—";
  const err = s.error ? `<div class="prom-err">${esc(s.error)}</div>` : "";
  el.innerHTML = `
    <div class="prom-stat-row">
      <span class="prom-stat-up prom-stat-${up}">${upLabel}</span>
      <span class="prom-stat-label">exporter</span>
    </div>
    <div class="prom-stat-grid">
      <div><span class="prom-k">Recursos</span><span class="prom-v">${s.resource_count ?? 0}</span></div>
      <div><span class="prom-k">Series</span><span class="prom-v">${s.metric_count ?? 0}</span></div>
      <div><span class="prom-k">Scrape</span><span class="prom-v">${s.duration_ms ?? "—"} ms</span></div>
      <div><span class="prom-k">Cache TTL</span><span class="prom-v">${s.ttl_sec ?? "—"}s</span></div>
      <div><span class="prom-k">Edad</span><span class="prom-v">${age}</span></div>
      <div><span class="prom-k">Modo</span><span class="prom-v">${cached}</span></div>
    </div>
    ${err}
  `;
}

async function loadPromRaw() {
  const el = document.getElementById("prom-raw");
  if (!el) return;
  try {
    // Endpoint público (sin JWT) — fetch crudo con auth por las dudas.
    const resp = await fetch("/api/obs/prometheus", { headers: authHeaders() });
    if (!resp.ok) { el.textContent = `HTTP ${resp.status}`; return; }
    const text = await resp.text();
    // Mostrar las primeras 60 líneas para no llenar el DOM.
    const lines = text.split("\n").slice(0, 60);
    el.textContent = lines.join("\n") + (text.split("\n").length > 60 ? "\n…" : "");
  } catch (e) {
    el.textContent = "Error al fetchar /api/obs/prometheus";
  }
}

async function loadPromConfig() {
  const el = document.getElementById("prom-config");
  if (!el) return;
  el.innerHTML = `
    <div class="prom-cfg-row"><span class="prom-k">Scrape target</span><code>/api/obs/prometheus</code></div>
    <div class="prom-cfg-row"><span class="prom-k">Intervalo</span><span class="prom-v">30s</span></div>
    <div class="prom-cfg-row"><span class="prom-k">Prometheus</span><code>http://&lt;host&gt;:9090</code></div>
    <div class="prom-cfg-row"><span class="prom-k">Grafana</span><code>/grafana</code> (proxy mismo origen)</div>
    <div class="prom-cfg-row"><span class="prom-k">Dashboard</span><code>huawei-overview</code></div>
    <div class="prom-cfg-row"><span class="prom-k">Alertas</span><span class="prom-v">CPU&gt;80% · Mem&gt;90% · exporter down</span></div>
  `;
}

function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
