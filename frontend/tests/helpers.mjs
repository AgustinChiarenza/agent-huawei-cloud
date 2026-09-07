// Carga un módulo del front resolviendo sus imports con dobles.
//
// El front es zero-build y sin dependencias: en vez de sumar un bundler para
// poder testear, reescribimos los imports a data: URLs. Sirve para módulos con
// lógica pura, que es lo que tiene sentido testear acá.
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const JS_DIR = join(dirname(fileURLToPath(import.meta.url)), "..", "js");

export async function cargarModulo(nombre, dobles = {}) {
  let src = await readFile(join(JS_DIR, nombre), "utf8");
  for (const [spec, code] of Object.entries(dobles)) {
    const url = "data:text/javascript," + encodeURIComponent(code);
    src = src.replaceAll(`"${spec}"`, `"${url}"`).replaceAll(`'${spec}'`, `'${url}'`);
  }
  return import("data:text/javascript," + encodeURIComponent(src));
}

export function fakeLocalStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
    clear: () => m.clear(),
  };
}

export function fakeDocument() {
  return { getElementById: () => null, createElement: () => ({ style: {}, classList: { add() {}, remove() {} } }) };
}
