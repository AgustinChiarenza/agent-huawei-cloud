// Headers de autenticación. Todo fetch a /api/* tiene que llevarlos: sin el
// bearer, el middleware responde 401 y el endpoint nunca funciona. Ya pasó una
// vez con los cinco fetch crudos del front.
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { cargarModulo, fakeLocalStorage, fakeDocument } from "./helpers.mjs";

globalThis.localStorage = fakeLocalStorage();
globalThis.document = fakeDocument();

const { authHeaders } = await cargarModulo("api.js", {
  "./state.js": "export const state = {}; export const CONST = { API_TIMEOUT_MS: 1000, MAX_RETRIES: 0 };",
});

beforeEach(() => globalThis.localStorage.clear());

test("sin token no inventa un Authorization", () => {
  assert.equal(authHeaders().Authorization, undefined);
});

test("adjunta el bearer cuando hay token", () => {
  localStorage.setItem("hwc_jwt", "tok-123");
  assert.equal(authHeaders().Authorization, "Bearer tok-123");
});

test("manda la cuenta seleccionada como X-Credential-Id", () => {
  localStorage.setItem("hwc_jwt", "tok");
  localStorage.setItem("hwc_credential_id", "7");
  assert.equal(authHeaders()["X-Credential-Id"], "7");
});

test("no pisa headers que ya venían", () => {
  localStorage.setItem("hwc_jwt", "tok");
  const h = authHeaders({ Authorization: "Bearer propio", "Content-Type": "application/json" });
  assert.equal(h.Authorization, "Bearer propio");
  assert.equal(h["Content-Type"], "application/json");
});
