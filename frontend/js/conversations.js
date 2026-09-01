import { state } from "./state.js";
import { api } from "./api.js";
import { esc, scrollToBottom } from "./dom.js";
import { appendMessage } from "./render.js";
import { hideTfActionBar } from "./terraform.js";
import { agentMeta } from "./agents.js";

export async function loadConversations() {
  try {
    state.conversations = await api("/conversations");
  } catch { return; }
  const container = document.getElementById("conversation-list");
  container.innerHTML = "";
  state.conversations.forEach((c) => {
    const item = document.createElement("div");
    item.className = "conv-item";
    item.dataset.id = c.id;
    item.textContent = c.title || `Conv #${c.id}`;
    item.onclick = () => openConversation(c.id);
    container.appendChild(item);
  });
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
    c.classList.toggle("active", Number(c.dataset.id) === id);
  });
  const container = document.getElementById("messages");
  container.innerHTML = "";
  state.tfFiles = {};
  state.tfConversationId = id;
  hideTfActionBar();
  conv.messages.forEach((m) => appendMessage(m.role, m.content));
  scrollToBottom();
}
