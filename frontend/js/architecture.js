// =========================================================================
// Diagrama de arquitectura de la vista "How it works".
//
// El grafo viene del backend (`/api/architecture`) y no está escrito acá a
// propósito: los conteos de cada nodo se leen del código que describen, así
// que la página no puede quedar desactualizada sin que falle un test.
//
// Tres capas sobre el mismo canvas: un SVG con los carriles y las aristas, los
// nodos como botones posicionados encima, y abajo el recorrido guiado y el
// panel de detalle.
// =========================================================================
import { api } from "./api.js";
import { esc } from "./dom.js";

const NODE_W = 184;
const NODE_H = 64;
const NS = "http://www.w3.org/2000/svg";

// Íconos de los nodos: trazos de 24×24, sin fill. Se dibujan con el
// `currentColor` del nodo para que el tipo se lea también sin color.
const ICONS = {
  receipt: "M6 3h12v18l-3-2-3 2-3-2-3 2zM9 8h6M9 12h6",
  pulse: "M3 12h4l2-6 4 12 2-6h6",
  layers: "M12 3l9 5-9 5-9-5zM3 13l9 5 9-5",
  calc: "M6 3h12v18H6zM9 7h6M9 11h2M13 11h2M9 15h2M13 15h2",
  brain: "M9 4a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 6 1V5a2 2 0 0 0-3-1zM15 4a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-6 1",
  cube: "M12 3l8 4.5v9L12 21l-8-4.5v-9zM12 12l8-4.5M12 12v9M12 12L4 7.5",
  shuffle: "M3 7h4l10 10h4M17 7h4M3 17h4M18 4l3 3-3 3M18 14l3 3-3 3",
  db: "M5 6c0-1.7 3-3 7-3s7 1.3 7 3-3 3-7 3-7-1.3-7-3zM5 6v12c0 1.7 3 3 7 3s7-1.3 7-3V6M5 12c0 1.7 3 3 7 3s7-1.3 7-3",
  download: "M12 3v12M7 11l5 5 5-5M4 20h16",
  chat: "M4 5h16v11H9l-5 4z",
  refresh: "M20 11a8 8 0 1 0-2.3 6.3M20 5v6h-6",
  wrench: "M14 6a4 4 0 0 0 5 5l-8 8a2 2 0 0 1-3-3l8-8a4 4 0 0 0-2-2z",
  plug: "M9 3v6M15 3v6M6 9h12v3a6 6 0 0 1-12 0zM12 18v3",
  sliders: "M4 7h10M18 7h2M4 17h4M12 17h8M15 4v6M8 14v6",
  radar: "M12 12L19 7M12 21a9 9 0 1 1 9-9M12 17a5 5 0 1 1 5-5",
  shield: "M12 3l7 3v6c0 4-3 7-7 9-4-2-7-5-7-9V6z",
  key: "M15 4a5 5 0 1 0-4 8l-7 7v2h3l1-2h2v-2h2l2-2.5A5 5 0 0 0 15 4zM16.5 7.5h.01",
  user: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21c1-4 4-6 8-6s7 2 8 6",
  check: "M5 12l4 4 10-10",
  sheet: "M5 3h14v18H5zM5 9h14M5 15h14M12 9v12",
  bell: "M12 3a6 6 0 0 0-6 6c0 5-2 6-2 6h16s-2-1-2-6a6 6 0 0 0-6-6zM10 20a2 2 0 0 0 4 0",
  chart: "M4 19h16M7 16V9M12 16V5M17 16v-6",
};

let built = false;
let tour = null;  // { i, timer } del recorrido guiado; null si no corre.
let data = null;
let els = {};     // id de nodo → botón

/** El canvas vacío con sus controles. Se llena cuando llega el grafo. */
function shell() {
  return `
    <div class="arch-toolbar">
      <ul class="arch-legend" id="arch-legend"></ul>
      <div class="arch-controls">
        <button type="button" class="arch-btn is-primary" id="arch-play">Guided tour</button>
        <button type="button" class="arch-btn" id="arch-all">Show all</button>
      </div>
    </div>
    <div class="arch-scroll">
      <div class="arch-canvas" id="arch-canvas">
        <svg class="arch-edges" id="arch-edges" aria-hidden="true"></svg>
      </div>
    </div>
    <div class="arch-below">
      <div class="arch-narration">
        <ol class="arch-steps" id="arch-steps"></ol>
        <h3 id="arch-step-title">Pick any block, or take the guided tour</h3>
        <p class="arch-muted" id="arch-step-text">The tour walks the system in order and
          explains what each stage does and why it is there. Arrow keys work too.</p>
        <div class="arch-step-actions">
          <button type="button" class="arch-btn" id="arch-prev">Previous</button>
          <button type="button" class="arch-btn" id="arch-next">Next</button>
        </div>
      </div>
      <aside class="arch-detail" id="arch-detail" aria-live="polite"></aside>
    </div>`;
}

/** Punto de salida de una arista: por el lado del nodo que mira al destino. */
function anchor(n, toward) {
  const dx = toward.x - n.x;
  const dy = toward.y - n.y;
  if (Math.abs(dx) > Math.abs(dy) * 1.2) return [n.x + Math.sign(dx) * NODE_W / 2, n.y, "h"];
  return [n.x, n.y + Math.sign(dy || 1) * NODE_H / 2, "v"];
}

/** Curva de `a` a `b`.
 *
 * Los lazos cortos salen por arriba, que alcanza para no pisar la ida. Los
 * largos —`apply` volviendo a `rms`, cinco carriles a la izquierda— no: un
 * arco de esa luz cruza por encima de medio diagrama y tapa todo lo que pasa
 * abajo. Esos bajan al piso del canvas y vuelven por ahí, como un bus.
 */
function pathFor(a, b, kind, canvasH) {
  const esLazo = kind === "loop" || kind === "feedback";
  if (esLazo && Math.abs(a.x - b.x) > 320) {
    const piso = canvasH - 16;
    return `M${a.x} ${a.y + NODE_H / 2} V${piso - 22} Q${a.x} ${piso} ${a.x - 22} ${piso}`
      + ` H${b.x + 22} Q${b.x} ${piso} ${b.x} ${piso - 22} V${b.y + NODE_H / 2}`;
  }
  if (esLazo) {
    const alto = Math.min(a.y, b.y) - 46;
    return `M${a.x} ${a.y - NODE_H / 2} Q${(a.x + b.x) / 2} ${alto} ${b.x} ${b.y - NODE_H / 2}`;
  }
  const [x1, y1, o1] = anchor(a, b);
  const [x2, y2, o2] = anchor(b, a);
  const k = 0.5;
  const c1 = o1 === "h" ? [x1 + (x2 - x1) * k, y1] : [x1, y1 + (y2 - y1) * k];
  const c2 = o2 === "h" ? [x2 - (x2 - x1) * k, y2] : [x2, y2 - (y2 - y1) * k];
  return `M${x1} ${y1} C${c1[0]} ${c1[1]} ${c2[0]} ${c2[1]} ${x2} ${y2}`;
}

/** Dibuja carriles, aristas y nodos. */
function paint() {
  const { canvas, lanes, nodes, edges, kinds } = data;
  const svg = document.getElementById("arch-edges");
  const stage = document.getElementById("arch-canvas");
  const byId = Object.fromEntries(nodes.map((n) => [n.id, n]));
  stage.style.setProperty("--arch-w", `${canvas.w}px`);
  stage.style.setProperty("--arch-h", `${canvas.h}px`);
  svg.setAttribute("viewBox", `0 0 ${canvas.w} ${canvas.h}`);

  // Marcadores de punta. Uno por tipo de arista: comparten el id del trazo así
  // la flecha toma el mismo color que su línea.
  const defs = document.createElementNS(NS, "defs");
  for (const k of ["data", "main", "tool", "loop", "feedback"]) {
    defs.insertAdjacentHTML("beforeend",
      `<marker id="arch-arr-${k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6"
        markerHeight="6" orient="auto-start-reverse"><path d="M0 1L9 5L0 9z" class="arch-arr e-${k}"/></marker>`);
  }
  svg.appendChild(defs);

  // Carriles: una banda alterna por etapa, rotulada arriba. El rótulo va en
  // caja normal, no en mayúsculas — el contrato lo prohíbe.
  lanes.forEach((l, i) => {
    svg.insertAdjacentHTML("beforeend",
      `<rect class="arch-lane" x="${l.x - 104}" y="14" width="208" height="${canvas.h - 28}" rx="16"
        opacity="${i % 2 ? 0 : 1}"/>
       <text class="arch-lane-t" x="${l.x}" y="42" text-anchor="middle">${esc(l.name)}</text>`);
  });

  // Aristas. Las partículas sólo se agregan si el usuario no pidió menos
  // movimiento: con `prefers-reduced-motion` el diagrama queda quieto y se
  // sigue entendiendo igual, que es el punto.
  const quieto = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  edges.forEach(([from, to, kind], i) => {
    const a = byId[from];
    const b = byId[to];
    if (!a || !b) return;
    const g = document.createElementNS(NS, "g");
    g.setAttribute("class", `arch-edge e-${kind}`);
    g.dataset.from = from;
    g.dataset.to = to;
    const p = document.createElementNS(NS, "path");
    p.setAttribute("d", pathFor(a, b, kind, canvas.h));
    p.setAttribute("id", `arch-e${i}`);
    p.setAttribute("marker-end", `url(#arch-arr-${kind})`);
    g.appendChild(p);
    if (!quieto && (kind === "main" || kind === "data")) {
      const dur = Math.max(1.8, p.getTotalLength() / 115);
      g.insertAdjacentHTML("beforeend",
        `<circle r="2.6" class="arch-dot"><animateMotion dur="${dur.toFixed(2)}s"
          begin="${(-(i % 7) * 0.4).toFixed(2)}s" repeatCount="indefinite">
          <mpath href="#arch-e${i}"/></animateMotion></circle>`);
    }
    svg.appendChild(g);
  });

  // Nodos.
  const kindLabel = Object.fromEntries(kinds.map((k) => [k.id, k.label]));
  for (const n of nodes) {
    const el = document.createElement("button");
    el.type = "button";
    el.className = `arch-node k-${n.kind}`;
    el.style.left = `${n.x - NODE_W / 2}px`;
    el.style.top = `${n.y - NODE_H / 2}px`;
    el.dataset.id = n.id;
    el.setAttribute("aria-label", `${n.label} — ${kindLabel[n.kind] || n.kind}`);
    el.innerHTML = `<span class="arch-node-ico" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none"
        stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="${ICONS[n.icon] || ICONS.cube}"/></svg></span>
      <span class="arch-node-txt"><strong></strong><small></small></span>`;
    el.querySelector("strong").textContent = n.label;
    el.querySelector("small").textContent = n.sub;
    el.addEventListener("click", () => { stopTour(); select(n.id); });
    stage.appendChild(el);
    els[n.id] = el;
  }

  // Leyenda.
  document.getElementById("arch-legend").innerHTML = kinds.map((k) =>
    `<li><i class="k-${k.id}" aria-hidden="true"></i>${esc(k.label)}</li>`).join("");

  // Pasos del recorrido, clicables.
  document.getElementById("arch-steps").innerHTML = data.steps.map((_, i) =>
    `<li><button type="button" class="arch-step-dot" data-step="${i}"
       aria-label="Step ${i + 1} of ${data.steps.length}"></button></li>`).join("");
}

/** Resalta un conjunto de nodos y las aristas entre ellos. Vacío = todo. */
function highlight(ids) {
  const stage = document.getElementById("arch-canvas");
  const set = new Set(ids || []);
  stage.classList.toggle("is-focused", set.size > 0);
  for (const [id, el] of Object.entries(els)) el.classList.toggle("is-on", set.has(id));
  document.querySelectorAll(".arch-edge").forEach((g) => {
    // Una arista se prende si toca algún nodo resaltado: así se ve de dónde
    // viene y a dónde va la etapa, no sólo la etapa aislada.
    const on = set.size === 0 || set.has(g.dataset.from) || set.has(g.dataset.to);
    g.classList.toggle("is-on", on);
  });
}

/** Panel de detalle de un nodo. */
function select(id) {
  const n = data.nodes.find((x) => x.id === id);
  if (!n) return;
  const kindLabel = Object.fromEntries(data.kinds.map((k) => [k.id, k.label]));
  highlight([id]);
  document.getElementById("arch-detail").innerHTML = `
    <span class="arch-chip k-${n.kind}">${esc(kindLabel[n.kind] || n.kind)}</span>
    <h3>${esc(n.label)}</h3>
    ${n.sub ? `<p class="arch-sub">${esc(n.sub)}</p>` : ""}
    <p>${esc(n.what)}</p>
    <p class="arch-how"><strong>How</strong> ${esc(n.how)}</p>
    <p class="arch-src"><code>${esc(n.src)}</code></p>`;
}

/** Muestra el paso `i` del recorrido. */
function showStep(i) {
  const steps = data.steps;
  const n = ((i % steps.length) + steps.length) % steps.length;
  const s = steps[n];
  if (tour) tour.i = n;
  else tour = { i: n, timer: null };
  highlight(s.ids);
  document.getElementById("arch-step-title").textContent = s.title;
  document.getElementById("arch-step-text").textContent = s.text;
  document.querySelectorAll(".arch-step-dot").forEach((b, k) =>
    b.classList.toggle("is-on", k === n));
  // Sin repetir el título: ya está en la narración, a quince centímetros a la
  // izquierda y en el mismo tamaño. Dos veces el mismo h3 en la misma fila se
  // lee como un error de render, no como énfasis.
  document.getElementById("arch-detail").innerHTML =
    `<span class="arch-chip">Step ${n + 1} of ${steps.length}</span>
     <p>Blocks lit on the diagram: ${s.ids.map((id) =>
       esc((data.nodes.find((x) => x.id === id) || {}).label || id)).join(", ")}.</p>
     <p class="arch-muted">Click any one of them for what it does and the module behind it.</p>`;
}

function stopTour() {
  if (tour && tour.timer) clearInterval(tour.timer);
  if (tour) tour.timer = null;
  const b = document.getElementById("arch-play");
  if (b) b.textContent = "Guided tour";
}

function playTour() {
  if (tour && tour.timer) { stopTour(); return; }
  showStep(tour ? tour.i : 0);
  const b = document.getElementById("arch-play");
  b.textContent = "Pause";
  // 9s por paso: alcanza para leer el texto sin que haya que pausar.
  tour.timer = setInterval(() => showStep(tour.i + 1), 9000);
}

function wire() {
  document.getElementById("arch-play").addEventListener("click", playTour);
  document.getElementById("arch-all").addEventListener("click", () => {
    stopTour();
    tour = null;
    highlight([]);
    document.getElementById("arch-step-title").textContent = "The whole system";
    document.getElementById("arch-step-text").textContent =
      "Every stage at once. Click a block for what it does, or take the guided tour.";
    document.querySelectorAll(".arch-step-dot").forEach((b) => b.classList.remove("is-on"));
    document.getElementById("arch-detail").innerHTML = "";
  });
  document.getElementById("arch-prev").addEventListener("click", () => {
    stopTour(); showStep((tour ? tour.i : 0) - 1);
  });
  document.getElementById("arch-next").addEventListener("click", () => {
    stopTour(); showStep((tour ? tour.i : -1) + 1);
  });
  document.querySelectorAll(".arch-step-dot").forEach((b) =>
    b.addEventListener("click", () => { stopTour(); showStep(Number(b.dataset.step)); }));
  // Flechas del teclado, sólo cuando el diagrama está a la vista: si no,
  // le robaría las flechas al scroll de cualquier otra vista.
  document.addEventListener("keydown", (e) => {
    const root = document.getElementById("architecture");
    if (!root || !root.offsetParent) return;
    if (e.key === "ArrowRight") { stopTour(); showStep((tour ? tour.i : -1) + 1); }
    if (e.key === "ArrowLeft") { stopTour(); showStep((tour ? tour.i : 0) - 1); }
  });
}

/** Monta el diagrama dentro de `root`. Idempotente. */
export async function initArchitecture(root) {
  if (built || !root) return;
  root.innerHTML = `<p class="arch-muted">Loading the system map…</p>`;
  try {
    data = await api("/architecture");
  } catch (e) {
    // Sin diagrama la página sigue sirviendo: el resto de "How it works" es
    // texto. Mejor un aviso chico que una vista en blanco.
    root.innerHTML = `<p class="arch-muted">The system map could not be loaded.</p>`;
    console.warn("architecture:", e);
    return;
  }
  built = true;
  root.innerHTML = shell();
  paint();
  wire();
  highlight([]);
}

/** Los conteos reales, para los KPIs de la página. */
export function architectureStats() {
  return data ? data.stats : null;
}
