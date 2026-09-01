import { state } from "./state.js";
import { esc, renderContent, scrollToBottom } from "./dom.js";
import { showTfActionBar } from "./terraform.js";
import { file as fileIcon, pencil, download } from "./icons.js";

/** Agrega un mensaje al contenedor. Devuelve el elemento creado. */
export function appendMessage(role, content) {
  const container = document.getElementById("messages");
  const div = document.createElement("div");
  div.className = `msg ${role}`;

  if (role === "assistant") {
    const { html, files } = renderContentWithFiles(content);
    div.innerHTML = html;

    if (files && Object.keys(files).length > 0) {
      state.tfFiles = { ...state.tfFiles, ...files };
      state.tfConversationId = state.currentConversationId;
      showTfActionBar();
    }
  } else {
    div.textContent = content;
  }

  container.appendChild(div);
  scrollToBottom();
  return div;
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

  let html = "";
  for (const seg of segments) {
    if (seg.type === "text") {
      html += renderContent(seg.content);
    } else {
      html += renderFileCard(seg.filename, seg.content);
    }
  }

  return { html, files };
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

/** Sintaxis HCL/Terraform básica. */
export function highlightHcl(code) {
  let html = esc(code);
  html = html.replace(/(\/\/|#).*$/gm, '<span class="hcl-comment">$&</span>');
  html = html.replace(/"([^"\\]|\\.)*"/g, '<span class="hcl-string">$&</span>');
  html = html.replace(/\b(resource|data|provider|module|variable|output|locals|terraform|required_providers|required_version|default|description|type|value|source|version)\b/g, '<span class="hcl-keyword">$&</span>');
  html = html.replace(/\b(huaweicloud_[a-z_]+|aws_[a-z_]+|google_[a-z_]+|azurerm_[a-z_]+)\b/g, '<span class="hcl-resource">$&</span>');
  return html;
}
