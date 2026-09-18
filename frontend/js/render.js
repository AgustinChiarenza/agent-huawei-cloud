import { state } from "./state.js";
import { esc, renderContent, scrollToBottom } from "./dom.js";
import { showTfActionBar } from "./terraform.js";
import { file as fileIcon, pencil, download } from "./icons.js";
import { downloadXlsx } from "./quote.js?v=4";

/** Agrega un mensaje al contenedor. Devuelve el elemento creado. */
/**
 * @param {object} [opts]
 * @param {string[]} [opts.tools] Herramientas que corrieron en el turno. Si
 *   viene (aunque sea vacío) se muestra la procedencia al pie; si no viene,
 *   no se sabe y no se dice nada (p. ej. el placeholder "Pensando...").
 * @param {object[]} [opts.quotes] Cotizaciones del turno (ver appendQuoteCard):
 *   cada una va como tarjeta de descarga debajo del mensaje.
 */
export function appendMessage(role, content, opts = {}) {
  const container = document.getElementById("messages");
  const div = document.createElement("div");
  div.className = `msg ${role}`;

  if (role === "assistant") {
    const { html, files } = renderContentWithFiles(content);
    div.innerHTML = html;

    const hasFiles = !!files && Object.keys(files).length > 0;
    if (hasFiles) {
      state.tfFiles = { ...state.tfFiles, ...files };
      state.tfConversationId = state.currentConversationId;
      showTfActionBar();
    }
    if (Array.isArray(opts.tools)) appendProvenance(div, opts.tools, hasFiles);
  } else {
    div.textContent = content;
  }

  container.appendChild(div);
  for (const q of opts.quotes || []) appendQuoteCard(q);
  scrollToBottom();
  return div;
}

/** Tarjeta de descarga de una cotización que hizo el agente.
 *
 *  Recibe la forma del evento `quote_ready` del stream, que es la misma que
 *  `MessageOut.quotes` al recargar: la tarjeta se ve igual en vivo y al volver
 *  a la conversación. El endpoint del Excel pide el bearer, así que un link
 *  común devolvería 401: la descarga va por fetch con auth, igual que en la
 *  vista del cotizador.
 */
const QUOTE_SOURCE_LABEL = {
  bss: "Priced with your account rate",
  catalog_db: "Priced with the BSS catalog snapshot",
  catalog: "Priced with the list catalog",
};

export function quoteCardText(ev) {
  const totales = Object.entries(ev.totals || {});
  const monto = totales.length
    ? totales.map(([cur, val]) => `${cur} ${Number(val).toFixed(2)}`).join(" + ")
    : "no priced lines";
  return {
    name: ev.name || "Quote",
    total: monto,
    source: QUOTE_SOURCE_LABEL[ev.source] || "Mixed price sources",
  };
}

export function appendQuoteCard(ev) {
  const { name, total, source } = quoteCardText(ev);
  const div = document.createElement("div");
  div.className = "msg quote-card";
  div.innerHTML = `
    <div class="quote-card-head">
      <span class="quote-card-name">${esc(name)}</span>
      <span class="quote-card-total">${esc(total)}</span>
    </div>
    <div class="quote-card-foot">
      <span class="quote-card-source">${esc(source)}</span>
      <button type="button" class="quote-card-btn">Download .xlsx</button>
    </div>`;

  const btn = div.querySelector(".quote-card-btn");
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    const antes = btn.textContent;
    btn.textContent = "Building the file…";
    try {
      await downloadXlsx(ev.url, { method: "GET" }, `${name}.xlsx`);
      btn.textContent = "Downloaded";
    } catch (err) {
      btn.textContent = `Failed: ${err.message}`;
    } finally {
      btn.disabled = false;
      setTimeout(() => { btn.textContent = antes; }, 4000);
    }
  });

  document.getElementById("messages").appendChild(div);
  scrollToBottom();
  return div;
}

/** De dónde salió una respuesta.
 *
 *  Pasó en producción: el modelo contestó un gasto de "diciembre 2025" con
 *  desglose por servicio sin haber corrido ninguna herramienta, y en el chat
 *  esa respuesta se veía igual que una que sí vino de BSS. El pie dice qué
 *  corrió; y si no corrió nada, lo dice también — es el caso que importa.
 */
const TOOL_LABELS = {
  consultar_finops: "Facturación (BSS)",
  consultar_inventario: "Inventario de la cuenta",
  estimar_costo_plan: "Estimación del plan",
};

function toolLabel(name) {
  if (TOOL_LABELS[name]) return TOOL_LABELS[name];
  if (name.startsWith("cotizar_")) return "Cotizador";
  if (name.startsWith("bss_") || name.startsWith("finops_")) return "Facturación (BSS)";
  return name;
}

/** Texto del pie, o "" si no corresponde mostrarlo (Terraform generado: el
 *  modelo escribe código, no hay dato de la cuenta que verificar). */
export function provenanceText(tools, hasFiles = false) {
  const labels = [...new Set((tools || []).map(toolLabel))];
  if (labels.length) return `Fuentes: ${labels.join(", ")}`;
  if (hasFiles) return "";
  return "Sin herramientas: lo contestó el modelo, sin datos de la cuenta";
}

export function appendProvenance(div, tools, hasFiles = false) {
  const text = provenanceText(tools, hasFiles);
  if (!text || !div) return;
  const foot = document.createElement("div");
  foot.className = `msg-provenance ${(tools || []).length ? "is-tooled" : "is-untooled"}`;
  foot.textContent = text;
  div.appendChild(foot);
}

/**
 * Renderiza contenido del assistant, extrayendo marcadores
 * <<<FILE:name>>> ... <<<ENDFILE>>> en tarjetas descargables.
 */
export function renderContentWithFiles(rawText) {
  const files = {};
  const FILE_REGEX = /<<<FILE:(.+?)>>>\s*\n([\s\S]*?)<<<ENDFILE>>>/g;

  let match;
  const segments = [];
  let lastIndex = 0;

  while ((match = FILE_REGEX.exec(rawText)) !== null) {
    if (match.index > lastIndex) {
      segments.push({ type: "text", content: rawText.slice(lastIndex, match.index) });
    }
    const filename = match[1].trim();
    const content = match[2].trim();
    files[filename] = content;
    segments.push({ type: "file", filename, content });
    lastIndex = match.index + match[0].length;
  }

  if (lastIndex < rawText.length) {
    segments.push({ type: "text", content: rawText.slice(lastIndex) });
  }

  if (Object.keys(files).length === 0) {
    return { html: renderContent(rawText), files: {} };
  }

  // >3 archivos → tab bar en vez de apilar N bloques de código (anti-tell:
  // dashboard-by-numbers). ≤3 → cards inline como antes.
  const fileSegs = segments.filter((s) => s.type === "file");
  const useTabs = fileSegs.length > 3;

  let html = "";
  let tabsEmitted = false;
  for (const seg of segments) {
    if (seg.type === "text") {
      html += renderContent(seg.content);
    } else if (useTabs) {
      if (!tabsEmitted) { html += renderFileTabs(fileSegs); tabsEmitted = true; }
    } else {
      html += renderFileCard(seg.filename, seg.content);
    }
  }

  return { html, files };
}

/** Tab bar + paneles para >3 archivos TF. Cada panel guarda la card completa
 *  (id + .tf-file-code + botones) para que editTfFile/downloadTfFile sigan
 *  encontrándola por id; sólo el panel activo se muestra. */
function renderFileTabs(fileSegs) {
  const tabs = fileSegs.map((s, i) =>
    `<button class="tf-file-tab${i === 0 ? " active" : ""}" data-tf-tab="${esc(s.filename)}" type="button">${esc(s.filename)}</button>`).join("");
  const panels = fileSegs.map((s, i) =>
    `<div class="tf-file-panel${i === 0 ? " active" : ""}" data-tf-panel="${esc(s.filename)}">${renderFileCard(s.filename, s.content)}</div>`).join("");
  return `<div class="tf-file-tabbed"><div class="tf-file-tabs">${tabs}</div><div class="tf-file-tab-panels">${panels}</div></div>`;
}

/** Tarjeta de archivo con sintaxis HCL + botones descargar/editar. */
export function renderFileCard(filename, content) {
  const lines = content.split("\n").length;
  const size = new Blob([content]).size;
  const id = `tf-file-${filename.replace(/[^a-z0-9.]/gi, "-")}`;
  const highlighted = highlightHcl(content);

  return `
    <div class="tf-file-card" id="${id}">
      <div class="tf-file-header">
        <span class="tf-file-icon">${fileIcon(16)}</span>
        <span class="tf-file-name">${esc(filename)}</span>
        <span class="tf-file-meta">${lines} lines · ${size} bytes</span>
        <button class="tf-edit-btn" data-tf-edit="${esc(filename)}" title="Editar ${esc(filename)}">
          ${pencil(14)} Editar
        </button>
        <button class="tf-download-btn" data-tf-download="${esc(filename)}" title="Download ${esc(filename)}">
          ${download(14)} Download
        </button>
      </div>
      <pre class="tf-file-code"><code>${highlighted}</code></pre>
    </div>
  `;
}

/** Sintaxis HCL/Terraform básica.
 *
 * Un solo pase con regex combinada: cada token se consume una vez y se escapa
 * al emitirlo. Los pases encadenados de antes se pisaban entre sí — el pase de
 * strings matcheaba las comillas del `class="hcl-comment"` que acababa de emitir
 * el pase de comentarios y escupía markup roto:
 *   `<span class=<span class="hcl-string">"hcl-comment"</span>>#…</span>`
 */
const HCL_KEYWORDS = new Set([
  "resource", "data", "provider", "module", "variable", "output", "locals",
  "terraform", "required_providers", "required_version", "default",
  "description", "type", "value", "source", "version",
]);

const HCL_TOKEN = new RegExp(
  [
    "(?://|#)[^\\n]*",                                             // comentario
    '"(?:[^"\\\\]|\\\\.)*"',                                 // string
    "\\b(?:" + [...HCL_KEYWORDS].join("|") + ")\\b",             // keyword
    "\\b(?:huaweicloud_[a-z_]+|aws_[a-z_]+|google_[a-z_]+|azurerm_[a-z_]+)\\b",  // recurso
  ].join("|"),
  "g",
);

export function highlightHcl(code) {
  let out = "";
  let last = 0;
  for (const m of code.matchAll(HCL_TOKEN)) {
    const tok = m[0];
    out += esc(code.slice(last, m.index));
    let cls;
    if (tok.startsWith("//") || tok.startsWith("#")) cls = "hcl-comment";
    else if (tok.startsWith('"')) cls = "hcl-string";
    else if (HCL_KEYWORDS.has(tok)) cls = "hcl-keyword";
    else cls = "hcl-resource";
    out += `<span class="${cls}">${esc(tok)}</span>`;
    last = m.index + tok.length;
  }
  return out + esc(code.slice(last));
}
