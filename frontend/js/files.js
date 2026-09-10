import { state } from "./state.js";
import { authHeaders } from "./api.js";
import { appendMessage } from "./render.js";

export function handleFileSelect(input) {
  const file = input.files[0];
  if (!file) return;

  // Un inventario de cliente llega casi siempre en planilla, no en PDF.
  const ext = file.name.split(".").pop().toLowerCase();
  const OK = ["pdf", "docx", "doc", "xlsx", "xlsm", "xls", "csv", "tsv", "txt", "md"];
  if (!OK.includes(ext)) {
    appendMessage("error", `Formato no soportado (.${ext}). Se aceptan: ${OK.join(", ")}`);
    input.value = "";
    return;
  }

  document.getElementById("file-preview").style.display = "flex";
  document.getElementById("file-name").textContent = file.name;

  const formData = new FormData();
  formData.append("file", file);

  appendMessage("tool-info", `Extrayendo texto de ${file.name}...`);

  fetch("/api/extract", { method: "POST", headers: authHeaders(), body: formData })
    .then((res) => {
      if (!res.ok) return res.text().then((t) => { throw new Error(t.slice(0, 200)); });
      return res.json();
    })
    .then((data) => {
      removeExtractingMsg();
      state.attachedFileText = data.text;
      state.attachedFileName = data.filename;
      appendMessage("tool-info", `Archivo cargado: ${data.filename} (${data.chars} caracteres). Preguntá lo que quieras — si es un inventario, pedí que te lo cotice en Huawei.`);
    })
    .catch((err) => {
      removeExtractingMsg();
      appendMessage("error", `Error al procesar archivo: ${err.message}`);
      clearFileAttachment();
    });

  input.value = "";
}

function removeExtractingMsg() {
  document.querySelectorAll(".msg.tool-info").forEach((m) => {
    if (m.textContent.includes("Extrayendo")) m.remove();
  });
}

export function clearFileAttachment() {
  state.attachedFileText = null;
  state.attachedFileName = null;
  document.getElementById("file-preview").style.display = "none";
  document.getElementById("file-name").textContent = "";
  document.getElementById("file-input").value = "";
}

/** Construye el mensaje final, inyectando contexto del archivo adjunto si lo hay. */
export function buildMessage(text) {
  if (state.attachedFileText) {
    const header = `Contexto del archivo "${state.attachedFileName}":\n${state.attachedFileText.slice(0, 8000)}\n\nPregunta del usuario: ${text}`;
    clearFileAttachment();
    return header;
  }
  return text;
}
