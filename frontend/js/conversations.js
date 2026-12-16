import { state } from "./state.js";
import { api } from "./api.js";
import { esc, scrollToBottom } from "./dom.js";
import { appendMessage } from "./render.js";
import { appendApiApprovalCard } from "./approvals.js?v=3";
import { hideTfActionBar } from "./terraform.js";
import { agentMeta } from "./agents.js";

function dayLabel(ts) {
  if (!ts) return "Conversaciones";
  const d = new Date(ts);
  if (isNaN(d)) return "Conversaciones";
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const that = new Date(d); that.setHours(0, 0, 0, 0);
  const diff = Math.round((today - that) / 86400000);
  if (diff === 0) return "Hoy";
  if (diff === 1) return "Ayer";
  return that.toLocaleDateString("es", { day: "numeric", month: "short" });
}

export async function loadConversations() {
  try {
    state.conversations = await api("/conversations");
  } catch { return; }
  const container = document.getElementById("conversation-list");
  container.innerHTML = "";
  // Agrupar por fecha (Hoy / Ayer / fecha) preservando orden.
  const groups = new Map();
  for (const c of state.conversations) {
    const label = dayLabel(c.updated_at || c.created_at);
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(c);
  }
  for (const [label, items] of groups) {
    const group = document.createElement("div");
    group.className = "conv-group";
    const gl = document.createElement("div");
    gl.className = "conv-group-label";
    gl.textContent = label;
    group.appendChild(gl);
    for (const c of items) {
      const item = document.createElement("div");
      item.className = "conv-item";
      item.dataset.id = c.id;
      item.textContent = c.title || `Conv #${c.id}`;
      item.onclick = () => openConversation(c.id);
      group.appendChild(item);
    }
    container.appendChild(group);
  }
}

export async function openConversation(id) {
  let conv;
  try {
    conv = await api(`/conversations/${id}`);
  } catch (err) {
    appendMessage("error", `No se pudo cargar la conversacion: ${err.message}`);
    return;
  }
  state.currentConversationId = id;
  const agent = state.agents.find((a) => a.id === conv.agent_id);
  if (agent) {
    state.selectedAgentId = agent.id;
    const meta = agentMeta(agent);
    const headerEl = document.getElementById("current-agent-name");
    headerEl.innerHTML = `<span class="agent-icon small">${meta.icon}</span> ${esc(meta.label)}`;
    document.querySelectorAll(".agent-card").forEach((c) => {
      c.classList.toggle("active", Number(c.dataset.id) === agent.id);
    });
  }
  document.querySelectorAll(".conv-item").forEach((c) => {
    const isActive = Number(c.dataset.id) === id;
    c.classList.toggle("active", isActive);
    if (isActive) c.setAttribute("aria-current", "true");
    else c.removeAttribute("aria-current");
  });
  const container = document.getElementById("messages");
  container.innerHTML = "";
  state.tfFiles = {};
  state.tfConversationId = id;
  hideTfActionBar();
  conv.messages.forEach((m) => {
    // El turno que dejó algo para aprobar se muestra como en vivo: sólo la
    // tarjeta (con su estado actual), sin la línea "Pendiente de aprobación".
    if (m.approvals && m.approvals.length) {
      m.approvals.forEach((a) => appendApiApprovalCard(a));
      return;
    }
    appendMessage(m.role, m.content, { tools: m.tools || [], quotes: m.quotes || [] });
  });
  scrollToBottom();
}
