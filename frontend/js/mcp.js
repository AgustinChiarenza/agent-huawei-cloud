import { authHeaders } from "./api.js";

// Health check del MCP de Terraform con timeout corto y sin reintentos.
const MCP_TIMEOUT_MS = 7000;

export async function loadMCPStatus() {
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), MCP_TIMEOUT_MS);
    const res = await fetch("/api/mcp/health", { headers: authHeaders(), signal: controller.signal });
    clearTimeout(timer);
    if (!res.ok) return;
    const status = await res.json();
    setBadge("mcp-terraform", status.terraform);
    setBadge("mcp-huawei", status.huawei);
  } catch { /* timeout o red — ignoramos silenciosamente */ }
}

function setBadge(elementId, data) {
  const el = document.getElementById(elementId);
  if (!el || !data) return;
  const s = data.status;
  el.className = `mcp-badge ${s === "ok" ? "ok" : s === "error" ? "error" : s === "not_configured" ? "not_configured" : "unknown"}`;
  const labels = { ok: "OK", error: "Error", not_configured: "N/A", unknown: "..." };
  el.textContent = labels[s] || s;
}
