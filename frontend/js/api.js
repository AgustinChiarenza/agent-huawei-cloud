import { state, CONST } from "./state.js";

/** Cliente API con timeout y reintentos. */
export async function api(path, opts = {}) {
  const url = `/api${path}`;
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  const { retryCount = 0, ...fetchOpts } = opts;

  for (let attempt = 0; attempt <= (retryCount > 0 ? retryCount : CONST.MAX_RETRIES); attempt++) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), CONST.API_TIMEOUT_MS);

    try {
      const res = await fetch(url, { ...fetchOpts, headers, signal: controller.signal });
      clearTimeout(timer);

      if (!res.ok) {
        const text = await res.text().catch(() => "");
        throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
      }

      const data = await res.json();
      setConnectionStatus("ok");
      return data;
    } catch (err) {
      clearTimeout(timer);

      const isAbort = err.name === "AbortError";
      const isNetwork = err.message.includes("Failed to fetch") || err.message.includes("NetworkError");

      if (attempt < CONST.MAX_RETRIES && (isAbort || isNetwork)) {
        setConnectionStatus("degraded");
        await sleep(CONST.RETRY_DELAY_MS * (attempt + 1));
        continue;
      }

      setConnectionStatus(isNetwork || isAbort ? "down" : "ok");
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
