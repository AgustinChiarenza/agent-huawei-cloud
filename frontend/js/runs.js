// =========================================================================
// Runs dropdown — compact recent-runs selector in the chat topbar.
//
// Replaces the old full-page Runs view. The dropdown shows recent agent runs
// with live status, step count and duration. Clicking a run expands its steps
// inline. Running runs auto-refresh while the panel is open.
// =========================================================================
import { api } from "./api.js";
import { esc } from "./dom.js";

let wired = false;
let poll = null;

export function initRunsDropdown() {
  if (wired) return;
  wired = true;

  const btn = document.getElementById("runs-dropdown-btn");
  const panel = document.getElementById("runs-dropdown-panel");
  if (!btn || !panel) return;

  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    const isOpen = !panel.hidden;
    panel.hidden = isOpen;
    btn.classList.toggle("open", !isOpen);
    if (!isOpen) {
      loadRuns();
      // Auto-refresh while panel is open and there are running tasks.
      if (poll) clearInterval(poll);
      poll = setInterval(async () => {
        if (panel.hidden) { clearInterval(poll); poll = null; return; }
        const hayVivas = panel.querySelector('[data-status="running"]');
        if (hayVivas) loadRuns();
      }, 4000);
    } else {
      if (poll) { clearInterval(poll); poll = null; }
    }
  });

  // Close on outside click.
  document.addEventListener("click", (e) => {
    if (panel.hidden) return;
    if (!e.target.closest("#runs-dropdown")) {
      panel.hidden = true;
      btn.classList.remove("open");
      if (poll) { clearInterval(poll); poll = null; }
    }
  });

  // Delegate run row clicks (expand/collapse steps).
  panel.addEventListener("click", (e) => {
    const fila = e.target.closest("[data-run]");
    if (!fila) return;
    const detalle = fila.querySelector(".run-steps");
    if (detalle) detalle.hidden = !detalle.hidden;
  });
}

async function loadRuns() {
  const panel = document.getElementById("runs-dropdown-panel");
  if (!panel) return;
  try {
    const { runs = [] } = await api("/agent/runs?limit=20");
    if (!runs.length) {
      panel.innerHTML = `<div class="runs-dropdown-empty">No runs yet. Ask the copilot something.</div>`;
      return;
    }
    panel.innerHTML = runs.map(runRowHtml).join("");
  } catch {
    panel.innerHTML = `<div class="runs-dropdown-empty">Could not load runs.</div>`;
  }
}

function duracion(r) {
  if (!r.created_at) return "";
  const fin = r.finished_at ? new Date(r.finished_at) : new Date();
  const seg = Math.max(0, (fin - new Date(r.created_at)) / 1000);
  return seg < 60 ? `${seg.toFixed(0)}s` : `${Math.floor(seg / 60)}m ${Math.round(seg % 60)}s`;
}

const ETIQUETA = {
  consultar_finops: "billing",
  consultar_inventario: "inventory",
};

function runRowHtml(r) {
  const pasos = r.steps || [];
  const fallados = pasos.filter((p) => !p.ok).length;
  const tools = pasos.map((p) => ETIQUETA[p.tool] || p.tool);
  const unicos = [...new Set(tools)].slice(0, 3).join(", ");

  return `
    <div class="run-row" data-run="${r.id}" data-status="${esc(r.status)}">
      <div class="run-head">
        <span class="run-status run-${esc(r.status)}">${esc(r.status)}</span>
        <span class="run-goal">${esc((r.goal || "").slice(0, 70))}</span>
        <span class="run-nums">
          <span title="steps">${pasos.length}</span>
          <span title="duration">${duracion(r)}</span>
          ${fallados ? `<span class="run-fallados" title="failed steps">${fallados} err</span>` : ""}
        </span>
      </div>
      <div class="run-tools">${esc(unicos || "no tools")}</div>
      <div class="run-steps" hidden>
        ${pasos.map((p) => `
          <div class="run-step ${p.ok ? "" : "run-step-err"}">
            <span class="run-step-tool">${esc(ETIQUETA[p.tool] || p.tool)}</span>
            <span class="run-step-ms">${(p.ms / 1000).toFixed(1)}s</span>
            <span class="run-step-out">${esc((p.resultado || "").slice(0, 120))}</span>
          </div>`).join("")}
        ${r.result ? `<div class="run-result">${esc(r.result.slice(0, 400))}</div>` : ""}
        ${r.error ? `<div class="run-error">${esc(r.error)}</div>` : ""}
      </div>
    </div>`;
}
