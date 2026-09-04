// Helpers de DOM y render básico.
export function esc(str) {
  const d = document.createElement("div");
  d.textContent = str == null ? "" : str;
  return d.innerHTML;
}

export function truncate(str, max) {
  return str.length > max ? str.slice(0, max) + "..." : str;
}

export function scrollToBottom() {
  const container = document.getElementById("messages");
  container.scrollTop = container.scrollHeight;
}

export function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

/** Render markdown mínimo: **bold**, `code`, saltos de línea. */
export function renderContent(text) {
  let html = esc(text);
  html = html.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/`(.+?)`/g, "<code>$1</code>");
  html = html.replace(/\n/g, "<br>");
  return html;
}

/** Resuelve una variable CSS a su valor computado (para Chart.js). */
export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
