// =========================================================================
// Iconos SVG inline — reemplazo de emojis. stroke=currentColor, viewBox 24.
// Cada fn devuelve un string SVG listo para innerHTML. size en px.
// =========================================================================

const S = (size, inner, opts = {}) => {
  const cls = opts.class ? ` class="${opts.class}"` : "";
  const fill = opts.fill ? ` fill="${opts.fill}"` : ' fill="none"';
  const sw = opts.strokeWidth ? ` stroke-width="${opts.strokeWidth}"` : ' stroke-width="1.75"';
  // Decorativos: aria-hidden + no foco. Icon buttons llevan aria-label en el botón.
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24"${fill} stroke="currentColor"${sw} stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"${cls}>${inner}</svg>`;
};

// Mark Terraform: dos chevrons apilados (señal de capas/infra).
export const tfMark = (size = 20, o) =>
  S(size, '<path d="M12 3l8 4.5-8 4.5-8-4.5z" opacity="0.55"/><path d="M12 12l8 4.5-8 4.5-8-4.5z"/>', { ...o, fill: "none" });

// IaC / layers
export const iac = (size = 20, o) =>
  S(size, '<path d="M12 3l9 5-9 5-9-5 9-5z"/><path d="M3 13l9 5 9-5"/><path d="M3 17l9 5 9-5" opacity="0.5"/>', o);

// Observabilidad / activity pulse
export const obs = (size = 20, o) =>
  S(size, '<path d="M3 12h3l2-6 4 14 2-8h7"/>', o);

// Solución / book
export const solution = (size = 20, o) =>
  S(size, '<path d="M4 5a2 2 0 0 1 2-2h6v17H6a2 2 0 0 0-2 2z"/><path d="M20 5a2 2 0 0 0-2-2h-6v17h6a2 2 0 0 1 2 2z"/>', o);

export const file = (size = 20, o) =>
  S(size, '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>', o);

export const pencil = (size = 20, o) =>
  S(size, '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4z"/>', o);

export const download = (size = 20, o) =>
  S(size, '<path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M5 21h14"/>', o);

export const play = (size = 20, o) =>
  S(size, '<polygon points="6 4 20 12 6 20 6 4" fill="currentColor" stroke="none"/>', o);

export const check = (size = 20, o) =>
  S(size, '<path d="M20 6L9 17l-5-5"/>', o);

export const trash = (size = 20, o) =>
  S(size, '<path d="M3 6h18"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/>', o);

export const lock = (size = 20, o) =>
  S(size, '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>', o);

export const bolt = (size = 20, o) =>
  S(size, '<polygon points="13 2 4 14 11 14 10 22 19 10 12 10 13 2" fill="currentColor" stroke="none"/>', o);

export const wrench = (size = 20, o) =>
  S(size, '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.6 2.6-2.1-2.1z"/>', o);

export const shield = (size = 20, o) =>
  S(size, '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>', o);

export const cloud = (size = 20, o) =>
  S(size, '<path d="M7 18a4 4 0 0 1 0-8 5 5 0 0 1 9.6-1.5A3.5 3.5 0 0 1 17 18z"/>', o);

export const refresh = (size = 20, o) =>
  S(size, '<path d="M21 12a9 9 0 1 1-3-6.7"/><path d="M21 4v5h-5"/>', o);

export const chevron = (size = 20, o) =>
  S(size, '<polyline points="6 9 12 15 18 9"/>', o);

export const spinner = (size = 20, o) =>
  S(size, '<path d="M12 3a9 9 0 1 0 9 9" class="icon-spin"/>', o);

export const x = (size = 20, o) =>
  S(size, '<path d="M6 6l12 12M18 6L6 18"/>', o);

export const warn = (size = 20, o) =>
  S(size, '<path d="M12 3l10 18H2z"/><path d="M12 10v5"/><circle cx="12" cy="18" r="0.6" fill="currentColor" stroke="none"/>', o);

// Pequeña animación de spin para el spinner.
export const SPIN_CSS = `<style>@keyframes icon-spin{to{transform:rotate(360deg)}}.icon-spin{transform-box:fill-box;transform-origin:center;animation:icon-spin 0.8s linear infinite}</style>`;
