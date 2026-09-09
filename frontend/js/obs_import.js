// =========================================================================
// Import asistido: traer un recurso existente de la cuenta al state de Terraform.
// Extraído de obs.js por tamaño.
// =========================================================================
import { api } from "./api.js";
import { esc } from "./obs_format.js";

// --- Import asistido: traer recurso existente a Terraform state ---
export async function importResource(type, id, name, region) {
  const modal = document.getElementById("import-modal");
  const body = document.getElementById("import-modal-body");
  if (!modal || !body) return;
  modal.classList.add("open");
  body.innerHTML = `<p class="muted">Importando <b>${esc(type)}</b> ${esc(id)} al state de Terraform…</p>`;
  try {
    const res = await api("/tf/import", {
      method: "POST",
      body: JSON.stringify({ resource_type: type, resource_id: id, name: name || id, region: region || undefined }),
      timeoutMs: Infinity,
    });
    if (!res.ok) {
      body.innerHTML = `<div class="import-error">❌ Error en paso <b>${esc(res.step || "?")}</b>: ${esc(res.error || "desconocido")}</div>
        <pre class="import-steps">${esc(JSON.stringify(res.steps || [], null, 2))}</pre>
        <button class="view-btn" id="import-close">Cerrar</button>`;
    } else if (res.hcl) {
      body.innerHTML = `
        <p class="import-ok">✅ <b>${esc(res.address)}</b> importado. HCL generado:</p>
        <pre class="import-hcl">${esc(res.hcl)}</pre>
        <div class="import-actions">
          <button class="view-btn" id="import-copy">📋 Copiar</button>
          <button class="view-btn view-btn-ghost" id="import-to-chat">Abrir en chat</button>
          <button class="view-btn view-btn-ghost" id="import-close">Cerrar</button>
        </div>`;
      const hcl = res.hcl;
      document.getElementById("import-copy").addEventListener("click", () => {
        navigator.clipboard.writeText(hcl).then(() => toastImport("HCL copiado"));
      });
      document.getElementById("import-to-chat").addEventListener("click", () => {
        const input = document.getElementById("user-input");
        input.value = `Imported ${type} ${id} to Terraform. Generated HCL:\n\n\`\`\`hcl\n${hcl}\n\`\`\``;
        modal.classList.remove("open");
        input.focus();
      });
    } else {
      body.innerHTML = `<p class="import-ok">⚠️ Import parcial: ${esc(res.warning || "sin HCL generado")}</p>
        <pre class="import-steps">${esc(JSON.stringify(res.steps || [], null, 2))}</pre>
        <button class="view-btn" id="import-close">Cerrar</button>`;
    }
    const closeBtn = document.getElementById("import-close");
    if (closeBtn) closeBtn.addEventListener("click", () => modal.classList.remove("open"));
  } catch (err) {
    body.innerHTML = `<div class="import-error">❌ ${esc(err.message)}</div><button class="view-btn" id="import-close">Cerrar</button>`;
    document.getElementById("import-close").addEventListener("click", () => modal.classList.remove("open"));
  }
}

function toastImport(msg) {
  const el = document.createElement("div");
  el.className = "import-toast";
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 2000);
}
