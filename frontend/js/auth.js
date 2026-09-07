// =========================================================================
// Auth: dos pasos.
//   1. Login de la app (email + password) → JWT (guardado en localStorage).
//   2. Conectar Huawei Cloud (AK/SK + región) → se cifran en DB por usuario.
// El JWT se adjunta a toda llamada /api/* via api.js (Authorization: Bearer).
// =========================================================================
import { state } from "./state.js";
import { api } from "./api.js";
import { stopAlertSSE } from "./pulse.js";

const JWT_KEY = "hwc_jwt";
const USER_KEY = "hwc_user";
const CRED_ID_KEY = "hwc_credential_id";

// --- JWT helpers ---
/** Emite la cookie de sesión que necesita el iframe de Grafana (ver
 *  /api/users/session). Best-effort: si falla, la app funciona igual y sólo el
 *  dashboard embebido pide login. */
async function ensureSessionCookie() {
  try { await api("/users/session", { method: "POST", retryCount: 0 }); } catch { /* noop */ }
}

function saveJwt(token, user) {
  localStorage.setItem(JWT_KEY, token);
  if (user) localStorage.setItem(USER_KEY, JSON.stringify(user));
}
function clearJwt() {
  localStorage.removeItem(JWT_KEY);
  localStorage.removeItem(USER_KEY);
  // La cuenta Huawei seleccionada es por sesión: si queda, el próximo usuario
  // que entre en este browser arranca mandando un X-Credential-Id ajeno.
  localStorage.removeItem(CRED_ID_KEY);
}
export function getJwt() { return localStorage.getItem(JWT_KEY); }

/** Pregunta al backend si el usuario ya tiene creds de Huawei cargadas. */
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

/** Muestra la pantalla de login (paso 1: app login). */
export function showLogin() {
  const ov = document.getElementById("login-overlay");
  if (!ov) return;
  ov.style.display = "grid";
  showAppLoginForm();
}

export function hideLogin() {
  const ov = document.getElementById("login-overlay");
  if (ov) ov.style.display = "none";
}

// --- Paso 1: login/registro de la app ---
function showAppLoginForm() {
  const appForm = document.getElementById("app-login-form");
  const hwForm = document.getElementById("login-form");
  if (appForm) appForm.style.display = "";
  if (hwForm) hwForm.style.display = "none";
  const appFormEl = document.getElementById("app-login-form");
  if (appFormEl) appFormEl.onsubmit = handleAppLogin;
  const regBtn = document.getElementById("app-register-btn");
  if (regBtn) regBtn.onclick = handleRegister;
}

function showHwConnectForm() {
  const appForm = document.getElementById("app-login-form");
  const hwForm = document.getElementById("login-form");
  if (appForm) appForm.style.display = "none";
  if (hwForm) hwForm.style.display = "";
  const form = document.getElementById("login-form");
  if (form) form.reset();
  const regionEl = document.getElementById("login-region");
  if (regionEl && !regionEl.value) regionEl.value = "la-south-2";
  form.onsubmit = handleHwConnect;
  // "Desconectar Huawei" sólo tiene sentido si ya hay cuentas guardadas.
  wireDisconnectButton();
  const dbtn = document.getElementById("disconnect-hwc-btn");
  if (dbtn) dbtn.style.display = state.credentials?.configured ? "" : "none";
}

async function handleAppLogin(e) {
  e.preventDefault();
  const email = document.getElementById("app-email").value.trim();
  const password = document.getElementById("app-password").value;
  const errEl = document.getElementById("app-login-error");
  const btn = document.getElementById("app-login-submit");
  errEl.classList.remove("show");
  btn.disabled = true;
  const original = btn.innerHTML;
  btn.innerHTML = "Ingresando…";
  try {
    const res = await api("/users/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    });
    saveJwt(res.access_token, res.user);
    await ensureSessionCookie();
    // ¿Ya tiene creds de Huawei? Si sí, entramos directo; si no, pedimos AK/SK.
    const st = await api("/auth/status");
    if (st.configured) {
      await enterApp(st);
    } else {
      showHwConnectForm();
    }
  } catch (err) {
    showAppLoginError(err.message || "No se pudo iniciar sesión.");
  } finally {
    btn.disabled = false;
    btn.innerHTML = original;
  }
}

async function handleRegister() {
  const email = document.getElementById("app-email").value.trim();
  const password = document.getElementById("app-password").value;
  const errEl = document.getElementById("app-login-error");
  errEl.classList.remove("show");
  if (!email || !password || password.length < 8) {
    showAppLoginError("Email válido y password ≥ 8 chars.");
    return;
  }
  try {
    const res = await api("/users/register", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    });
    saveJwt(res.access_token, res.user);
    await ensureSessionCookie();
    showHwConnectForm();
  } catch (err) {
    showAppLoginError(err.message || "No se pudo registrar.");
  }
}

// --- Paso 2: conectar Huawei Cloud ---
async function handleHwConnect(e) {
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
    btn.innerHTML = "Verificando cuenta…";
    const verify = await api("/auth/verify");
    if (!verify.ok) {
      // Deshacer SÓLO la cred que acabamos de guardar. Antes se llamaba a
      // /auth/logout, que borra todas: agregar una segunda cuenta con la AK mal
      // tipeada te borraba la cuenta buena que ya tenías.
      if (res.credential_id) {
        try { await api(`/auth/credentials/${res.credential_id}`, { method: "DELETE" }); } catch { /* ignore */ }
      }
      showLoginError(verify.error || "No se pudo verificar la cuenta.");
      return;
    }
    state.cloud = { region: verify.region || res.region || null, projectId: verify.project_id || null };
    await enterApp(res);
  } catch (err) {
    showLoginError(err.message || "No se pudo conectar con el backend.");
  } finally {
    btn.disabled = false;
    btn.innerHTML = original;
  }
}

/** Entramos a la app: oculta login, actualiza badge, dispara iac:login. */
async function enterApp(creds) {
  state.credentials = creds;
  hideLogin();
  updateCredBadge(creds);
  window.dispatchEvent(new CustomEvent("iac:login"));
  import("./render.js").then(({ appendMessage }) => {
    const region = state.cloud?.region || creds.region || "?";
    const pid = state.cloud?.projectId ? ` · project ${state.cloud.projectId}` : "";
    appendMessage("tool-info", `✅ Conectado a Huawei Cloud · región ${region}${pid}. Terraform y observabilidad listos.`);
  });
}

function showLoginError(msg) {
  const errEl = document.getElementById("login-error");
  if (!errEl) return;
  errEl.textContent = msg;
  errEl.classList.add("show");
}
function showAppLoginError(msg) {
  const errEl = document.getElementById("app-login-error");
  if (!errEl) return;
  errEl.textContent = msg;
  errEl.classList.add("show");
}

/** Rehidrata la sesión tras un refresco: si hay JWT, valida /users/me y mira creds. */
export async function rehydrate() {
  const token = getJwt();
  if (!token) return false;
  try {
    const me = await api("/users/me");
    localStorage.setItem(USER_KEY, JSON.stringify(me));
    await ensureSessionCookie();  // la cookie puede haber vencido antes que el JWT
    const st = await api("/auth/status");
    if (st.configured) {
      state.credentials = st;
      updateCredBadge(st);
      // Resolver project_id para el command bar (best-effort).
      try {
        const verify = await api("/auth/verify");
        if (verify.ok) state.cloud = { region: verify.region, projectId: verify.project_id };
      } catch { /* ignore */ }
      hideLogin();
      window.dispatchEvent(new CustomEvent("iac:login"));
      return true;
    }
    // JWT válido pero sin creds Huawei → mostrar paso 2.
    showLogin();
    showHwConnectForm();
    return false;
  } catch {
    clearJwt();
    showLogin();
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

/** Logout de la app: tira el JWT y vuelve al login.
 *
 * NO borra las credenciales Huawei del usuario: antes llamaba a /auth/logout,
 * que borra TODAS las cuentas guardadas (con sus alias) — cerrar sesión te
 * dejaba que reconectar todo a mano. Para desconectar Huawei está el botón
 * propio en el modal de conexión (`disconnectHuawei`).
 */
export async function logout() {
  stopAlertSSE();
  try { await api("/users/logout", { method: "POST", retryCount: 0 }); } catch { /* noop */ }
  clearJwt();
  state.credentials = { configured: false };
  showLogin();
}

/** Desconecta Huawei: borra TODAS las creds del usuario. Destructivo y explícito.
 *  Vive en el modal de conexión (botón fantasma), separado del logout de la app. */
export async function disconnectHuawei() {
  try { await api("/auth/logout", { method: "POST" }); } catch { /* ignore */ }
  localStorage.removeItem(CRED_ID_KEY);
  state.credentials = { configured: false };
  updateCredBadge(state.credentials);
}

/** Muestra el botón de desconectar sólo si hay algo que desconectar. */
export function wireDisconnectButton() {
  const btn = document.getElementById("disconnect-hwc-btn");
  if (!btn || btn.dataset.wired) return;
  btn.dataset.wired = "1";
  btn.addEventListener("click", async () => {
    if (!window.confirm("Esto borra TODAS las cuentas Huawei guardadas. ¿Seguro?")) return;
    btn.disabled = true;
    try {
      await disconnectHuawei();
      showLoginError("Cuentas Huawei desconectadas.");
    } finally {
      btn.disabled = false;
      btn.style.display = "none";
    }
  });
}
