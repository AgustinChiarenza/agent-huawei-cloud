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

  // Command bar chips (región · project) + composer meta (char count + context).
  renderCmdChips();
  initComposerMeta(input);

  // Delegación para botones dinámicos de tarjetas TF.
  document.getElementById("messages").addEventListener("click", (e) => {
    const editBtn = e.target.closest("[data-tf-edit]");
    if (editBtn) { editTfFile(editBtn.dataset.tfEdit); return; }
    const dlBtn = e.target.closest("[data-tf-download]");
    if (dlBtn) { downloadTfFile(dlBtn.dataset.tfDownload); return; }
    // Tabs de archivos TF (>3 archivos): activar panel correspondiente.
    const tab = e.target.closest("[data-tf-tab]");
    if (tab) {
      const name = tab.dataset.tfTab;
      const wrap = tab.closest(".tf-file-tabbed");
      if (!wrap) return;
      wrap.querySelectorAll(".tf-file-tab").forEach((t) =>
        t.classList.toggle("active", t.dataset.tfTab === name));
      wrap.querySelectorAll(".tf-file-panel").forEach((p) =>
        p.classList.toggle("active", p.dataset.tfPanel === name));
    }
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

// --- Command bar chips: región · project (contexto de la sesión cloud) ---
function renderCmdChips() {
  const box = document.getElementById("cmd-chips");
  if (!box) return;
  const chips = [];
  if (state.cloud.region) {
    chips.push(`<span class="cmd-chip">región<span class="cmd-chip-val">${esc(state.cloud.region)}</span></span>`);
  }
  if (state.cloud.projectId) {
    chips.push(`<span class="cmd-chip">project<span class="cmd-chip-val">${esc(state.cloud.projectId)}</span></span>`);
  }
  box.innerHTML = chips.join("");
}

// --- Composer meta: char count (warn cerca del límite) + context chip ---
const CHAR_WARN = 1000; // umbral de aviso para prompts largos.
function initComposerMeta(input) {
  const countEl = document.getElementById("char-count");
  const ctxEl = document.getElementById("context-chip");
  const update = () => {
    const n = input.value.length;
    if (countEl) {
      countEl.textContent = String(n);
      countEl.classList.toggle("warn", n >= CHAR_WARN);
    }
    if (ctxEl) {
      // Contexto: archivo adjunto si lo hay, si no agente seleccionado.
      const file = state.attachedFileName;
      const agent = state.agents.find((a) => a.id === state.selectedAgentId);
      const label = file ? `📎 ${file}` : (agent ? `agente: ${agent.name || agent.id}` : "");
      ctxEl.textContent = label;
      ctxEl.style.display = label ? "" : "none";
    }
  };
  input.addEventListener("input", update);
  // Repintar cuando cambia el adjunto o el agente (eventos de la app).
  document.getElementById("file-input").addEventListener("change", update);
  document.getElementById("file-remove").addEventListener("click", update);
  window.addEventListener("iac:login", renderCmdChips);
  update();
}

// esc local (app.js no importa dom.esc para no agregar dependencia innecesaria).
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
