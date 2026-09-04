import { state } from "./state.js";
import { api } from "./api.js";
import { esc } from "./dom.js";
import { clearDraft } from "./draft.js";
import { clearFileAttachment } from "./files.js";
import { hideTfActionBar } from "./terraform.js";
import { tfMark } from "./icons.js";

/**
 * Metadatos visuales del único agente (Cloud Copilot).
 * Se muestra como "Cloud Copilot" bajo la marca Huawei Cloud Copilot.
 */
export function agentMeta(a) {
  return { icon: tfMark(18), label: a.name, accent: "terrabot", tag: "IaC · FinOps · Ops · Insights" };
}

export async function loadAgents() {
  try {
    state.agents = await api("/agents");
  } catch (err) {
    console.error("Failed to load agents:", err);
    return;
  }
  const container = document.getElementById("agent-list");
  container.innerHTML = "";
  state.agents.forEach((a) => {
    const meta = agentMeta(a);
    const card = document.createElement("div");
    card.className = `agent-card accent-${meta.accent}`;
    card.dataset.id = a.id;
    card.innerHTML = `
      <div class="agent-card-top">
        <span class="agent-icon">${meta.icon}</span>
        <span class="name">${esc(meta.label)}</span>
      </div>
      <div class="agent-tag">${esc(meta.tag)}</div>
      <div class="desc">${esc(a.description || "")}</div>
    `;
    card.onclick = () => selectAgent(a.id);
    container.appendChild(card);
  });
  if (!state.selectedAgentId && state.agents.length > 0) {
    selectAgent(state.agents[0].id);
  }
}

export function selectAgent(id) {
  state.selectedAgentId = id;
  state.currentConversationId = null;
  const agent = state.agents.find((a) => a.id === id);
  const meta = agent ? agentMeta(agent) : null;
  const headerEl = document.getElementById("current-agent-name");
  if (agent && meta) {
    headerEl.innerHTML = `<span class="agent-icon small">${meta.icon}</span> ${esc(meta.label)}`;
  } else {
    headerEl.textContent = agent ? agent.name : "";
  }
  document.querySelectorAll(".agent-card").forEach((c) => {
    c.classList.toggle("active", Number(c.dataset.id) === id);
  });
  document.querySelectorAll(".conv-item").forEach((c) => c.classList.remove("active"));
  const messages = document.getElementById("messages");
  messages.innerHTML = "";
  clearDraft();
  clearFileAttachment();
  state.tfFiles = {};
  state.tfConversationId = null;
  hideTfActionBar();

  if (agent && meta) renderWelcome(agent, meta);
}

/** Catálogo de ejemplos de ejecución (compartido con la página Solución). */
export const EXAMPLES = [
  { icon: "billing", title: "Gasto del mes", prompt: "¿Cuánto gasté en 2025-12?" },
  { icon: "list", title: "Listar ECS", prompt: "Listar las ECS de la-south-2" },
  { icon: "registry", title: "Versión del provider", prompt: "Última versión del provider huaweicloud" },
  { icon: "ecs", title: "ECS con VPC", prompt: "Creá una ECS c5.large con VPC y security group en la-south-2" },
  { icon: "obs", title: "OBS bucket privado", prompt: "Diseñá un OBS bucket privado con versionado" },
  { icon: "rds", title: "RDS PostgreSQL", prompt: "Creá una RDS PostgreSQL con HA y backup automático" },
];

/** Carga un ejemplo en el input del composer. */
export function loadExample(prompt) {
  const input = document.getElementById("user-input");
  input.value = prompt;
  input.focus();
}

/** Empty state minimal: hero + apartado de ejemplos de ejecución. */
function renderWelcome(agent, meta) {
  const container = document.getElementById("messages");
  const wrap = document.createElement("div");
  wrap.className = `empty-state accent-${meta.accent}`;
  wrap.innerHTML = `
    <div class="empty-hero">
      <span class="empty-mark">${tfMark(28)}</span>
      <h1>Conversá con tu cuenta de Huawei Cloud.</h1>
      <p class="empty-sub">El copilot ya está mirando tu cuenta: genera infra
        (<span class="empty-pipe">init → validate → plan → apply</span> con auto-curación), consulta facturación BSS,
        lista recursos live y te alerta antes de que pierdas plata. Escribí abajo o tocá un atajo.</p>
    </div>
    <div class="example-section">
      <div class="example-label">Probá un comando</div>
      <div class="example-grid"></div>
    </div>
  `;
  container.appendChild(wrap);
  const grid = wrap.querySelector(".example-grid");
  EXAMPLES.forEach((ex) => {
    const b = document.createElement("button");
    b.className = "example-card";
    b.dataset.example = ex.prompt;
    b.innerHTML = `<span class="example-ico">${exampleIcon(ex.icon)}</span>
      <span class="example-title">${esc(ex.title)}</span>
      <span class="example-prompt">${esc(ex.prompt)}</span>`;
    b.onclick = () => loadExample(ex.prompt);
    grid.appendChild(b);
  });
}

/** Icono corto por tipo de ejemplo. */
function exampleIcon(kind) {
  const k = {
    ecs: '<rect x="3" y="4" width="18" height="6" rx="1.5"/><rect x="3" y="13" width="18" height="6" rx="1.5"/><circle cx="7" cy="7" r="0.8" fill="currentColor" stroke="none"/><circle cx="7" cy="16" r="0.8" fill="currentColor" stroke="none"/>',
    obs: '<path d="M4 7l8-4 8 4-8 4-8-4z"/><path d="M4 12l8 4 8-4"/><path d="M4 17l8 4 8-4" opacity="0.5"/>',
    elb: '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M5.6 18.4l2.1-2.1M16.3 7.7l2.1-2.1"/>',
    rds: '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
    cce: '<rect x="3" y="3" width="8" height="8" rx="1.5"/><rect x="13" y="3" width="8" height="8" rx="1.5"/><rect x="3" y="13" width="8" height="8" rx="1.5"/><rect x="13" y="13" width="8" height="8" rx="1.5"/>',
    vpc: '<path d="M3 6h18M3 12h18M3 18h18" opacity="0.4"/><rect x="5" y="3" width="6" height="18" rx="1"/><rect x="13" y="3" width="6" height="18" rx="1"/>',
    billing: '<circle cx="12" cy="12" r="9"/><path d="M15 8.5c-.5-1-1.5-1.5-3-1.5-1.8 0-3 .9-3 2.2 0 2.8 6 1.4 6 4.2 0 1.3-1.2 2.2-3 2.2-1.5 0-2.5-.5-3-1.5"/><path d="M12 6v12"/>',
    list: '<path d="M8 6h13M8 12h13M8 18h13"/><circle cx="4" cy="6" r="1" fill="currentColor" stroke="none"/><circle cx="4" cy="12" r="1" fill="currentColor" stroke="none"/><circle cx="4" cy="18" r="1" fill="currentColor" stroke="none"/>',
    registry: '<path d="M21 8l-9-5-9 5 9 5 9-5z"/><path d="M3 8v8l9 5 9-5V8"/><path d="M12 13v8"/>',
  };
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${k[kind] || k.ecs}</svg>`;
}
