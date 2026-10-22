// =========================================================================
// Cambio de password del usuario de la app.
//
// Hasta ahora no había forma de rotarla desde la UI: el alta la fijaba y el
// único camino era escribir el hash en la base a mano.
//
// Dos cosas que la pantalla dice de entrada en vez de dejar que se descubran:
//   1. Que pide la password actual. No es burocracia: sin eso, un token
//      robado alcanza para quedarse con la cuenta.
//   2. Que NO cierra las otras sesiones. El JWT no lleva versión, así que uno
//      emitido antes del cambio sigue valiendo hasta que expira (24h por
//      defecto). Si cambiás porque se filtró, eso importa.
// =========================================================================
import { api } from "./api.js";

let wired = false;

function $(id) { return document.getElementById(id); }

function mensaje(texto, tipo) {
  const el = $("pw-msg");
  if (!el) return;
  el.textContent = texto;
  el.className = "pw-msg" + (tipo ? " pw-msg-" + tipo : "");
}

function cerrar() {
  $("pw-modal")?.classList.remove("open");
  $("pw-form")?.reset();
  mensaje("", "");
}

function abrir() {
  $("pw-modal")?.classList.add("open");
  mensaje("", "");
  $("pw-current")?.focus();
}

export function initPasswordChange() {
  if (wired) return;
  wired = true;

  $("password-btn")?.addEventListener("click", abrir);
  $("pw-x")?.addEventListener("click", cerrar);
  $("pw-modal")?.addEventListener("click", (e) => {
    if (e.target === $("pw-modal")) cerrar();
  });

  $("pw-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const actual = $("pw-current").value;
    const nueva = $("pw-new").value;
    const repetida = $("pw-repeat").value;

    // La repetición se valida acá y no en el server: el server no tiene por
    // qué recibir dos veces la misma password para comparar un typo.
    if (nueva !== repetida) return mensaje("The new passwords do not match.", "error");
    if (nueva.length < 8) return mensaje("The new password must be at least 8 characters.", "error");
    if (nueva === actual) return mensaje("The new password is the same as the current one.", "error");

    const btn = $("pw-submit");
    btn.disabled = true;
    mensaje("Changing…", "");
    try {
      await api("/users/password", {
        method: "POST",
        body: JSON.stringify({ current_password: actual, new_password: nueva }),
      });
      $("pw-form").reset();
      mensaje("Password changed. Other open sessions stay valid until they expire.", "ok");
    } catch (err) {
      const texto = String(err?.message || err);
      // El 401 de este endpoint es "la actual está mal", no "tu sesión venció":
      // dejar el mensaje crudo manda a reloguear a alguien que sólo tipeó mal.
      mensaje(texto.includes("401") ? "The current password is incorrect." : texto, "error");
    } finally {
      btn.disabled = false;
    }
  });
}
