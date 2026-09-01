// =========================================================================
// Auth: login de AK/SK + región de Huawei Cloud.
// Las credenciales se mandan al backend (/api/auth/login) que las vuelca a
// TF_VAR_* para el subprocess de Terraform. Se guardan en sessionStorage para
// re-inyectarlas si se refresca la página (el backend las pierde al reiniciar).
// =========================================================================
import { state } from "./state.js";
import { api } from "./api.js";

const SS_KEY = "hwc_iac_creds";

/** Pregunta al backend si ya hay credenciales cargadas. */
export async function checkAuthStatus() {
  try {
    const st = await api("/auth/status");
    state.credentials = st;
    return st;
  } catch {
    state.credentials = { configured: false };
    return state.credentials;
  }
}

/** Muestra la pantalla de login (siempre vacía: pedimos AK/SK fresco). */
export function showLogin() {
  const ov = document.getElementById("login-overlay");
  if (!ov) return;
  ov.style.display = "grid";

  // Login obligatorio en cada entrada: NO pre-llenamos nada. El usuario debe
  // tipear AK/SK cada vez.
  const form = document.getElementById("login-form");
  if (form) form.reset();
  const regionEl = document.getElementById("login-region");
  if (regionEl && !regionEl.value) regionEl.value = "la-south-2";
  form.onsubmit = handleLogin;
}

export function hideLogin() {
  const ov = document.getElementById("login-overlay");
  if (ov) ov.style.display = "none";
}

async function handleLogin(e) {
  e.preventDefault();
  const ak = document.getElementById("login-ak").value.trim();
  const sk = document.getElementById("login-sk").value.trim();
  const region = document.getElementById("login-region").value.trim();
  const errEl = document.getElementById("login-error");
  const btn = document.getElementById("login-submit");

  errEl.classList.remove("show");
  if (!ak || !sk) {
    showLoginError("Access Key y Secret Key son obligatorios.");
    return;
  }

  btn.disabled = true;
  const original = btn.innerHTML;
  btn.innerHTML = "Conectando…";

  try {
    const res = await api("/auth/login", {
      method: "POST",
      body: JSON.stringify({ access_key: ak, secret_key: sk, region: region || null }),
    });
    state.credentials = res;

    // Validar contra Huawei Cloud: resolver project_id vía IAM.
    // "Pongo AK/SK y listo" → si no valida, mostramos el error exacto y no entramos.
    btn.innerHTML = "Verificando cuenta…";
    const verify = await api("/auth/verify");
    if (!verify.ok) {
      // Creds inválidas o sin permisos: limpiamos y mostramos el error.
      try { await api("/auth/logout", { method: "POST" }); } catch { /* ignore */ }
      showLoginError(verify.error || "No se pudo verificar la cuenta.");
      return;
    }

    sessionStorage.removeItem(SS_KEY);
    // Contexto cloud para el command bar (región + project_id).
    state.cloud = { region: verify.region || res.region || null, projectId: verify.project_id || null };
    hideLogin();
    updateCredBadge(res);
    window.dispatchEvent(new CustomEvent("iac:login"));
    import("./render.js").then(({ appendMessage }) => {
      appendMessage("tool-info", `✅ Conectado a Huawei Cloud · región ${verify.region} · project ${verify.project_id}. Terraform y observabilidad listos.`);
    });
  } catch (err) {
    showLoginError(err.message || "No se pudo conectar con el backend.");
  } finally {
    btn.disabled = false;
    btn.innerHTML = original;
  }
}

function showLoginError(msg) {
  const errEl = document.getElementById("login-error");
  errEl.textContent = msg;
  errEl.classList.add("show");
}

function readSaved() {
  try {
    const raw = sessionStorage.getItem(SS_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch { return null; }
}

/** Re-inyecta credenciales guardadas al backend (tras refresco). Devuelve true si reinyectó. */
export async function rehydrate() {
  const saved = readSaved();
  if (!saved || !saved.access_key || !saved.secret_key) return false;
  try {
    const res = await api("/auth/login", {
      method: "POST",
      body: JSON.stringify({ access_key: saved.access_key, secret_key: saved.secret_key, region: saved.region }),
    });
    state.credentials = res;
    updateCredBadge(res);
    return true;
  } catch {
    return false;
  }
}

/** Actualiza el badge del header. */
export function updateCredBadge(creds) {
  const badge = document.getElementById("cred-badge");
  const text = document.getElementById("cred-badge-text");
  if (!badge || !text) return;
  if (creds && creds.configured) {
    badge.style.display = "inline-flex";
    text.textContent = `${creds.access_key} · ${creds.region}`;
  } else {
    badge.style.display = "none";
  }
}

/** Logout (vuelve a mostrar el login). */
export async function logout() {
  try { await api("/auth/logout", { method: "POST" }); } catch { /* ignore */ }
  sessionStorage.removeItem(SS_KEY);
  state.credentials = { configured: false };
  showLogin();
}
