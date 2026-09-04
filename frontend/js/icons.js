// =========================================================================
// Iconos SVG — sprite unificado (Lucide-style <symbol> + <use>).
// Una definición por ícono inyectada una sola vez en el DOM; cada fn devuelve
// un <svg><use href="#ico-NAME"/></svg> del tamaño pedido. stroke=currentColor,
// viewBox 24, aria-hidden + focusable="false" (decorativos).
// API idéntica a la versión inline: cada fn es (size = 20, opts?) → string.
// =========================================================================

const SPRITE_ID = "iac-icon-sprite";

// Definiciones: name → inner markup. Los atributos de presentación por-elemento
// (fill="currentColor" stroke="none" en play/bolt/warn, opacity en tfMark)
// viven acá y se preservan a través del <use>.
const DEFS = {
  tfMark: '<path d="M12 3l8 4.5-8 4.5-8-4.5z" opacity="0.55"/><path d="M12 12l8 4.5-8 4.5-8-4.5z"/>',
  iac: '<path d="M12 3l9 5-9 5-9-5 9-5z"/><path d="M3 13l9 5 9-5"/><path d="M3 17l9 5 9-5" opacity="0.5"/>',
  obs: '<path d="M3 12h3l2-6 4 14 2-8h7"/>',
  solution: '<path d="M4 5a2 2 0 0 1 2-2h6v17H6a2 2 0 0 0-2 2z"/><path d="M20 5a2 2 0 0 0-2-2h-6v17h6a2 2 0 0 1 2 2z"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
  pencil: '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4z"/>',
  download: '<path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M5 21h14"/>',
  play: '<polygon points="6 4 20 12 6 20 6 4" fill="currentColor" stroke="none"/>',
  check: '<path d="M20 6L9 17l-5-5"/>',
  trash: '<path d="M3 6h18"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/>',
  lock: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
  bolt: '<polygon points="13 2 4 14 11 14 10 22 19 10 12 10 13 2" fill="currentColor" stroke="none"/>',
  wrench: '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.6 2.6-2.1-2.1z"/>',
  shield: '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
  cloud: '<path d="M7 18a4 4 0 0 1 0-8 5 5 0 0 1 9.6-1.5A3.5 3.5 0 0 1 17 18z"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-3-6.7"/><path d="M21 4v5h-5"/>',
  chevron: '<polyline points="6 9 12 15 18 9"/>',
  // spinner: la rotación va en el wrapper (class ico-spin), no en el path
  // interno — el CSS no penetra el shadow del <use>. Así anima siempre.
  spinner: '<path d="M12 3a9 9 0 1 0 9 9"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>',
  warn: '<path d="M12 3l10 18H2z"/><path d="M12 10v5"/><circle cx="12" cy="18" r="0.6" fill="currentColor" stroke="none"/>',
};

const SPIN_STYLE = `<style id="iac-icon-spin">@keyframes ico-spin{to{transform:rotate(360deg)}}.ico-spin{animation:ico-spin 0.8s linear infinite}</style>`;

/** Inyecta el sprite (una vez) en <body>. idempotente. */
function ensureSprite() {
  if (document.getElementById(SPRITE_ID)) return;
  const symbols = Object.entries(DEFS).map(([n, m]) =>
    `<symbol id="ico-${n}" viewBox="0 0 24 24">${m}</symbol>`).join("");
  const sprite = `<svg id="${SPRITE_ID}" aria-hidden="true" style="position:absolute;width:0;height:0;overflow:hidden">${symbols}</svg>`;
  document.body.insertAdjacentHTML("afterbegin", sprite);
  if (!document.getElementById("iac-icon-spin")) {
    document.head.insertAdjacentHTML("beforeend", SPIN_STYLE);
  }
}

const S = (size, name, opts = {}) => {
  ensureSprite();
  const sw = opts.strokeWidth ? opts.strokeWidth : 1.75;
  const cls = opts.class ? ` class="${opts.class}"` : "";
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${sw}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"${cls}><use href="#ico-${name}"/></svg>`;
};

// --- Exportes (API idéntica a la versión inline) ---
export const tfMark = (size = 20, o) => S(size, "tfMark", o);
export const iac = (size = 20, o) => S(size, "iac", o);
export const obs = (size = 20, o) => S(size, "obs", o);
export const solution = (size = 20, o) => S(size, "solution", o);
export const file = (size = 20, o) => S(size, "file", o);
export const pencil = (size = 20, o) => S(size, "pencil", o);
export const download = (size = 20, o) => S(size, "download", o);
export const play = (size = 20, o) => S(size, "play", o);
export const check = (size = 20, o) => S(size, "check", o);
export const trash = (size = 20, o) => S(size, "trash", o);
export const lock = (size = 20, o) => S(size, "lock", o);
export const bolt = (size = 20, o) => S(size, "bolt", o);
export const wrench = (size = 20, o) => S(size, "wrench", o);
export const shield = (size = 20, o) => S(size, "shield", o);
export const cloud = (size = 20, o) => S(size, "cloud", o);
export const refresh = (size = 20, o) => S(size, "refresh", o);
export const chevron = (size = 20, o) => S(size, "chevron", o);
export const spinner = (size = 20, o) => S(size, "spinner", { ...o, class: "ico-spin" });
export const x = (size = 20, o) => S(size, "x", o);
export const warn = (size = 20, o) => S(size, "warn", o);

// Deprecado: el spinner ahora anima vía .ico-spin inyectado por ensureSprite.
// Se conserva el export por compat con cualquier consumidor externo.
export const SPIN_CSS = SPIN_STYLE;
