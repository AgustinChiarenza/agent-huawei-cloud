import { state } from "./state.js";

export function saveDraft(text) {
  if (!text) { localStorage.removeItem("chat_draft"); return; }
  localStorage.setItem("chat_draft", JSON.stringify({
    text,
    agentId: state.selectedAgentId,
    conversationId: state.currentConversationId,
    ts: Date.now(),
  }));
}

export function restoreDraft() {
  try {
    const raw = localStorage.getItem("chat_draft");
    if (!raw) return;
    const draft = JSON.parse(raw);
    if (draft.agentId === state.selectedAgentId &&
        draft.conversationId === state.currentConversationId &&
        Date.now() - draft.ts < 300_000) {
      const input = document.getElementById("user-input");
      if (!input.value && draft.text) input.value = draft.text;
    }
  } catch { /* ignore */ }
}

export function clearDraft() {
  localStorage.removeItem("chat_draft");
}
