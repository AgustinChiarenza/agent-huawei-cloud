// =========================================================================
// Vista de corridas del agente.
//
// Hasta acá se veía la infraestructura pero no al agente: cuántos pasos dio,
// qué herramientas usó, cuánto tardó cada una y cuántos tokens costó. Eso es lo
// que hace falta para ajustarlo con datos — y para saber qué pasó cuando algo
// sale raro en producción.
//
// Un turno de chat y una corrida en background son lo mismo acá: las dos son
// corridas del agente.
// =========================================================================
import { api } from "./api.js";
import { esc } from "./dom.js";

let wired = false;
let poll = null;

export function initRuns() {
  if (wired) return;
  wired = true;
  const cont = document.getElementById("runs-list");
  if (!cont) return;
  cont.addEventListener("click", (e) => {
    const fila = e.target.closest("[data-run]");
    if (!fila) return;
    const detalle = fila.querySelector(".run-steps");
    if (detalle) detalle.hidden = !detalle.hidden;
  });
}

export async function showRunsView() {
  const v = document.getElementById("runs-view");
  if (!v) return;
  v.style.display = "";
  await cargar();
  // Una corrida en background avanza sola: refrescamos mientras haya alguna viva.
  if (poll) clearInterval(poll);
  poll = setInterval(async () => {
    const hayVivas = document.querySelector('[data-status="running"]');
    if (hayVivas) await cargar();
  }, 4000);
}

export function hideRunsView() {
  const v = document.getElementById("runs-view");
  if (v) v.style.display = "none";
  if (poll) { clearInterval(poll); poll = null; }
}

function duracion(r) {
  if (!r.created_at) return "";
  const fin = r.finished_at ? new Date(r.finished_at) : new Date();
  const seg = Math.max(0, (fin - new Date(r.created_at)) / 1000);
  return seg < 60 ? `${seg.toFixed(0)}s` : `${Math.floor(seg / 60)}m ${Math.round(seg % 60)}s`;
}

const ETIQUETA = {
  consultar_finops: "facturación",
  consultar_inventario: "inventario",
};

function filaHtml(r) {
  const pasos = r.steps || [];
  const fallados = pasos.filter((p) => !p.ok).length;
  const tools = pasos.map((p) => ETIQUETA[p.tool] || p.tool);
  const unicos = [...new Set(tools)].slice(0, 4).join(", ");

  return `
    <div class="run-row" data-run="${r.id}" data-status="${esc(r.status)}">
      <div class="run-head">
        <span class="run-status run-${esc(r.status)}">${esc(r.status)}</span>
        <span class="run-goal">${esc((r.goal || "").slice(0, 90))}</span>
        <span class="run-nums">
          <span title="pasos">${pasos.length} paso${pasos.length === 1 ? "" : "s"}</span>
          <span title="duración">${duracion(r)}</span>
          ${r.tokens ? `<span title="tokens">${r.tokens.toLocaleString("es")} tok</span>` : ""}
          ${fallados ? `<span class="run-fallados" title="pasos fallados">${fallados} con error</span>` : ""}
        </span>
      </div>
      <div class="run-tools">${esc(unicos || "sin herramientas")}</div>
      <div class="run-steps" hidden>
        ${pasos.map((p) => `
          <div class="run-step ${p.ok ? "" : "run-step-err"}">
            <span class="run-step-tool">${esc(ETIQUETA[p.tool] || p.tool)}</span>
            <span class="run-step-ms">${(p.ms / 1000).toFixed(1)}s</span>
            <span class="run-step-out">${esc((p.resultado || "").slice(0, 160))}</span>
          </div>`).join("")}
        ${r.result ? `<div class="run-result">${esc(r.result.slice(0, 600))}</div>` : ""}
        ${r.error ? `<div class="run-error">${esc(r.error)}</div>` : ""}
      </div>
    </div>`;
}

async function cargar() {
  const cont = document.getElementById("runs-list");
  if (!cont) return;
  try {
    const { runs = [] } = await api("/agent/runs?limit=40");
    if (!runs.length) {
      cont.innerHTML = `<p class="muted">Todavía no hay corridas. Preguntale algo al copilot sobre tu
        infraestructura, o largá una con <code>POST /api/agent/runs</code>.</p>`;
      return;
    }
    cont.innerHTML = runs.map(filaHtml).join("");
    const kpi = document.getElementById("runs-kpi");
    if (kpi) {
      const pasos = runs.reduce((n, r) => n + (r.steps || []).length, 0);
      const tokens = runs.reduce((n, r) => n + (r.tokens || 0), 0);
      kpi.textContent = `${runs.length} corridas · ${pasos} pasos · ${tokens.toLocaleString("es")} tokens`;
    }
  } catch (err) {
    cont.innerHTML = `<p class="muted">No se pudieron cargar las corridas: ${esc(err.message)}</p>`;
  }
}
