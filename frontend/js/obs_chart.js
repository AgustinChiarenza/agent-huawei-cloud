// =========================================================================
// Gráficos SVG del dashboard de observabilidad (hand-rolled, sin dependencias).
// Extraído de obs.js, que se había pasado de las 800 líneas del proyecto.
// =========================================================================
import { esc, fmt } from "./obs_format.js";

// --- SVG area chart (hand-rolled, sin dependencias) ---
// Area chart con curva suave (monotone cubic Hermite, anti-overshoot),
// gradiente, gridlines, ejes con min/max y marcas temporales, y punto live
// pulsante. Se mide al ancho real del contenedor (ResizeObserver) → sin
// distorsión de stroke ni de texto.
const CHART = { H: 150, PAD_L: 42, PAD_R: 14, PAD_T: 16, PAD_B: 22 };
let gradId = 0;
const chartRO = new ResizeObserver((entries) => {
  for (const e of entries) {
    const svg = e.target;
    if (svg.__pts) renderChartGeometry(svg, svg.__pts);
  }
});

/** Tangentes monotone (Fritsch-Carlson): suave pero sin rebotes fuera de rango. */
function smoothPath(pts) {
  const n = pts.length;
  if (n < 2) return "";
  if (n === 2) return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)} L ${pts[1].x.toFixed(1)} ${pts[1].y.toFixed(1)}`;
  const h = [], m = [];
  for (let i = 0; i < n - 1; i++) {
    h[i] = pts[i + 1].x - pts[i].x;
    m[i] = h[i] !== 0 ? (pts[i + 1].y - pts[i].y) / h[i] : 0;
  }
  const t = new Array(n);
  t[0] = m[0];
  t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) {
    if (m[i - 1] * m[i] <= 0) t[i] = 0;
    else {
      const w0 = 2 * h[i - 1] + h[i];
      const w1 = h[i - 1] + 2 * h[i];
      t[i] = (w0 + w1) / (w0 / m[i - 1] + w1 / m[i]);
    }
  }
  let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const hh = h[i];
    const cp1x = pts[i].x + hh / 3, cp1y = pts[i].y + t[i] * hh / 3;
    const cp2x = pts[i + 1].x - hh / 3, cp2y = pts[i + 1].y - t[i + 1] * hh / 3;
    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)} ${cp2x.toFixed(1)} ${cp2y.toFixed(1)} ${pts[i + 1].x.toFixed(1)} ${pts[i + 1].y.toFixed(1)}`;
  }
  return d;
}

function buildGeom(points, W) {
  const { H, PAD_L, PAD_R, PAD_T, PAD_B } = CHART;
  const pw = Math.max(1, W - PAD_L - PAD_R);
  const ph = Math.max(1, H - PAD_T - PAD_B);
  const xs = points.map((p) => p.t);
  const ys = points.map((p) => Number(p.avg));
  const xMin = Math.min(...xs), xMax = Math.max(...xs);
  const yMin = Math.min(...ys), yMax = Math.max(...ys);
  const yRange = (yMax - yMin) || Math.abs(yMax) || 1;
  const yLo = yMin - yRange * 0.12;
  const yHi = yMax + yRange * 0.12;
  const sx = (t) => PAD_L + ((t - xMin) / (xMax - xMin || 1)) * pw;
  const sy = (v) => PAD_T + ((yHi - v) / (yHi - yLo || 1)) * ph;
  const pts = points.map((p) => ({ x: sx(p.t), y: sy(Number(p.avg)) }));
  const line = smoothPath(pts);
  const baseY = H - PAD_B;
  const first = pts[0], last = pts[pts.length - 1];
  const area = line ? `${line} L ${last.x.toFixed(1)} ${baseY} L ${first.x.toFixed(1)} ${baseY} Z` : "";
  const grid = [
    { y: PAD_T, v: yHi },
    { y: PAD_T + ph / 2, v: (yHi + yLo) / 2 },
    { y: baseY, v: yLo },
  ];
  return { area, line, dot: last, grid, xMin, xMax };
}

export function svgChart() {
  const id = `obsGrad${gradId++}`;
  return `<svg class="obs-spark" viewBox="0 0 320 ${CHART.H}" role="img" aria-label="gráfico de métrica">
    <defs>
      <linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" class="obs-grad-top"/>
        <stop offset="100%" class="obs-grad-bot"/>
      </linearGradient>
    </defs>
    <g class="obs-grid"></g>
    <path class="obs-area" fill="url(#${id})"/>
    <path class="obs-line"/>
    <circle class="obs-dot-pulse" r="3.2"/>
    <circle class="obs-dot" r="3.2"/>
    <g class="obs-axis"></g>
  </svg>`;
}

function renderChartGeometry(svg, points) {
  const { H, PAD_L, PAD_R } = CHART;
  const pts = (points || []).filter((p) => p.avg != null && Number.isFinite(+p.avg));
  const W = svg.clientWidth || svg.parentElement?.clientWidth || 320;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const area = svg.querySelector(".obs-area");
  const line = svg.querySelector(".obs-line");
  const grid = svg.querySelector(".obs-grid");
  const axis = svg.querySelector(".obs-axis");
  const dot = svg.querySelector(".obs-dot");
  const dotPulse = svg.querySelector(".obs-dot-pulse");
  if (pts.length < 2) {
    area?.removeAttribute("d");
    line?.removeAttribute("d");
    dot?.setAttribute("opacity", "0");
    dotPulse?.setAttribute("opacity", "0");
    if (grid) grid.innerHTML = "";
    if (axis) axis.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" class="obs-empty">sin datos</text>`;
    return;
  }
  const g = buildGeom(pts, W);
  area?.setAttribute("d", g.area);
  line?.setAttribute("d", g.line);
  for (const c of [dot, dotPulse]) {
    if (!c) continue;
    c.setAttribute("cx", g.dot.x.toFixed(1));
    c.setAttribute("cy", g.dot.y.toFixed(1));
    c.setAttribute("opacity", "1");
  }
  if (grid) {
    grid.innerHTML = g.grid.map((gr) =>
      `<line x1="${PAD_L}" y1="${gr.y.toFixed(1)}" x2="${(W - PAD_R).toFixed(1)}" y2="${gr.y.toFixed(1)}" class="obs-gridline"/>`).join("");
  }
  if (axis) {
    const tFmt = (t) => new Date(t).toLocaleTimeString("es", { hour: "2-digit", minute: "2-digit" });
    const top = g.grid[0], bot = g.grid[2];
    axis.innerHTML =
      `<text x="${PAD_L - 6}" y="${(top.y + 3).toFixed(1)}" text-anchor="end" class="obs-axis-y">${fmt(top.v)}</text>` +
      `<text x="${PAD_L - 6}" y="${(bot.y + 3).toFixed(1)}" text-anchor="end" class="obs-axis-y">${fmt(bot.v)}</text>` +
      `<text x="${PAD_L}" y="${(H - 6).toFixed(1)}" text-anchor="start" class="obs-axis-x">${esc(tFmt(g.xMin))}</text>` +
      `<text x="${(W - PAD_R).toFixed(1)}" y="${(H - 6).toFixed(1)}" text-anchor="end" class="obs-axis-x">${esc(tFmt(g.xMax))}</text>`;
  }
}

/** Vincula cada svg recién creado: mide ancho, pinta geometría y observa resize. */
export function attachCharts(box, metrics) {
  box.querySelectorAll(".obs-spark").forEach((svg) => {
    const card = svg.closest(".obs-metric-card");
    const m = metrics.find((mm) => mm.metric_name === card?.dataset.metricName);
    const pts = (m?.points || []).filter((p) => p.avg != null);
    svg.__pts = pts;
    renderChartGeometry(svg, pts);
    chartRO.observe(svg);
  });
}

/** Actualiza un SVG existente in-place (sin tear-down). */
export function updateSpark(svg, points) {
  svg.__pts = points;
  renderChartGeometry(svg, points);
}
