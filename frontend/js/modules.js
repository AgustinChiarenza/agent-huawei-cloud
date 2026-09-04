// =========================================================================
// Vista Módulos — registry local de módulos Terraform reutilizables.
// Lista módulos + variables editables + instanciar (init→validate→plan).
// =========================================================================
import { api } from "./api.js";

let modulesLoaded = false;
let modulesData = [];

function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }

export function initModules() {
  const btn = document.getElementById("modules-instantiate");
  if (btn && !btn.dataset.wired) {
    btn.dataset.wired = "1";
    btn.addEventListener("click", instantiateFromForm);
  }
}

export async function showModulesView() {
  document.querySelector(".chat-area").style.display = "none";
  document.getElementById("modules-view").style.display = "flex";
  await loadModules();
}

export function hideModulesView() {
  document.getElementById("modules-view").style.display = "none";
  document.querySelector(".chat-area").style.display = "";
}

async function loadModules() {
  const box = document.getElementById("modules-list");
  if (!box) return;
  box.innerHTML = `<p class="muted">Cargando módulos…</p>`;
  try {
    const res = await api("/tf/modules");
    modulesData = res.modules || [];
    modulesLoaded = true;
    renderModules(modulesData);
  } catch (err) {
    box.innerHTML = `<p class="muted">Error: ${esc(err.message)}</p>`;
  }
}

function renderModules(mods) {
  const box = document.getElementById("modules-list");
  if (!mods.length) {
    box.innerHTML = `<p class="muted">Sin módulos en el registry.</p>`;
    return;
  }
  box.innerHTML = `<div class="modules-grid">${mods.map(moduleCardHtml).join("")}</div>`;
  box.querySelectorAll("[data-module-instantiate]").forEach((btn) => {
    btn.addEventListener("click", () => openInstantiateForm(btn.dataset.name));
  });
}

function moduleCardHtml(m) {
  const vars = (m.variables || [])
    .filter((v) => !["region", "access_key", "secret_key"].includes(v.name))
    .map((v) => `<li><code>${esc(v.name)}</code> <span class="muted">${esc(v.type)}</span>${v.default != null ? ` <span class="muted">(default: ${esc(JSON.stringify(v.default))})</span>` : ""}${v.sensitive ? ' 🔒' : ""}</li>`)
    .join("");
  return `<div class="module-card">
    <div class="module-card-head">
      <h3>${esc(m.name)}</h3>
      <button class="view-btn" data-module-instantiate data-name="${esc(m.name)}">Instanciar</button>
    </div>
    <p class="module-desc">${esc(m.description)}</p>
    <ul class="module-vars">${vars}</ul>
  </div>`;
}

function openInstantiateForm(modName) {
  const mod = modulesData.find((m) => m.name === modName);
  if (!mod) return;
  const panel = document.getElementById("modules-instantiate-panel");
  const form = document.getElementById("modules-instantiate-form");
  const title = document.getElementById("modules-instantiate-title");
  title.textContent = `Instanciar ${modName}`;
  const vars = (mod.variables || []).filter((v) => !["region", "access_key", "secret_key"].includes(v.name));
  form.innerHTML = vars.map((v) => `
    <label class="module-var-input">
      <span>${esc(v.name)}${v.sensitive ? ' 🔒' : ""} <em class="muted">${esc(v.type)}</em></span>
      <input type="${v.sensitive ? 'password' : 'text'}" name="${esc(v.name)}" placeholder="${v.default != null ? esc(JSON.stringify(v.default)) : ''}" data-var="${esc(v.name)}">
    </label>`).join("");
  form.dataset.module = modName;
  panel.style.display = "block";
}

async function instantiateFromForm() {
  const form = document.getElementById("modules-instantiate-form");
  const panel = document.getElementById("modules-instantiate-panel");
  const out = document.getElementById("modules-instantiate-out");
  const modName = form.dataset.module;
  if (!modName) return;
  const params = {};
  form.querySelectorAll("input[data-var]").forEach((inp) => {
    const val = inp.value.trim();
    if (val) params[inp.dataset.var] = val;
  });
  out.innerHTML = `<p class="muted">Instanciando <b>${esc(modName)}</b> (init → validate → plan)…</p>`;
  try {
    const res = await api(`/tf/modules/${encodeURIComponent(modName)}/instantiate`, {
      method: "POST",
      body: JSON.stringify({ params }),
      timeoutMs: Infinity,
    });
    if (res.ok) {
      out.innerHTML = `<div class="module-ok">✅ Módulo <b>${esc(modName)}</b> instanciado.</div>
        <pre class="module-plan">${esc(res.plan?.stdout || "(plan sin output)")}</pre>`;
    } else {
      out.innerHTML = `<div class="module-error">❌ Falló la instanciación.</div>
        <pre class="module-plan">${esc(res.plan?.stderr || res.validate?.stderr || res.init?.stderr || res.error || "desconocido")}</pre>`;
    }
  } catch (err) {
    out.innerHTML = `<div class="module-error">❌ ${esc(err.message)}</div>`;
  }
}
