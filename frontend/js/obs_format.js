// =========================================================================
// Helpers de formato y placeholders del dashboard de observabilidad.
// Módulo hoja: no importa nada del resto del front.
// =========================================================================
export function fmt(n) { return Number(n).toLocaleString("es", { maximumFractionDigits: 2 }); }
export function esc(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }

/** Skeleton de carga coherente con las superficies (shimmer sobre .obs-card-val). */
export function skeletonCards(n) {
  return Array.from({ length: n }, () =>
    '<div class="obs-skeleton"><div class="obs-card-val">000</div></div>').join("");
}
