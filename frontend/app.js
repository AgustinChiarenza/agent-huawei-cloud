// =========================================================================
// Huawei IaC Studio — entry point.
// Cablea módulos, gatea el login de AK/SK y los handlers. Sin onclick inline.
// =========================================================================
import { loadAgents, selectAgent } from "./js/agents.js";
import { loadConversations, openConversation } from "./js/conversations.js";
import { loadMCPStatus } from "./js/mcp.js";
import { sendMessage } from "./js/chat.js";
import { toggleRecording } from "./js/voice.js";
import { handleFileSelect, clearFileAttachment } from "./js/files.js";
import { restoreDraft } from "./js/draft.js";
import { editTfFile, downloadTfFile } from "./js/terraform.js";
import { checkAuthStatus, showLogin, hideLogin, rehydrate, updateCredBadge, logout } from "./js/auth.js";
import { initObs, showObsView, hideObsView } from "./js/obs.js";
import { initInsights, showInsightsView, hideInsightsView } from "./js/insights.js";
import { showSolutionView, hideSolutionView } from "./js/solution.js";
import { state } from "./js/state.js";

// --- Init ---
document.addEventListener("DOMContentLoaded", async () => {
  // Login OBLIGATORIO en cada entrada: siempre pedimos AK/SK, sin auto-login
  // del .env ni rehidratación de sessionStorage. Sólo booteamos la app tras
  // un login exitoso (evento 'iac:login' disparado por auth.js).
  await checkAuthStatus();
  showLogin();
});

// Tras un login exitoso, arrancamos la app.
window.addEventListener("iac:login", () => bootApp());

/** Arranca la app una vez logueado. */
function bootApp() {
  hideLogin();
  updateCredBadge(state.credentials);

  loadAgents();
  loadConversations();
  loadMCPStatus();
  setInterval(loadMCPStatus, 30000);

  const input = document.getElementById("user-input");
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });
  input.addEventListener("focus", restoreDraft);

  document.getElementById("send-btn").addEventListener("click", () => sendMessage());
  document.getElementById("mic-btn").addEventListener("click", toggleRecording);
  document.getElementById("attach-btn").addEventListener("click", () => {
    document.getElementById("file-input").click();
  });
  document.getElementById("file-input").addEventListener("change", (e) => handleFileSelect(e.target));
  document.getElementById("file-remove").addEventListener("click", clearFileAttachment);

  // Delegación para botones dinámicos de tarjetas TF.
  document.getElementById("messages").addEventListener("click", (e) => {
    const editBtn = e.target.closest("[data-tf-edit]");
    if (editBtn) { editTfFile(editBtn.dataset.tfEdit); return; }
    const dlBtn = e.target.closest("[data-tf-download]");
    if (dlBtn) { downloadTfFile(dlBtn.dataset.tfDownload); }
  });

  // Badge de credenciales → click vuelve a mostrar el login (reingresar).
  const credBadge = document.getElementById("cred-badge");
  if (credBadge) credBadge.addEventListener("click", () => showLogin());

  // Toggle de vista IaC / Observabilidad / Solución / Insights (nav del sidebar).
  initObs();
  initInsights();
  const viewBtns = document.querySelectorAll(".nav-btn[data-view]");
  viewBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      viewBtns.forEach((b) => b.classList.toggle("active", b === btn));
      const v = btn.dataset.view;
      if (v === "obs") { hideSolutionView(); hideInsightsView(); showObsView(); }
      else if (v === "solution") { hideObsView(); hideInsightsView(); showSolutionView(); }
      else if (v === "insights") { hideObsView(); hideSolutionView(); document.querySelector(".chat-area").style.display = "none"; showInsightsView(); }
      else { hideObsView(); hideSolutionView(); hideInsightsView(); document.querySelector(".chat-area").style.display = ""; }
    });
  });

  // Colapsar/expandir sidebar a riel de iconos.
  const appEl = document.querySelector(".app");
  document.getElementById("sidebar-collapse").addEventListener("click", () => {
    appEl.classList.toggle("sidebar-collapsed");
  });
  // Mobile: toggle off-canvas.
  document.getElementById("sidebar-toggle").addEventListener("click", () => {
    appEl.classList.toggle("sidebar-open");
  });

  // Theme toggle (dark ↔ light) — persiste en localStorage.
  document.getElementById("theme-toggle").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try { localStorage.setItem("hiacs-theme", next); } catch (e) {}
  });

  // Nuevo chat: resetea al welcome del agente actual.
  document.getElementById("new-conv").addEventListener("click", () => {
    if (state.selectedAgentId) selectAgent(state.selectedAgentId);
  });
}
