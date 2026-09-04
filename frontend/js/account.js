// =========================================================================
// Account selector — multi-cuenta/región Huawei (topbar).
// Lista las creds del usuario, deja elegir la activa y persiste la selección
// en localStorage (api.js la manda como header X-Credential-Id).
// =========================================================================
import { api } from "./api.js";

let wired = false;

export function initAccountSelector() {
  if (wired) return;
  wired = true;
  const sel = document.getElementById("account-selector");
  if (!sel) return;
  sel.addEventListener("change", async () => {
    const id = sel.value;
    if (!id) return;
    try {
      await api(`/auth/credentials/${id}/activate`, { method: "POST" });
      localStorage.setItem("hwc_credential_id", id);
      // Recarga la página de obs/insights para que refleje la cuenta nueva.
      window.dispatchEvent(new CustomEvent("iac:account-changed", { detail: { id: Number(id) } }));
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error("activate cred failed", e);
    }
  });
  window.addEventListener("iac:login", loadAccountSelector);
}

export async function loadAccountSelector() {
  const sel = document.getElementById("account-selector");
  if (!sel) return;
  try {
    const data = await api("/auth/credentials");
    const creds = data.credentials || [];
    if (creds.length <= 1) {
      sel.style.display = "none";
      sel.innerHTML = "";
      if (creds.length === 1) localStorage.setItem("hwc_credential_id", String(creds[0].id));
      return;
    }
    sel.style.display = "";
    const active = creds.find((c) => c.is_active) || creds[0];
    localStorage.setItem("hwc_credential_id", String(active.id));
    sel.innerHTML = creds
      .map(
        (c) =>
          `<option value="${c.id}" ${c.id === active.id ? "selected" : ""}>${esc(
            c.alias || c.region
          )} · ${esc(c.region)}</option>`
      )
      .join("");
  } catch (e) {
    sel.style.display = "none";
  }
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
