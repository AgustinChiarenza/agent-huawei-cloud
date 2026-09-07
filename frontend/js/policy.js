// =========================================================================
// Vista Política — Guardrails pre-apply + Drift detection (state vs live).
// =========================================================================
import { api } from "./api.js";
import { state } from "./state.js";
import { agentMeta } from "./agents.js";

function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }

// Extrae el mensaje humano de un error de la API (HTTP xxx: {"detail":"..."}).
function errMsg(e) {
  const m = String(e?.message || e || "");
  const j = m.match(/HTTP \d+: (.*)/s);
  if (j) {
    try { return JSON.parse(j[1]).detail || j[1]; } catch { return j[1].slice(0, 200); }
  }
  return m.slice(0, 200);
}

let guardrailsPolicies = null;

export function initPolicy() {
  const evalBtn = document.getElementById("guardrails-eval");
  if (evalBtn && !evalBtn.dataset.wired) {
    evalBtn.dataset.wired = "1";
    evalBtn.addEventListener("click", evaluateGuardrails);
  }
  const dBtn = document.getElementById("drift-detect");
  if (dBtn && !dBtn.dataset.wired) { dBtn.dataset.wired = "1"; dBtn.addEventListener("click", () => runDrift("detect")); }
  const pBtn = document.getElementById("drift-plan");
  if (pBtn && !pBtn.dataset.wired) { pBtn.dataset.wired = "1"; pBtn.addEventListener("click", () => runDrift("plan")); }
  const rBtn = document.getElementById("drift-reconcile");
  if (rBtn && !rBtn.dataset.wired) { rBtn.dataset.wired = "1"; rBtn.addEventListener("click", () => runDrift("reconcile")); }
  const sel = document.getElementById("policy-conv-id");
  if (sel && !sel.dataset.wired) {
    sel.dataset.wired = "1";
    sel.addEventListener("change", () => {
      const v = parseInt(sel.value, 10);
      if (Number.isFinite(v)) state.tfConversationId = v;
    });
  }
}

export async function showPolicyView() {
  document.querySelector(".chat-area").style.display = "none";
  document.getElementById("policy-view").style.display = "flex";
  await loadPolicyConversations();
  await checkPolicyPrereqs();
  await loadGuardrails();
}

// --- Dropdown de conversaciones (reemplaza el input manual de conv id) ---
async function loadPolicyConversations() {
  const sel = document.getElementById("policy-conv-id");
  if (!sel) return;
  const current = state.tfConversationId || state.currentConversationId || null;
  let convs = [];
  try {
    convs = await api("/conversations");
  } catch (e) {
    sel.innerHTML = `<option value="">Error al cargar conversaciones</option>`;
    return;
  }
  if (!convs.length) {
    sel.innerHTML = `<option value="">Sin conversaciones — creá una en el chat primero</option>`;
    return;
  }
  // Ordenar por updated_at desc (ya vienen así, pero por las dudas).
  convs = [...convs].sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""));
  sel.innerHTML = convs.map((c) => {
    const agent = state.agents.find((a) => a.id === c.agent_id);
    const label = agent ? agentMeta(agent).label : `agent ${c.agent_id}`;
    const title = c.title || `Conv #${c.id}`;
    return `<option value="${c.id}">${esc(title)} · ${esc(label)}</option>`;
  }).join("");
  if (current && convs.some((c) => c.id === current)) {
    sel.value = String(current);
  }
}

// --- Prereqs: creds + conversación ---
async function checkPolicyPrereqs() {
  const banner = document.getElementById("policy-prereqs");
  if (!banner) return;
  let creds = false;
  try {
    const st = await api("/auth/status");
    creds = !!st.configured;
  } catch { /* ignore */ }
  const cid = convId();
  const missing = [];
  if (!creds) missing.push("Conectá tu AK/SK de Huawei Cloud (login → Conectar Huawei).");
  if (!cid) missing.push("Elegí o creá una conversación de Terraform con un plan antes de evaluar.");
  if (missing.length) {
    banner.style.display = "";
    banner.innerHTML = `<strong>Faltan prerequisitos:</strong><ul>${missing.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>`;
  } else {
    banner.style.display = "none";
  }
}

export function hidePolicyView() {
  document.getElementById("policy-view").style.display = "none";
  document.querySelector(".chat-area").style.display = "";
}

function convId() {
  const el = document.getElementById("policy-conv-id");
  const v = el && el.value ? parseInt(el.value, 10) : NaN;
  if (!Number.isFinite(v)) return state.tfConversationId || state.currentConversationId || null;
  return v;
}

// --- Guardrails ---

async function loadGuardrails() {
  const list = document.getElementById("guardrails-list");
  if (!list) return;
  list.innerHTML = '<div class="policy-loading">Cargando políticas…</div>';
  try {
    const data = await api("/tf/guardrails");
    guardrailsPolicies = data;
    renderGuardrails(data);
  } catch (e) {
    list.innerHTML = `<div class="policy-error">${esc(errMsg(e))}</div>`;
  }
}

function renderGuardrails(data) {
  const list = document.getElementById("guardrails-list");
  const status = document.getElementById("guardrails-status");
  if (status) status.textContent = data.enabled ? "habilitadas" : "deshabilitadas";
  if (!data.policies || !data.policies.length) {
    list.innerHTML = '<div class="policy-empty">Sin políticas.</div>';
    return;
  }
  list.innerHTML = data.policies.map((p) => `
    <div class="guardrail-card" data-id="${esc(p.id)}">
      <div class="guardrail-head">
        <span class="guardrail-sev sev-${esc(p.severity)}">${esc(p.severity.toUpperCase())}</span>
        <span class="guardrail-name">${esc(p.name)}</span>
      </div>
      <div class="guardrail-desc">${esc(p.description)}</div>
      <div class="guardrail-verb" data-verb="${esc(p.id)}">—</div>
    </div>
  `).join("");
}

async function evaluateGuardrails() {
  const out = document.getElementById("guardrails-result");
  const cid = convId();
  if (!cid) { if (out) out.innerHTML = '<div class="policy-error">Elegí una conversación con plan.</div>'; return; }
  if (out) out.innerHTML = '<div class="policy-loading">Evaluando…</div>';
  try {
    const res = await api("/tf/guardrails/evaluate", { method: "POST", body: JSON.stringify({ conversation_id: cid }) });
    renderGuardrailsResult(res);
  } catch (e) {
    if (out) out.innerHTML = `<div class="policy-error">${esc(errMsg(e))}</div>`;
  }
}

function renderGuardrailsResult(res) {
  const out = document.getElementById("guardrails-result");
  if (!out) return;
  if (!res.enabled) { out.innerHTML = '<div class="policy-empty">Guardrails deshabilitadas (HWC_GUARDRAILS_ENABLED=0).</div>'; return; }
  // Marcar cada card con pass/fail.
  const passed = new Set(res.passed || []);
  const violationsByPolicy = {};
  for (const v of res.violations || []) {
    (violationsByPolicy[v.policy_id] ||= []).push(v);
  }
  document.querySelectorAll(".guardrail-card").forEach((card) => {
    const id = card.dataset.id;
    const verb = card.querySelector(".guardrail-verb");
    if (!verb) return;
    if (violationsByPolicy[id]) {
      const vs = violationsByPolicy[id];
      verb.innerHTML = `<span class="verb-fail">✗ ${vs.length} violación(es)</span>`;
      card.classList.add("fail");
      card.classList.remove("pass");
    } else if (passed.has(id)) {
      verb.innerHTML = '<span class="verb-pass">✓ pass</span>';
      card.classList.add("pass");
      card.classList.remove("fail");
    } else {
      verb.textContent = "—";
    }
  });
  const blocked = !res.allowed;
  out.innerHTML = `
    <div class="guardrails-summary ${blocked ? "blocked" : "ok"}">
      ${blocked ? "⛔ <strong>Apply bloqueado</strong> por violaciones de guardrails." : "✅ Apply permitido (sin violaciones block)."}
      <span class="guardrails-counts">${(res.violations || []).length} violación(es), ${(res.passed || []).length} pass.</span>
    </div>
    ${(res.violations || []).map((v) => `
      <div class="violation-row">
        <span class="violation-sev sev-${esc(v.severity)}">${esc(v.severity.toUpperCase())}</span>
        <span class="violation-policy">${esc(v.policy_id)}</span>
        <span class="violation-addr">${esc(v.address)}</span>
        <span class="violation-msg">${esc(v.message)}</span>
      </div>
    `).join("")}
  `;
}

// --- Drift ---

async function runDrift(mode) {
  const out = document.getElementById("drift-result");
  const cid = convId();
  if (!cid) { if (out) out.innerHTML = '<div class="policy-error">Elegí una conversación.</div>'; return; }
  if (out) out.innerHTML = '<div class="policy-loading">Corriendo…</div>';
  try {
    const path = mode === "detect" ? "/tf/drift" : mode === "plan" ? "/tf/drift/plan" : "/tf/reconcile";
    const res = await api(path, { method: "POST", body: JSON.stringify({ conversation_id: cid }) });
    renderDrift(mode, res);
  } catch (e) {
    if (out) out.innerHTML = `<div class="policy-error">${esc(errMsg(e))}</div>`;
  }
}

function renderDrift(mode, res) {
  const out = document.getElementById("drift-result");
  if (!out) return;
  if (mode === "plan") {
    out.innerHTML = `
      <div class="drift-summary ${res.drift ? "drifted" : "ok"}">
        ${res.drift ? "⚠️ <strong>Drift detectado</strong> (exit 2)." : "✅ Sin cambios (exit 0)."}
      </div>
      <div class="drift-changes">add ${res.changes?.add ?? 0} · change ${res.changes?.change ?? 0} · destroy ${res.changes?.destroy ?? 0}</div>
      <pre class="drift-plan">${esc((res.stdout || "").slice(-800))}</pre>
    `;
    return;
  }
  if (mode === "reconcile") {
    out.innerHTML = `
      <div class="drift-recommend ${esc(res.recommendation)}">
        <strong>Recomendación:</strong> ${esc(res.recommendation)}<br>
        <span class="drift-reason">${esc(res.reason)}</span>
      </div>
    `;
    renderDrift("detect", res.detail);
    return;
  }
  // detect
  const s = res.summary || {};
  out.innerHTML = `
    <div class="drift-summary ${s.drifted ? "drifted" : "ok"}">
      ${s.empty_state ? "State vacío." : `total ${s.total ?? 0} · <span class="drift-in-sync">sync ${s.in_sync ?? 0}</span> · <span class="drift-drifted">drift ${s.drifted ?? 0}</span> · <span class="drift-missing">missing ${s.missing_live ?? 0}</span> · <span class="drift-unknown">unknown ${s.unknown ?? 0}</span>`}
    </div>
    ${(res.resources || []).map((r) => `
      <div class="drift-row drift-${esc(r.status)}">
        <span class="drift-status">${esc(r.status)}</span>
        <span class="drift-addr">${esc(r.address)}</span>
        ${(r.diffs || []).map((d) => `<span class="drift-diff">${esc(d.attr)}: ${esc(d.state)} → ${esc(d.live)}</span>`).join("")}
      </div>
    `).join("")}
  `;
}
