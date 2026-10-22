// =========================================================================
// Vista Landing Zone — organigrama de la organización y altas básicas.
//
// Tres cosas que la UI tiene que hacer visibles porque el API no las dice:
//
//   1. De dónde salen los datos. El backend cae a un organigrama de demo
//      cuando las credenciales no alcanzan, y eso TIENE que verse: un árbol
//      de mentira que parece real es peor que una pantalla vacía. Por eso el
//      badge de origen va arriba de todo y no escondido en un tooltip.
//   2. Que las credenciales de una cuenta MIEMBRO no sirven. RGC e Identity
//      Center sólo le contestan a la management account de la organización, y
//      los tres códigos de error que devuelven ("no landing zone", "can be
//      called from any account", "Organizations not enabled") no lo dicen.
//      El aviso lo traduce.
//   3. Que dar acceso son tres pasos. Crear un permission set no autoriza a
//      nadie: hay que pegarle políticas y asignarlo a una cuenta con un
//      principal. El formulario de "Grant access" hace los tres de una, y si
//      se corta en el medio muestra hasta dónde llegó — el permission set
//      queda creado y reintentar a ciegas choca contra el nombre repetido.
//
// El rojo de marca aparece sólo en el botón primario y en el estado fallido.
// Los tipos de cuenta se distinguen con --cat-2..6, que son las categóricas.
// =========================================================================
import { api } from "./api.js";

let datos = null;
let regionActual = "la-south-2";
let colapsadas = new Set();

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function $(id) { return document.getElementById(id); }

// En demo los IDs del árbol son del fixture: un POST con ellos viaja a Huawei
// para volver con un error que no enseña nada. Se bloquea la escritura y se
// dice por qué, en vez de dejar botones que sólo pueden fallar.
const MOTIVO_SOLO_LECTURA =
  "Demo data: these IDs are not real. Connect the organization's management " +
  "account to create anything.";

function soloLectura() { return !datos || datos.source === "demo"; }

// Cada tipo de cuenta es una categoría, no una severidad: van con las
// categóricas. El rojo (--cat-1) queda afuera a propósito.
const COLOR_TIPO = {
  PRIMARY: "var(--cat-2)",
  LOGGING: "var(--cat-4)",
  SECURITY: "var(--cat-5)",
};

// --- Render del árbol -------------------------------------------------------

function cuentaChip(c) {
  // El estado se comunica con texto + color, nunca sólo con color.
  // El color de categoría va SÓLO en el cuadradito: pintar también la etiqueta
  // la dejaba por debajo de 4.5:1 (LOGGING daba 1.96 en tema claro, SECURITY
  // 3.87 en claro y 3.80 en oscuro). El cuadrado es un gráfico y le alcanza
  // con 3:1; el texto va en --text-secondary y no se pierde información
  // porque el tipo ya está escrito.
  const fallo = String(c.state || "").includes("FAIL");
  const color = COLOR_TIPO[c.account_type] || "var(--cat-6)";
  return `
    <li class="lz-acct${fallo ? " lz-acct-failed" : ""}">
      <span class="lz-acct-dot" style="background:${color}"></span>
      <span class="lz-acct-name">${esc(c.account_name || c.account_id)}</span>
      <span class="lz-acct-type">${esc(c.account_type || "")}</span>
      ${fallo ? `<span class="lz-acct-state">${esc(c.state)}</span>` : ""}
    </li>`;
}

function nodo(n, nivel) {
  const plegada = colapsadas.has(n.id);
  const hijos = n.children || [];
  const cuentas = n.accounts || [];
  const tienePlegable = hijos.length > 0 || cuentas.length > 0;
  const bloqueado = soloLectura();
  return `
    <li class="lz-node" data-level="${nivel}">
      <div class="lz-card lz-card-${esc((n.type || "CUSTOM").toLowerCase())}">
        <div class="lz-card-head">
          ${tienePlegable
            ? `<button class="lz-toggle" data-ou="${esc(n.id)}" aria-expanded="${!plegada}"
                 title="${plegada ? "Expand" : "Collapse"}">${plegada ? "+" : "−"}</button>`
            : `<span class="lz-toggle lz-toggle-empty"></span>`}
          <span class="lz-ou-name">${esc(n.name)}</span>
          <span class="lz-ou-type">${esc(n.type)}</span>
        </div>
        <div class="lz-card-meta">
          <span>${cuentas.length} account${cuentas.length === 1 ? "" : "s"}</span>
          <button class="lz-add" data-parent="${esc(n.id)}" data-name="${esc(n.name)}"
            ${bloqueado ? `disabled title="${esc(MOTIVO_SOLO_LECTURA)}"` : ""}>Add OU</button>
        </div>
        ${!plegada && cuentas.length
          ? `<ul class="lz-accts">${cuentas.map(cuentaChip).join("")}</ul>` : ""}
      </div>
      ${!plegada && hijos.length
        ? `<ul class="lz-children">${hijos.map((h) => nodo(h, nivel + 1)).join("")}</ul>` : ""}
    </li>`;
}

function render() {
  const cont = $("lz-tree");
  if (!datos || !datos.root) {
    cont.innerHTML = `<p class="lz-empty">No organization structure to show.</p>`;
    return;
  }
  cont.innerHTML = `<ul class="lz-root">${nodo(datos.root, 0)}</ul>`;

  cont.querySelectorAll(".lz-toggle[data-ou]").forEach((b) => {
    b.addEventListener("click", () => {
      const id = b.dataset.ou;
      if (colapsadas.has(id)) colapsadas.delete(id); else colapsadas.add(id);
      render();
    });
  });
  cont.querySelectorAll(".lz-add").forEach((b) => {
    b.addEventListener("click", () => abrirFormOu(b.dataset.parent, b.dataset.name));
  });
}

function renderCabecera() {
  const badge = $("lz-source");
  const demo = datos.source === "demo";
  badge.textContent = demo ? "Demo data" : "Live";
  badge.className = "lz-source" + (demo ? " lz-source-demo" : " lz-source-live");
  badge.hidden = false;

  $("lz-totals").textContent = datos.root
    ? `${datos.totals.ous} OUs, ${datos.totals.accounts} accounts`
    : "";

  const avisos = $("lz-warnings");
  const ws = datos.warnings || [];
  avisos.innerHTML = ws.length
    ? ws.map((w) => `<li>${esc(w)}</li>`).join("") : "";
  avisos.hidden = ws.length === 0;

  const ic = datos.identity_center || {};
  const ps = ic.permission_sets || [];
  const gs = ic.groups || [];
  // Los dos botones de alta siguen el mismo criterio que los Add OU del árbol.
  for (const id of ["lz-new-user", "lz-new-access"]) {
    const b = $(id);
    if (!b) continue;
    b.disabled = demo;
    b.title = demo ? MOTIVO_SOLO_LECTURA : "";
  }

  $("lz-ic").innerHTML = ic.identity_store_id
    ? `
      <div class="lz-ic-row"><span class="lz-ic-k">Identity store</span>
        <code>${esc(ic.identity_store_id)}</code></div>
      <div class="lz-ic-row"><span class="lz-ic-k">Permission sets</span>
        <span>${ps.length ? ps.map((p) => `<span class="lz-tag">${esc(p.permission_set_name)}</span>`).join("") : "none"}</span></div>
      <div class="lz-ic-row"><span class="lz-ic-k">Groups</span>
        <span>${gs.length ? gs.map((g) => `<span class="lz-tag">${esc(g.group_name)}</span>`).join("") : "none"}</span></div>`
    : `<p class="lz-empty">IAM Identity Center did not answer for these credentials.</p>`;
}

// --- Carga ------------------------------------------------------------------

async function cargar(demo = false) {
  const cont = $("lz-tree");
  cont.innerHTML = `<p class="lz-empty">Loading…</p>`;
  try {
    const q = `?region=${encodeURIComponent(regionActual)}${demo ? "&demo=true" : ""}`;
    datos = await api(`/lz/org${q}`);
    renderCabecera();
    render();
  } catch (e) {
    cont.innerHTML = `<p class="lz-error">Could not load the organization: ${esc(e.message || e)}</p>`;
  }
}

// --- Formularios ------------------------------------------------------------

function abrirModal(titulo, cuerpo, onSubmit) {
  const m = $("lz-modal");
  $("lz-modal-title").textContent = titulo;
  $("lz-modal-body").innerHTML = cuerpo;
  $("lz-modal-msg").textContent = "";
  $("lz-modal-msg").className = "lz-modal-msg";
  m.classList.add("open");
  const form = $("lz-modal-form");
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    const btn = $("lz-modal-submit");
    btn.disabled = true;
    try {
      await onSubmit(new FormData(form));
    } finally {
      btn.disabled = false;
    }
  };
}

function cerrarModal() { $("lz-modal").classList.remove("open"); }

function mensajeModal(texto, tipo) {
  const el = $("lz-modal-msg");
  el.textContent = texto;
  el.className = "lz-modal-msg lz-modal-msg-" + tipo;
}

function abrirFormOu(parentId, parentName) {
  abrirModal("New organizational unit", `
    <p class="lz-hint">Created through RGC, so the new OU is registered and
      inherits the governance policies of its parent. Creating it through the
      Organizations API instead would leave it ungoverned.</p>
    <label class="lz-field"><span>Parent</span>
      <input type="text" value="${esc(parentName)}" disabled></label>
    <input type="hidden" name="parent_id" value="${esc(parentId)}">
    <label class="lz-field"><span>Name</span>
      <input type="text" name="name" required maxlength="128" autofocus></label>
  `, async (fd) => {
    try {
      await api("/lz/ou", { method: "POST", body: JSON.stringify({
        name: fd.get("name"), parent_id: fd.get("parent_id"), region: regionActual,
      })});
      cerrarModal();
      await cargar();
    } catch (e) {
      mensajeModal(e.message || String(e), "error");
    }
  });
}

function abrirFormUsuario() {
  const idStore = (datos?.identity_center || {}).identity_store_id || "";
  abrirModal("New user", `
    <p class="lz-hint">Creates the user in IAM Identity Center. It can only be
      called from the organization's management account.</p>
    <label class="lz-field"><span>Identity store</span>
      <input type="text" name="identity_store_id" value="${esc(idStore)}" required></label>
    <label class="lz-field"><span>Username</span>
      <input type="text" name="user_name" required minlength="2" maxlength="128"></label>
    <div class="lz-field-row">
      <label class="lz-field"><span>First name</span>
        <input type="text" name="first_name" required></label>
      <label class="lz-field"><span>Last name</span>
        <input type="text" name="last_name" required></label>
    </div>
    <label class="lz-field"><span>Email</span>
      <input type="email" name="email" required></label>
  `, async (fd) => {
    try {
      await api("/lz/user", { method: "POST", body: JSON.stringify({
        identity_store_id: fd.get("identity_store_id"),
        user_name: fd.get("user_name"),
        email: fd.get("email"),
        first_name: fd.get("first_name"),
        last_name: fd.get("last_name"),
      })});
      mensajeModal("User created.", "ok");
    } catch (e) {
      mensajeModal(e.message || String(e), "error");
    }
  });
}

function opcionesCuentas() {
  const out = [];
  (function recorrer(n) {
    if (!n) return;
    (n.accounts || []).forEach((c) => out.push(
      `<option value="${esc(c.account_id)}">${esc(c.account_name)} — ${esc(n.name)}</option>`));
    (n.children || []).forEach(recorrer);
  })(datos?.root);
  return out.join("");
}

function abrirFormAcceso() {
  abrirModal("Grant access", `
    <p class="lz-hint">Three calls in one: creates the permission set, attaches
      the policies and assigns it to the account. A permission set on its own
      grants nothing.</p>
    <label class="lz-field"><span>Identity Center instance ID</span>
      <input type="text" name="instance_id" required></label>
    <label class="lz-field"><span>Permission set name</span>
      <input type="text" name="permission_set_name" required maxlength="32"></label>
    <label class="lz-field"><span>System policy IDs</span>
      <input type="text" name="policy_ids" placeholder="comma separated"></label>
    <label class="lz-field"><span>Account</span>
      <select name="account_id" required>${opcionesCuentas()}</select></label>
    <div class="lz-field-row">
      <label class="lz-field"><span>Principal ID</span>
        <input type="text" name="principal_id" required></label>
      <label class="lz-field"><span>Principal type</span>
        <select name="principal_type"><option>USER</option><option>GROUP</option></select></label>
    </div>
    <label class="lz-field"><span>Session duration</span>
      <input type="text" name="session_duration" value="PT4H"></label>
  `, async (fd) => {
    const body = {
      instance_id: fd.get("instance_id"),
      permission_set_name: fd.get("permission_set_name"),
      policy_ids: String(fd.get("policy_ids") || "").split(",").map((s) => s.trim()).filter(Boolean),
      account_id: fd.get("account_id"),
      principal_id: fd.get("principal_id"),
      principal_type: fd.get("principal_type"),
      session_duration: fd.get("session_duration"),
    };
    try {
      const r = await api("/lz/access", { method: "POST", body: JSON.stringify(body) });
      // El 207 vuelve como objeto con ok:false: hay que mostrar qué quedó hecho.
      if (r && r.ok === false) {
        mensajeModal(`${r.error}. Steps: ${(r.steps || []).map((s) => `${s.step}=${s.ok ? "ok" : "failed"}`).join(", ")}`, "warn");
      } else {
        mensajeModal("Access granted.", "ok");
      }
    } catch (e) {
      mensajeModal(e.message || String(e), "error");
    }
  });
}

// --- Ciclo de vida ----------------------------------------------------------

export function initLandingZone() {
  $("lz-refresh")?.addEventListener("click", () => cargar());
  $("lz-demo")?.addEventListener("click", () => cargar(true));
  $("lz-new-user")?.addEventListener("click", abrirFormUsuario);
  $("lz-new-access")?.addEventListener("click", abrirFormAcceso);
  $("lz-modal-x")?.addEventListener("click", cerrarModal);
  $("lz-modal")?.addEventListener("click", (e) => {
    if (e.target === $("lz-modal")) cerrarModal();
  });
  $("lz-region")?.addEventListener("change", (e) => {
    regionActual = e.target.value.trim() || regionActual;
    cargar();
  });
}

export function showLandingZoneView() {
  const v = $("lz-view");
  if (!v) return;
  v.style.display = "";
  document.querySelector(".chat-area").style.display = "none";
  if (!datos) cargar();
}

export function hideLandingZoneView() {
  const v = $("lz-view");
  if (v) v.style.display = "none";
  cerrarModal();
}
