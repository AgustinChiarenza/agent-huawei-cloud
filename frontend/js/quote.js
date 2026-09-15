// =========================================================================
// Vista Quote — cotizador de ECS como paquete.
//
// Dos reglas del dominio que la UI tiene que hacer visibles, no esconder:
//
//   1. La EIP es opcional. Va detrás de un checkbox APAGADO por defecto. Una
//      ECS sin IP pública es un caso normal, así que la interfaz no puede
//      empujar a agregarle una: eso infla la cotización de quien no la pidió.
//   2. La máquina se pide por vCPU y RAM, no por código de flavor. Nadie que
//      cotiza sabe de memoria que "s6.large.2" son 2 vCPU y 4 GB; el backend
//      elige el más barato de cómputo general y acá se muestra cuál eligió,
//      qué descartó y por qué. El código de flavor sigue disponible detrás del
//      otro modo, para quien ya sabe cuál quiere.
//   3. El disco de sistema arranca en propósito general —el default del
//      backend— pero el <select> sigue mostrando los otros tipos: cada uno
//      cuesta distinto por GB, y el que sabe puede cambiarlo.
//
// Las opciones de los selects vienen de /api/quote/meta, no hardcodeadas acá:
// si el backend agrega un tipo de disco, esta vista lo muestra sin tocarla.
// =========================================================================
import { api, authHeaders } from "./api.js";

let meta = null;
let lastResult = null;
let lastBody = null;
let diskRows = 0;

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

const $ = (id) => document.getElementById(id);

/** Formato de dinero. Sin moneda fija: el backend dice cuál es, y "USD?" es una
 *  moneda inferida del catálogo que no podemos afirmar. */
function money(v) {
  if (v === null || v === undefined) return "—";
  return Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function unitPrice(v) {
  if (v === null || v === undefined) return "—";
  return Number(v).toLocaleString("en-US", { minimumFractionDigits: 4, maximumFractionDigits: 4 });
}

const SERVICE_LABEL = { ecs: "ECS", evs: "EVS", eip: "EIP", eip_bw: "EIP" };
const UNIT = { evs: "GB", eip_bw: "Mbps" };

// --- Init ----------------------------------------------------------------

export function initQuote() {
  const form = $("quote-form");
  if (!form || form.dataset.wired) return;
  form.dataset.wired = "1";

  form.addEventListener("submit", (e) => { e.preventDefault(); runQuote(); });
  $("q-add-disk").addEventListener("click", addDiskRow);
  $("q-eip-on").addEventListener("change", (e) => {
    $("q-eip-fields").hidden = !e.target.checked;
  });
  $("q-mode-specs").addEventListener("click", () => setMode(true));
  $("q-mode-flavor").addEventListener("click", () => setMode(false));
  $("q-billing").addEventListener("change", syncPeriodFields);
  $("q-save").addEventListener("click", saveQuote);
  $("q-export").addEventListener("click", exportQuote);
  $("quote-saved-toggle").addEventListener("click", toggleSaved);
}

export async function showQuoteView() {
  document.querySelector(".chat-area").style.display = "none";
  $("quote-view").style.display = "flex";
  initQuote();
  if (!meta) await loadMeta();
}

export function hideQuoteView() {
  const v = $("quote-view");
  if (v) v.style.display = "none";
  document.querySelector(".chat-area").style.display = "";
}

// --- Metadatos -----------------------------------------------------------

async function loadMeta() {
  try {
    meta = await api("/quote/meta");
  } catch (err) {
    showFormError(`Could not load options: ${err.message}`);
    return;
  }
  fillSelect($("q-os"), meta.os_types.map((o) => ({ code: o, label: o })));
  fillSelect($("q-eip-type"), meta.eip_types);
  fillSelect($("q-billing"), meta.billing_modes);
  fillSelect($("q-period-type"), meta.period_types);
  // Vacío ya no es "sin elegir" sino "propósito general": el backend resuelve
  // "" a GPSSD, así que el placeholder es una opción válida y no bloquea.
  fillSelect($("q-sysdisk-type"), meta.volume_types, "General purpose (default)", true);
  $("q-sysdisk-gb").value = meta.default_system_disk_gb ?? 40;
  syncPeriodFields();
}

function fillSelect(sel, options, placeholder, elegible) {
  if (!sel) return;
  const head = placeholder
    ? `<option value=""${elegible ? "" : " disabled"} selected>${esc(placeholder)}</option>`
    : "";
  sel.innerHTML = head + options
    .map((o) => `<option value="${esc(o.code)}">${esc(o.label)}</option>`)
    .join("");
}

/** Modo de elección de máquina. Los dos campos son excluyentes a propósito:
 *  si estuvieran los dos visibles habría que explicar cuál gana. */
function setMode(specs) {
  $("q-mode-specs").classList.toggle("is-on", specs);
  $("q-mode-flavor").classList.toggle("is-on", !specs);
  $("q-mode-specs").setAttribute("aria-checked", String(specs));
  $("q-mode-flavor").setAttribute("aria-checked", String(!specs));
  $("q-specs-fields").hidden = !specs;
  $("q-specs-hint").hidden = !specs;
  $("q-flavor-field").hidden = specs;
  showFormError("");
}

function syncPeriodFields() {
  $("q-period-fields").hidden = $("q-billing").value !== "prepaid";
}

// --- Discos de datos -----------------------------------------------------

function addDiskRow() {
  if (!meta) return;
  const box = $("q-data-disks");
  const id = `qd-${diskRows++}`;
  const row = document.createElement("div");
  row.className = "quote-disk-row";
  row.dataset.diskRow = id;
  row.innerHTML = `
    <select class="quote-input" data-disk-type aria-label="Data disk type">
      <option value="" disabled selected>Choose a type…</option>
      ${meta.volume_types.map((o) => `<option value="${esc(o.code)}">${esc(o.label)}</option>`).join("")}
    </select>
    <input class="quote-input" data-disk-gb type="number" min="1" value="100" aria-label="Data disk size in GB">
    <button type="button" class="quote-mini-btn quote-disk-del" data-disk-del aria-label="Remove disk">Remove</button>`;
  row.querySelector("[data-disk-del]").addEventListener("click", () => {
    row.remove();
    syncNoDisks();
  });
  box.appendChild(row);
  syncNoDisks();
}

function syncNoDisks() {
  $("q-no-disks").hidden = $("q-data-disks").children.length > 0;
}

function readDataDisks() {
  return [...$("q-data-disks").querySelectorAll("[data-disk-row]")].map((row) => ({
    type: row.querySelector("[data-disk-type]").value,
    size_gb: Number(row.querySelector("[data-disk-gb]").value),
  }));
}

// --- Cotizar -------------------------------------------------------------

// Qué modo está activo. Por specs es el default: el que cotiza piensa en
// "4 vCPU y 8 GB", no en "s6.xlarge.2".
function porSpecs() {
  return $("q-mode-specs").classList.contains("is-on");
}

function buildBody() {
  const body = {
    region: $("q-region").value.trim(),
    qty: Number($("q-qty").value),
    os_type: $("q-os").value,
    system_disk: { type: $("q-sysdisk-type").value, size_gb: Number($("q-sysdisk-gb").value) },
    data_disks: readDataDisks(),
    billing_mode: $("q-billing").value,
    name: $("q-name").value.trim() || "ECS quote",
  };
  // O el flavor, o los specs — nunca los dos: el backend le da prioridad al
  // flavor y mandar ambos haría que el selector de vCPU no hiciera nada.
  if (porSpecs()) {
    body.vcpus = Number($("q-vcpus").value);
    body.ram_gb = Number($("q-ram").value);
  } else {
    body.flavor = $("q-flavor").value.trim();
  }
  // Sin el checkbox no se manda el campo: la línea de EIP no existe, no vale 0.
  if ($("q-eip-on").checked) {
    body.eip_mbps = Number($("q-eip-mbps").value);
    body.eip_type = $("q-eip-type").value;
  }
  if (body.billing_mode === "prepaid") {
    body.period_type = Number($("q-period-type").value);
    body.period_num = Number($("q-period-num").value);
  }
  return body;
}

function showFormError(msg) {
  const el = $("q-form-error");
  el.textContent = msg;
  el.hidden = !msg;
}

async function runQuote() {
  if (porSpecs()) {
    if (!Number($("q-vcpus").value) || !Number($("q-ram").value)) {
      showFormError("Set vCPU and RAM, or switch to picking a flavor code.");
      return;
    }
  } else if (!$("q-flavor").value.trim()) {
    showFormError("Type a flavor code, or switch to picking by vCPU and RAM.");
    return;
  }
  const bad = [...$("q-data-disks").querySelectorAll("[data-disk-type]")].find((s) => !s.value);
  if (bad) {
    showFormError("One of the data disks has no type selected.");
    return;
  }
  showFormError("");
  const btn = $("q-submit");
  btn.disabled = true;
  btn.textContent = "Pricing…";
  try {
    lastBody = buildBody();
    lastResult = await api("/quote", { method: "POST", body: JSON.stringify(lastBody) });
    renderResult(lastResult);
  } catch (err) {
    showFormError(err.message.replace(/^HTTP \d+: /, ""));
  } finally {
    btn.disabled = false;
    btn.textContent = "Quote";
  }
}

// --- Render --------------------------------------------------------------

function renderResult(res) {
  $("q-empty").hidden = true;
  $("q-output").hidden = false;
  $("q-save-status").textContent = "";

  renderSourceBadge(res.source);
  renderPick(res.flavor_choice);
  renderTotals(res);
  renderLines(res.lines);
  renderWarnings(res.warnings);
}

// Una fuente por valor de `source`: "catalog_db" es el snapshot local de
// BSS (precio de cuenta, sin rating en vivo) y no es lo mismo que el catálogo
// de lista, que sólo cubre cómputo. Antes ambos caían en "offline catalog".
const SOURCE_BADGE = {
  bss: ["is-bss", "Priced by BSS rating",
    "Real price for this account, including contract discount."],
  catalog_db: ["is-bss", "Priced by BSS catalog snapshot",
    "Account price as of the last catalog scrape. No live rating."],
  catalog: ["is-catalog", "Priced by offline catalog",
    "List price. Covers compute only — no disk or bandwidth prices."],
  mixed: ["is-catalog", "Mixed price sources",
    "Lines come from different sources; check each line."],
};

function renderSourceBadge(source) {
  const el = $("quote-source");
  const [cls, text, title] = SOURCE_BADGE[source] || SOURCE_BADGE.catalog;
  el.hidden = false;
  // El estado no se comunica sólo por color: el badge dice qué fuente es.
  el.className = `quote-source-badge ${cls}`;
  el.textContent = text;
  el.title = title;
}

/** Qué flavor eligió el backend y qué descartó.
 *
 *  Lo descartado importa tanto como lo elegido: una burstable puede salir cinco
 *  veces menos, y quien cotiza tiene derecho a saber que existía y por qué no
 *  se la dimos. Sin esto el cotizador parece caro sin explicación.
 */
function renderPick(pick) {
  const box = $("q-pick");
  if (!box) return;
  if (!pick || !pick.chosen) { box.innerHTML = ""; box.hidden = true; return; }
  box.hidden = false;
  const c = pick.chosen;
  const fila = (x) => `<li>
      <span class="mono">${esc(x.flavor)}</span>
      <span class="quote-pick-specs">${x.vcpus} vCPU, ${x.ram_gb} GB</span>
      <span class="quote-pick-price mono">${x.hourly == null ? "—" : unitPrice(x.hourly)}</span>
      ${x.caveat ? `<span class="quote-pick-why">${esc(x.caveat)}</span>` : ""}
    </li>`;
  const alt = (pick.alternatives || []).slice(0, 3);
  const desc = (pick.rejected || []).slice(0, 3);
  box.innerHTML = `
    <div class="quote-pick-head">
      <span class="quote-pick-label">Flavor chosen</span>
      <span class="quote-pick-name mono">${esc(c.flavor)}</span>
      <span class="quote-pick-specs">${c.vcpus} vCPU, ${c.ram_gb} GB</span>
      ${pick.exact ? "" : `<span class="quote-pick-tag">bigger than asked</span>`}
    </div>
    ${(pick.notes || []).map((n) => `<p class="quote-pick-note">${esc(n)}</p>`).join("")}
    ${alt.length ? `<div class="quote-pick-list">
      <div class="quote-pick-list-head">Also considered</div>
      <ul>${alt.map(fila).join("")}</ul>
    </div>` : ""}
    ${desc.length ? `<div class="quote-pick-list">
      <div class="quote-pick-list-head">Not used</div>
      <ul>${desc.map(fila).join("")}</ul>
    </div>` : ""}`;
}

function renderTotals(res) {
  const entries = Object.entries(res.totals || {});
  const mode = (meta?.billing_modes || []).find((m) => m.code === res.billing_mode);
  if (!entries.length) {
    $("q-totals").innerHTML = `<p class="quote-no-total">Nothing could be priced. See the notes below.</p>`;
    return;
  }
  // El encabezado de la columna sigue al modo: en prepago anual el importe es
  // el del año, no un mensual.
  const head = $("q-amount-head");
  if (head) head.textContent = res.period_label || "Monthly";
  $("q-totals").innerHTML = entries.map(([cur, total]) => `
    <div class="quote-total">
      <span class="quote-total-label">${esc(res.period_label || "Monthly")} total</span>
      <span class="quote-total-value">${money(total)}<span class="quote-total-cur">${esc(cur)}</span></span>
      <span class="quote-total-meta">
        <span>${esc(mode?.label || res.billing_mode)}</span>
        <span>${res.priced_count} of ${res.priced_count + res.unpriced_count} items priced</span>
      </span>
    </div>`).join("");
}

function renderLines(lines) {
  $("q-lines").innerHTML = (lines || []).map((ln) => {
    const priced = ln.amount !== null && ln.amount !== undefined;
    const size = ln.size == null ? "—" : `${ln.size} ${UNIT[ln.kind] || ""}`;
    return `<tr class="${priced ? "" : "is-unpriced"}">
      <td><span class="quote-svc">${esc(SERVICE_LABEL[ln.kind] || ln.kind)}</span></td>
      <td class="quote-item">${esc(ln.label || "")}${priced ? "" :
        `<span class="quote-unpriced-tag">not priced</span>`}</td>
      <td class="mono">${esc(ln.spec)}</td>
      <td class="num mono">${ln.qty}</td>
      <td class="num mono">${esc(size)}</td>
      <td class="num mono">${unitPrice(ln.unit_price)}</td>
      <td class="num mono strong">${money(ln.amount)}</td>
    </tr>`;
  }).join("");
}

function renderWarnings(warnings) {
  const box = $("q-warnings");
  if (!warnings || !warnings.length) { box.innerHTML = ""; box.hidden = true; return; }
  box.hidden = false;
  box.innerHTML = `<div class="quote-notes">
    <div class="quote-notes-head">Notes</div>
    <ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>
  </div>`;
}

// --- Guardar y exportar --------------------------------------------------

async function saveQuote() {
  if (!lastBody) return;
  const status = $("q-save-status");
  status.textContent = "Saving…";
  try {
    const body = { ...lastBody, name: $("q-name").value.trim() || "ECS quote" };
    const res = await api("/quote?save=true", { method: "POST", body: JSON.stringify(body) });
    lastResult = res;
    status.textContent = `Saved as #${res.id}`;
    if (!$("quote-saved").hidden) await loadSaved();
  } catch (err) {
    status.textContent = `Could not save: ${err.message.replace(/^HTTP \d+: /, "")}`;
  }
}

/** Descarga el xlsx. No usa api() porque la respuesta es binaria, no JSON.
 *  Exportada: el chat baja la cotización que cotizó el agente con la misma
 *  función — el endpoint pide el bearer, así que un <a href> devolvería 401. */
export async function downloadXlsx(url, opts, filename) {
  const res = await fetch(url, {
    ...opts,
    headers: authHeaders({ "Content-Type": "application/json", ...(opts.headers || {}) }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const blob = await res.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(a.href);
}

async function exportQuote() {
  if (!lastBody) return;
  const status = $("q-save-status");
  status.textContent = "Building the file…";
  try {
    const body = { ...lastBody, name: $("q-name").value.trim() || "ECS quote" };
    await downloadXlsx("/api/quote/export.xlsx", { method: "POST", body: JSON.stringify(body) },
                       `${body.name}.xlsx`);
    status.textContent = "Downloaded.";
  } catch (err) {
    status.textContent = `Export failed: ${err.message}`;
  }
}

// --- Cotizaciones guardadas ----------------------------------------------

async function toggleSaved() {
  const panel = $("quote-saved");
  panel.hidden = !panel.hidden;
  if (!panel.hidden) await loadSaved();
}

async function loadSaved() {
  const box = $("quote-saved-list");
  box.innerHTML = `<p class="muted">Loading…</p>`;
  try {
    const { items } = await api("/quote");
    if (!items.length) { box.innerHTML = `<p class="muted">No saved quotes yet.</p>`; return; }
    box.innerHTML = items.map(savedRow).join("");
    box.querySelectorAll("[data-q-export]").forEach((b) =>
      b.addEventListener("click", () => downloadSaved(b.dataset.qExport, b.dataset.qName)));
    box.querySelectorAll("[data-q-del]").forEach((b) =>
      b.addEventListener("click", () => deleteSaved(b.dataset.qDel)));
  } catch (err) {
    box.innerHTML = `<p class="muted">Error: ${esc(err.message)}</p>`;
  }
}

function savedRow(q) {
  const totals = Object.entries(q.totals || {});
  const amount = totals.length
    ? totals.map(([c, v]) => `<span>${money(v)} ${esc(c)}</span>`).join("")
    : "not priced";
  const when = q.created_at ? new Date(q.created_at).toLocaleDateString() : "";
  return `<div class="quote-saved-row">
    <div class="quote-saved-main">
      <span class="quote-saved-name">${esc(q.name)}</span>
      <span class="quote-saved-meta mono">
        <span>${esc(q.region)}</span><span>${esc(q.source)}</span><span>${esc(when)}</span>
      </span>
    </div>
    <span class="quote-saved-amount mono">${amount}</span>
    <div class="quote-saved-btns">
      <button class="quote-mini-btn" data-q-export="${q.id}" data-q-name="${esc(q.name)}">Excel</button>
      <button class="quote-mini-btn" data-q-del="${q.id}">Delete</button>
    </div>
  </div>`;
}

async function downloadSaved(id, name) {
  try {
    await downloadXlsx(`/api/quote/${id}/export.xlsx`, { method: "GET" }, `${name || "quote"}.xlsx`);
  } catch (err) {
    alert(`Export failed: ${err.message}`);
  }
}

async function deleteSaved(id) {
  try {
    await api(`/quote/${id}`, { method: "DELETE" });
    await loadSaved();
  } catch (err) {
    alert(`Could not delete: ${err.message}`);
  }
}
