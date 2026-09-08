// =========================================================================
// Panel de aprobación de cambios de infraestructura.
//
// En modo "plan", /api/tf/run no ejecuta apply ni destroy: devuelve 202 con una
// propuesta. Acá se muestra qué se va a crear, modificar y destruir, cuánto
// cambia el costo mensual y si hay guardrails en rojo — para poder decidir sin
// leer HCL. Aprobar dispara el mismo gate que usan las acciones FinOps.
// =========================================================================
import { authHeaders } from "./api.js";
import { esc } from "./dom.js";

/** Pide el comando. Devuelve qué pasó, en vez de tirar excepción por 202/403. */
export async function pedirComandoTf(conversationId, command) {
  const res = await fetch("/api/tf/run", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ conversation_id: conversationId, command }),
  });

  let cuerpo = null;
  try { cuerpo = await res.json(); } catch { /* sin cuerpo */ }

  if (res.status === 202) return { tipo: "aprobacion", detalle: cuerpo?.detail || {} };
  if (res.status === 403) return { tipo: "denegado", detalle: cuerpo?.detail || {} };
  if (!res.ok) return { tipo: "error", mensaje: `HTTP ${res.status}` };
  return { tipo: "ok", resultado: cuerpo };
}

/** Trae la propuesta con su resumen (cambios, costo, guardrails). */
async function traerPropuesta(actionId) {
  const res = await fetch("/api/actions?status=pending", { headers: authHeaders() });
  if (!res.ok) return null;
  const { actions = [] } = await res.json();
  return actions.find((a) => a.id === actionId) || null;
}

function filaCambios(cambios) {
  if (!cambios) return "";
  const partes = [
    { n: cambios.crea, etiqueta: "crea", clase: "aprob-crea" },
    { n: cambios.destruye, etiqueta: "destruye", clase: "aprob-destruye" },
  ].filter((p) => Number(p.n) > 0);
  if (!partes.length) return `<div class="aprob-cambios aprob-vacio">El plan no reporta cambios.</div>`;
  return `<div class="aprob-cambios">${partes
    .map((p) => `<span class="${p.clase}"><b>${p.n}</b> ${p.etiqueta}</span>`)
    .join("")}</div>`;
}

function filaCosto(costo) {
  if (!costo || costo.error) return "";
  const delta = Number(costo.monthly_delta ?? costo.delta ?? 0);
  if (!delta) return `<div class="aprob-costo">Sin cambio de costo estimado.</div>`;
  const signo = delta > 0 ? "+" : "";
  const clase = delta > 0 ? "aprob-costo-sube" : "aprob-costo-baja";
  return `<div class="aprob-costo ${clase}">Costo mensual estimado: <b>${signo}${delta.toFixed(2)} USD</b></div>`;
}

function filaGuardrails(gr) {
  if (!gr) return "";
  if (gr.error) return `<div class="aprob-gr aprob-gr-warn">No se pudieron evaluar los guardrails: ${esc(gr.error)}</div>`;
  const violaciones = gr.violations || [];
  if (gr.allowed && !violaciones.length) return `<div class="aprob-gr aprob-gr-ok">Guardrails: sin violaciones.</div>`;
  return `<div class="aprob-gr aprob-gr-bad">
      <div>Guardrails: ${violaciones.length} violación(es)</div>
      <ul>${violaciones.slice(0, 5).map((v) => `<li>${esc(v.message || v.rule || String(v))}</li>`).join("")}</ul>
    </div>`;
}

/** Dibuja el panel y resuelve cuando el usuario decide. */
export function mostrarPanelAprobacion(contenedor, propuesta, detalle) {
  const params = propuesta?.params || {};
  const comando = params.comando || detalle.message || "apply";
  const panel = document.createElement("div");
  panel.className = "aprob-panel";
  panel.innerHTML = `
    <div class="aprob-head">Requiere tu aprobación</div>
    <p class="aprob-sub">
      <code>terraform ${esc(comando)}</code> muta infraestructura real y esta
      conversación está en modo <b>plan</b>.
    </p>
    ${filaCambios(params.cambios)}
    ${filaCosto(params.costo)}
    ${filaGuardrails(params.guardrails)}
    <div class="aprob-acciones">
      <button class="tf-btn tf-btn-apply" data-aprob="si">Aprobar y aplicar</button>
      <button class="tf-btn" data-aprob="no">Rechazar</button>
    </div>
    <div class="aprob-estado" aria-live="polite"></div>
  `;
  contenedor.appendChild(panel);

  const estado = panel.querySelector(".aprob-estado");
  const botones = panel.querySelectorAll("[data-aprob]");

  return new Promise((resolve) => {
    botones.forEach((b) => {
      b.addEventListener("click", async () => {
        botones.forEach((x) => { x.disabled = true; });
        const aprueba = b.dataset.aprob === "si";
        const id = propuesta?.id ?? detalle.action_id;
        try {
          if (!aprueba) {
            await fetch(`/api/actions/${id}/reject`, { method: "POST", headers: authHeaders() });
            estado.textContent = "Rechazado. No se tocó nada.";
            return resolve({ aplicado: false });
          }
          estado.textContent = "Aprobando…";
          await fetch(`/api/actions/${id}/approve`, { method: "POST", headers: authHeaders() });
          estado.textContent = "Aplicando… (puede tardar varios minutos)";
          const res = await fetch(`/api/actions/${id}/apply`, { method: "POST", headers: authHeaders() });
          const data = await res.json().catch(() => null);
          if (!res.ok) {
            // El motivo real lo sabe el server: sin credenciales Huawei da 424,
            // sin permisos 403. Repetirlo tal cual sirve más que "revisá el detalle".
            const motivo = typeof data?.detail === "string"
              ? data.detail
              : data?.detail?.message || `HTTP ${res.status}`;
            estado.textContent = `No se aplicó: ${motivo}`;
            return resolve({ aplicado: false, motivo });
          }
          const ok = data?.result?.ok;
          const motivo = data?.result?.error || (data?.result?.stderr || "").slice(-300);
          estado.textContent = ok ? "Aplicado." : `No se aplicó: ${motivo || "el plan falló"}`;
          resolve({ aplicado: !!ok, resultado: data?.result });
        } catch (err) {
          estado.textContent = `Error: ${esc(err.message)}`;
          resolve({ aplicado: false });
        }
      });
    });
  });
}

/** Flujo completo para apply/destroy: pide, y si hace falta, muestra el panel. */
export async function ejecutarConAprobacion(contenedor, conversationId, command) {
  const r = await pedirComandoTf(conversationId, command);

  if (r.tipo === "denegado") {
    const aviso = document.createElement("div");
    aviso.className = "aprob-denegado";
    aviso.textContent = r.detalle.message || "La conversación no permite esta operación.";
    contenedor.appendChild(aviso);
    return null;
  }
  if (r.tipo === "aprobacion") {
    const propuesta = await traerPropuesta(r.detalle.action_id);
    return mostrarPanelAprobacion(contenedor, propuesta, r.detalle);
  }
  if (r.tipo === "error") {
    const aviso = document.createElement("div");
    aviso.className = "aprob-denegado";
    aviso.textContent = r.mensaje;
    contenedor.appendChild(aviso);
    return null;
  }
  return r.resultado;
}
