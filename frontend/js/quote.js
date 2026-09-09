// =========================================================================
// Vista Quote — cotizador de ECS como paquete.
//
// Dos reglas del dominio que la UI tiene que hacer visibles, no esconder:
//
//   1. La EIP es opcional. Va detrás de un checkbox APAGADO por defecto. Una
//      ECS sin IP pública es un caso normal, así que la interfaz no puede
//      empujar a agregarle una: eso infla la cotización de quien no la pidió.
//   2. El disco de sistema no tiene tipo por defecto. El <select> arranca en un
//      placeholder deshabilitado y el submit no pasa hasta elegir: cada tipo
//      cuesta distinto por GB y asumir uno subcotiza o espanta.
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
  // El tipo de disco arranca SIN elegir: es una decisión de precio, no un default.
  fillSelect($("q-sysdisk-type"), meta.volume_types, "Choose a type…");
  $("q-sysdisk-gb").value = meta.default_system_disk_gb ?? 40;
  syncPeriodFields();
}

function fillSelect(sel, options, placeholder) {
  if (!sel) return;
  const head = placeholder
    ? `<option value="" disabled selected>${esc(placeholder)}</option>`
    : "";
  sel.innerHTML = head + options
    .map((o) => `<option value="${esc(o.code)}">${esc(o.label)}</option>`)
    .join("");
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

function buildBody() {
  const body = {
    region: $("q-region").value.trim(),
    flavor: $("q-flavor").value.trim(),
    qty: Number($("q-qty").value),
    os_type: $("q-os").value,
    system_disk: { type: $("q-sysdisk-type").value, size_gb: Number($("q-sysdisk-gb").value) },
    data_disks: readDataDisks(),
    billing_mode: $("q-billing").value,
    name: $("q-name").value.trim() || "ECS quote",
  };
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
  if (!$("q-sysdisk-type").value) {
    showFormError("Pick a system disk type — it changes the price.");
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
  renderTotals(res);
  renderLines(res.lines);
  renderWarnings(res.warnings);
}

function renderSourceBadge(source) {
  const el = $("quote-source");
  const isBss = source === "bss";
  el.hidden = false;
  // El estado no se comunica sólo por color: el badge dice qué fuente es.
  el.className = `quote-source-badge ${isBss ? "is-bss" : "is-catalog"}`;
  el.textContent = isBss ? "Priced by BSS rating" : "Priced by offline catalog";
  el.title = isBss
    ? "Real price for this account, including contract discount."
    : "List price. Covers compute only — no disk or bandwidth prices.";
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

/** Descarga el xlsx. No usa api() porque la respuesta es binaria, no JSON. */
async function downloadXlsx(url, opts, filename) {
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
