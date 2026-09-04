import { state, CONST } from "./state.js";

/** Cliente API con timeout y reintentos.
 *
 * opts.timeoutMs: timeout por llamada (ms). Default CONST.API_TIMEOUT_MS.
 *   Usar un valor alto (o Infinity) para endpoints largos como /tf/pipeline,
 *   que corre init→validate→plan con auto-curación y puede tardar varios minutos.
 *   Sin esto, el fetch aborta a los 180s y se reporta como "network error".
 * opts.retryCount: reintentos explícitos (0 = sin reintentos). Default CONST.MAX_RETRIES.
 */
/** Headers de autenticación para CUALQUIER llamada a /api/*.
 *
 * Todo fetch crudo (streams SSE, upload de archivos, STT) tiene que usar esto:
 * sin el bearer el middleware de auth responde 401 y el endpoint nunca funciona.
 */
export function authHeaders(extra = {}) {
  const headers = { ...extra };
  // JWT bearer: si hay token en localStorage, lo adjuntamos a toda llamada /api/*.
  const token = localStorage.getItem("hwc_jwt");
  if (token && !headers.Authorization) headers.Authorization = `Bearer ${token}`;
  // Multi-cuenta: si hay credential id seleccionado, lo mandamos como header.
  const credId = localStorage.getItem("hwc_credential_id");
  if (credId && !headers["X-Credential-Id"]) headers["X-Credential-Id"] = credId;
  return headers;
}

export async function api(path, opts = {}) {
  const url = `/api${path}`;
  const headers = authHeaders({ "Content-Type": "application/json", ...(opts.headers || {}) });
  const { retryCount = -1, timeoutMs = CONST.API_TIMEOUT_MS, ...fetchOpts } = opts;
  const maxRetries = retryCount >= 0 ? retryCount : CONST.MAX_RETRIES;

  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    const controller = new AbortController();
    const timer = timeoutMs === Infinity ? null : setTimeout(() => controller.abort(), timeoutMs);

    try {
      const res = await fetch(url, { ...fetchOpts, headers, signal: controller.signal });
      if (timer) clearTimeout(timer);

      if (!res.ok) {
        const text = await res.text().catch(() => "");
        throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
      }

      const data = await res.json();
      setConnectionStatus("ok");
      return data;
    } catch (err) {
      if (timer) clearTimeout(timer);

      const isAbort = err.name === "AbortError";
      const isNetwork = err.message.includes("Failed to fetch") || err.message.includes("NetworkError");

      if (attempt < maxRetries && (isAbort || isNetwork)) {
        setConnectionStatus("degraded");
        await sleep(CONST.RETRY_DELAY_MS * (attempt + 1));
        continue;
      }

      setConnectionStatus(isNetwork || isAbort ? "down" : "ok");
      // Un abort por timeout es distinto de un network real: lo señalamos claro
      // para que la UI no muestre "network error" cuando en realidad tardó mucho.
      if (isAbort) {
        throw new Error(`Timeout tras ${timeoutMs === Infinity ? "∞" : (timeoutMs / 1000) + "s"} esperando ${path}`);
      }
      throw err;
    }
  }
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

export function setConnectionStatus(status) {
  state.connectionStatus = status;
  const el = document.getElementById("conn-status");
  if (!el) return;
  const map = {
    ok: { text: "", cls: "conn-ok" },
    degraded: { text: "Reconectando...", cls: "conn-degraded" },
    down: { text: "Sin conexion", cls: "conn-down" },
  };
  const info = map[status] || map.ok;
  el.textContent = info.text;
  el.className = `conn-status ${info.cls}`;
}
