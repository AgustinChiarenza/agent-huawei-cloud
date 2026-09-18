// Resaltado HCL. Corre con `node --test frontend/tests/`.
//
// El pase encadenado que había acá se pisaba a sí mismo: el pase de strings
// matcheaba las comillas del <span class="hcl-comment"> que acababa de emitir el
// de comentarios. Este archivo existe para que no vuelva.
import { test } from "node:test";
import assert from "node:assert/strict";
import { cargarModulo } from "./helpers.mjs";

const { highlightHcl } = await cargarModulo("render.js", {
  "./state.js": "export const state = {};",
  "./dom.js": `export const esc = (s) => String(s ?? "").replace(/</g,"&lt;").replace(/>/g,"&gt;");
               export const renderContent = (s) => s;
               export const scrollToBottom = () => {};`,
  "./terraform.js": "export const showTfActionBar = () => {};",
  "./icons.js": "export const file = () => ''; export const pencil = () => ''; export const download = () => '';",
  "./quote.js?v=4": "export const downloadXlsx = async () => {};",
});

test("no anida spans dentro de un atributo class", () => {
  const out = highlightHcl('# crea la vpc\nresource "huaweicloud_vpc" "main" {}');
  assert.ok(!/class=<span/.test(out), `markup corrupto: ${out}`);
});

test("respeta el comentario completo, incluidas sus comillas", () => {
  const out = highlightHcl('# el "nombre" va acá\nvariable "x" {}');
  assert.match(out, /<span class="hcl-comment"># el "nombre" va acá<\/span>/);
});

test("marca comentarios inline sin romper el resto de la línea", () => {
  const out = highlightHcl('cidr = "10.0.0.0/16"  // rango');
  assert.match(out, /<span class="hcl-string">"10\.0\.0\.0\/16"<\/span>/);
  assert.match(out, /<span class="hcl-comment">\/\/ rango<\/span>/);
});

test("escapa HTML del contenido", () => {
  const out = highlightHcl('description = "<script>alert(1)</script>"');
  assert.ok(!out.includes("<script>"), "dejó pasar un tag sin escapar");
  assert.ok(out.includes("&lt;script&gt;"));
});

test("clasifica keywords y recursos", () => {
  const out = highlightHcl("resource huaweicloud_vpc x {}");
  assert.match(out, /<span class="hcl-keyword">resource<\/span>/);
  assert.match(out, /<span class="hcl-resource">huaweicloud_vpc<\/span>/);
});

test("un archivo vacío no rompe", () => {
  assert.equal(highlightHcl(""), "");
});

// --- Procedencia de la respuesta --------------------------------------------
// Pasó en producción: un gasto de "diciembre 2025" inventado se veía igual que
// uno que vino de BSS. El pie tiene que distinguirlos, y callarse sólo cuando
// la respuesta es Terraform generado.
const { provenanceText } = await cargarModulo("render.js", {
  "./state.js": "export const state = {};",
  "./dom.js": `export const esc = (s) => String(s ?? "");
               export const renderContent = (s) => s;
               export const scrollToBottom = () => {};`,
  "./terraform.js": "export const showTfActionBar = () => {};",
  "./icons.js": "export const file = () => ''; export const pencil = () => ''; export const download = () => '';",
  "./quote.js?v=4": "export const downloadXlsx = async () => {};",
});

test("sin herramientas lo dice, y no con un color", () => {
  assert.equal(provenanceText([]), "Sin herramientas: lo contestó el modelo, sin datos de la cuenta");
});

test("las tools se traducen a fuentes legibles, sin repetir", () => {
  assert.equal(provenanceText(["consultar_finops", "bss_total_cost", "cotizar_ecs"]),
               "Fuentes: Facturación (BSS), Cotizador");
});

test("una tool desconocida sale con su nombre antes que esconderse", () => {
  assert.equal(provenanceText(["ecs_list_servers"]), "Fuentes: ecs_list_servers");
});

test("Terraform generado sin tools no lleva pie: no hay dato que verificar", () => {
  assert.equal(provenanceText([], true), "");
});

// --- Tarjeta de cotización --------------------------------------------------
// El botón de descarga vivía sólo en el evento del stream: al reabrir el chat
// desaparecía. Ahora la misma tarjeta se dibuja desde `MessageOut.quotes`, así
// que el texto tiene que salir igual de las dos formas (que son la misma).
const { quoteCardText } = await cargarModulo("render.js", {
  "./state.js": "export const state = {};",
  "./dom.js": `export const esc = (s) => String(s ?? "");
               export const renderContent = (s) => s;
               export const scrollToBottom = () => {};`,
  "./terraform.js": "export const showTfActionBar = () => {};",
  "./icons.js": "export const file = () => ''; export const pencil = () => ''; export const download = () => '';",
  "./quote.js?v=4": "export const downloadXlsx = async () => {};",
});

test("la tarjeta muestra nombre, total por moneda y de dónde salió el precio", () => {
  const t = quoteCardText({ quote_id: 7, url: "/api/quote/7/export.xlsx", name: "web-3x",
                            totals: { USD: 123.456 }, source: "bss" });
  assert.deepEqual(t, { name: "web-3x", total: "USD 123.46", source: "Priced with your account rate" });
});

test("sin líneas cotizadas lo dice en vez de mostrar un total vacío", () => {
  const t = quoteCardText({ name: "", totals: {}, source: "otro" });
  assert.deepEqual(t, { name: "Quote", total: "no priced lines", source: "Mixed price sources" });
});
