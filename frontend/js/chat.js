import { state, CONST } from "./state.js";
import { api, authHeaders } from "./api.js";
import { truncate, esc, scrollToBottom, renderContent } from "./dom.js";
import { appendMessage, appendProvenance, renderContentWithFiles } from "./render.js";
import { showTfActionBar } from "./terraform.js";
import { saveDraft } from "./draft.js";
import { buildMessage } from "./files.js";
import { downloadXlsx } from "./quote.js?v=4";
import { loadConversations } from "./conversations.js";

export async function sendMessage(textOverride) {
  if (state.isSending) return;
  const input = document.getElementById("user-input");
  const rawText = textOverride || input.value.trim();
  if (!rawText || !state.selectedAgentId) return;

  const text = buildMessage(rawText);
  if (!textOverride) input.value = "";
  saveDraft("");
  state.isSending = true;
  const btn = document.getElementById("send-btn");
  btn.disabled = true;

  await sendSingleAgentMessage(rawText, text);

  state.isSending = false;
  btn.disabled = false;
  scrollToBottom();
}

async function sendSingleAgentMessage(rawText, text) {
  appendMessage("user", rawText);

  const selectedAgent = state.agents.find((a) => a.id === state.selectedAgentId);
  // El Cloud Copilot streamea (live tokens + pipeline server-side). Matchea
  // el nombre canónico y el legacy "Terraform Assistant" — antes el regex
  // /terraform/i no matcheaba "Cloud Copilot" y caía al path sin stream.
  const isTerraform = selectedAgent && /copilot|terraform/i.test(selectedAgent.name);

  if (isTerraform) {
    await sendTerraformStream(rawText, text);
    return;
  }

  const typingEl = appendMessage("assistant", "Pensando...");
  typingEl.classList.add("typing-msg");

  try {
    const result = await api("/chat", {
      method: "POST",
      body: JSON.stringify({
        agent_id: state.selectedAgentId,
        message: text,
        conversation_id: state.currentConversationId,
      }),
    });

    typingEl.remove();

    if (result.error) {
      appendMessage("error", result.error);
      saveDraft(rawText);
    } else {
      state.currentConversationId = result.conversation_id;
      appendMessage("assistant", result.answer, { tools: result.tools || [] });

      if (result.tool_used) {
        const toolText = `Herramienta usada: ${result.agent} | Resultado: ${truncate(result.tool_result || "", 200)}`;
        appendMessage("tool-info", toolText);
      } else if (result.tool_result === null && needsToolHint(text)) {
        appendMessage("tool-info", "No se ejecuto herramienta MCP (servidor no configurado o no disponible).");
      }
    }

    loadConversations();
  } catch (err) {
    typingEl.remove();
    const msg = err.name === "AbortError"
      ? "La request demoro demasiado (timeout). Tu mensaje se guardo como borrador."
      : `Error de conexion: ${err.message}`;
    appendMessage("error", msg);
    saveDraft(rawText);
  }
}

/** SSE streaming para el TerraBot: muestra la generación en vivo. */
async function sendTerraformStream(rawText, text) {
  const bubble = appendMessage("assistant", "Pensando...");
  bubble.classList.add("typing-msg", "tf-stream");

  let accumulated = "";
  let stageLabel = "";
  let lastRender = 0;
  const files = {};
  // Track del pipeline server-side (corre durante el stream) para habilitar
  // el botón Apply sin necesidad de correr el pipeline client-side de nuevo.
  const pipelineOk = { init: false, validate: false, plan: false };
  // Qué corrió en el turno, según el server (el evento `done` es la verdad;
  // los `tool_step` son sólo el progreso).
  let toolsTurno = [];

  const renderLive = (force = false) => {
    const now = performance.now();
    if (!force && now - lastRender < 80) return;
    lastRender = now;
    const { html } = renderContentWithFiles(accumulated);
    const stageHtml = stageLabel
      ? `<div class="tf-stream-stage">${esc(stageLabel)}</div>`
      : "";
    bubble.innerHTML = stageHtml + html;
    scrollToBottom();
  };

  try {
    const res = await fetch("/api/chat/stream", {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        agent_id: state.selectedAgentId,
        message: text,
        conversation_id: state.currentConversationId,
      }),
    });

    if (!res.ok || !res.body) {
      throw new Error(`HTTP ${res.status}`);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let sep;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const rawEvent = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        const dataLine = rawEvent.split("\n").find((l) => l.startsWith("data:"));
        if (!dataLine) continue;
        let ev;
        try { ev = JSON.parse(dataLine.slice(5).trim()); } catch { continue; }

        if (ev.type === "stage") {
          stageLabel = ev.label || "";
          renderLive(true);
        } else if (ev.type === "token") {
          accumulated += ev.delta;
          renderLive();
        } else if (ev.type === "file") {
          files[ev.name] = true;
        } else if (ev.type === "pipeline") {
          // Los eventos llegan ahora MIENTRAS corre el pipeline, no al final.
          // `pending` marca que la etapa arrancó; el mismo step vuelve con `ok`
          // cuando termina.
          if (ev.label) {
            stageLabel = ev.label;
          } else if (ev.pending) {
            stageLabel = `terraform ${ev.step}…`;
          } else if (ev.step) {
            stageLabel = `terraform ${ev.step} — ${ev.ok ? "OK" : "falló"}`;
          }
          if (ev.step && pipelineOk.hasOwnProperty(ev.step) && !ev.pending) {
            pipelineOk[ev.step] = !!ev.ok;
          }
          if (ev.step === "heal") pipelineOk.heal = ev.attempt;
          renderLive(true);
        } else if (ev.type === "tool_step") {
          // Un paso del agente (o de un sub-agente) que terminó. Con varias
          // herramientas encadenadas, un turno tarda más de un minuto: sin esto
          // el usuario espera en silencio.
          stageLabel = ev.ok
            ? `${ev.label} — listo${ev.ms ? ` (${(ev.ms / 1000).toFixed(1)}s)` : ""}`
            : `${ev.label} — sin resultado`;
          renderLive(true);
        } else if (ev.type === "quote_ready") {
          // La cotización quedó guardada: el Excel se ofrece acá y no dentro
          // del texto del modelo, que puede reescribir la URL.
          appendQuoteCard(ev);
        } else if (ev.type === "cost_estimate" && ev.delta) {
          const d = ev.delta;
          const delta = d.monthly_delta || 0;
          const sign = delta > 0 ? "+" : "";
          const verb = delta > 0 ? "suma" : (delta < 0 ? "ahorra" : "no cambia");
          const detail = [];
          if (d.created_count) detail.push(`${d.created_count} creado(s)`);
          if (d.deleted_count) detail.push(`${d.deleted_count} eliminado(s)`);
          const detailStr = detail.length ? ` (${detail.join(", ")})` : "";
          accumulated += `\n\n> 💰 **Estimación pre-apply**: este plan **${verb} ~$${Math.abs(delta).toFixed(2)}/mes**${detailStr}\n`;
          renderLive();
        } else if (ev.type === "done") {
          accumulated = ev.answer || accumulated;
          state.currentConversationId = ev.conversation_id || state.currentConversationId;
          toolsTurno = ev.tools || [];
          // El progreso ("Consultando facturación — listo") deja lugar al pie
          // de procedencia, que es la versión definitiva de lo mismo.
          stageLabel = "";
          renderLive(true);
        } else if (ev.type === "error") {
          bubble.classList.remove("typing-msg");
          appendMessage("error", ev.error || "Error en stream");
          saveDraft(rawText);
          return;
        }
      }
    }

    bubble.classList.remove("typing-msg");
    renderLive(true);
    loadConversations();

    // El path de streaming no pasa por appendMessage, así que la barra de
    // acciones de Terraform (con el botón Apply) nunca se creaba. Acá la
    // creamos a partir de los archivos parseados del answer, igual que hace
    // appendMessage para el path no-streaming.
    const { files: parsedFiles } = renderContentWithFiles(accumulated);
    const hasFiles = !!parsedFiles && Object.keys(parsedFiles).length > 0;
    appendProvenance(bubble, toolsTurno, hasFiles);
    if (hasFiles) {
      state.tfFiles = { ...state.tfFiles, ...parsedFiles };
      state.tfConversationId = state.currentConversationId;
      showTfActionBar();

      // Si el pipeline server-side ya pasó durante el stream, habilitamos
      // directamente el botón Apply (y el rail) sin requerir que el usuario
      // vuelva a correr Init+Validate+Plan client-side.
      if (pipelineOk.init && pipelineOk.validate && pipelineOk.plan) {
        const applyBtn = document.getElementById("tf-apply-btn");
        const destroyBtn = document.getElementById("tf-destroy-btn");
        if (applyBtn) applyBtn.disabled = false;
        if (destroyBtn) destroyBtn.disabled = false;
      }
    }
  } catch (err) {
    bubble.classList.remove("typing-msg");
    const msg = err.name === "AbortError"
      ? "La request demoro demasiado (timeout). Tu mensaje se guardo como borrador."
      : `Error de conexion: ${err.message}`;
    appendMessage("error", msg);
    saveDraft(rawText);
  }
}

// El modelo a veces escribe el link del Excel en su propia respuesta. Un <a>
// común ahí devuelve 401: el endpoint pide el bearer. Se intercepta y se baja
// con auth, así el link que escribió el modelo funciona igual que el botón.
const EXPORT_RE = /\/api\/quote\/\d+\/export\.xlsx$/;
document.addEventListener("click", (e) => {
  const a = e.target.closest?.("#messages a[href]");
  if (!a || !EXPORT_RE.test(new URL(a.href, location.origin).pathname)) return;
  e.preventDefault();
  downloadXlsx(new URL(a.href, location.origin).pathname, { method: "GET" }, "quote.xlsx")
    .catch((err) => appendMessage("error", `No se pudo bajar el Excel: ${err.message}`));
});


/** Tarjeta de descarga de una cotización que hizo el agente.
 *
 *  El endpoint del Excel pide el bearer, así que un link común devolvería 401:
 *  la descarga va por fetch con auth, igual que en la vista del cotizador.
 */
function appendQuoteCard(ev) {
  const totales = Object.entries(ev.totals || {});
  const monto = totales.length
    ? totales.map(([cur, val]) => `${cur} ${Number(val).toFixed(2)}`).join(" + ")
    : "no priced lines";
  const fuente = {
    bss: "Priced with your account rate",
    catalog_db: "Priced with the BSS catalog snapshot",
    catalog: "Priced with the list catalog",
  }[ev.source] || "Mixed price sources";

  const div = document.createElement("div");
  div.className = "msg quote-card";
  div.innerHTML = `
    <div class="quote-card-head">
      <span class="quote-card-name">${esc(ev.name || "Quote")}</span>
      <span class="quote-card-total">${esc(monto)}</span>
    </div>
    <div class="quote-card-foot">
      <span class="quote-card-source">${esc(fuente)}</span>
      <button type="button" class="quote-card-btn">Download .xlsx</button>
    </div>`;

  const btn = div.querySelector(".quote-card-btn");
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    const antes = btn.textContent;
    btn.textContent = "Building the file…";
    try {
      await downloadXlsx(ev.url, { method: "GET" }, `${ev.name || "quote"}.xlsx`);
      btn.textContent = "Downloaded";
    } catch (err) {
      btn.textContent = `Failed: ${err.message}`;
    } finally {
      btn.disabled = false;
      setTimeout(() => { btn.textContent = antes; }, 4000);
    }
  });

  document.getElementById("messages").appendChild(div);
  scrollToBottom();
}


/** Chat con voz: envía texto y reproduce TTS del response. */
export async function sendMessageWithVoice(text) {
  if (state.isSending) return;
  const fullText = buildMessage(text);
  const btn = document.getElementById("send-btn");
  const micBtn = document.getElementById("mic-btn");
  state.isSending = true;
  btn.disabled = true;
  micBtn.disabled = true;

  appendMessage("user", text);
  const typingEl = appendMessage("assistant", "Pensando...");
  typingEl.classList.add("typing-msg");

  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), CONST.API_TIMEOUT_MS);

    const res = await fetch("/api/chat-voice", {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        agent_id: state.selectedAgentId,
        message: fullText,
        conversation_id: state.currentConversationId,
      }),
      signal: controller.signal,
    });
    clearTimeout(timer);

    if (!res.ok) {
      const errText = await res.text().catch(() => "");
      throw new Error(`HTTP ${res.status}: ${errText.slice(0, 200)}`);
    }

    const answer = atob(res.headers.get("X-Answer") || "");
    const convId = res.headers.get("X-Conversation-Id");
    const agent = res.headers.get("X-Agent") || "";
    const toolUsed = res.headers.get("X-Tool-Used") === "True";
    const toolResult = atob(res.headers.get("X-Tool-Result") || "");

    const audioBlob = await res.blob();
    typingEl.remove();

    if (convId) state.currentConversationId = parseInt(convId);

    const audioUrl = URL.createObjectURL(audioBlob);
    const audio = document.getElementById("tts-audio");
    audio.src = audioUrl;

    const answerEl = appendMessage("assistant", "");
    answerEl.classList.add("typing-msg");

    audio.onplaying = () => {
      answerEl.classList.remove("typing-msg");
      answerEl.innerHTML = renderContent(answer);
      scrollToBottom();
    };
    audio.onended = () => {
      URL.revokeObjectURL(audioUrl);
      if (!answerEl.innerHTML && answer) {
        answerEl.classList.remove("typing-msg");
        answerEl.innerHTML = renderContent(answer);
        scrollToBottom();
      }
    };

    await audio.play().catch(() => {
      answerEl.classList.remove("typing-msg");
      answerEl.innerHTML = renderContent(answer);
      scrollToBottom();
    });

    setTimeout(() => {
      if (answerEl.classList.contains("typing-msg")) {
        answerEl.classList.remove("typing-msg");
        answerEl.innerHTML = renderContent(answer);
        scrollToBottom();
      }
    }, 3000);

    if (toolUsed) {
      const toolText = `Herramienta usada: ${agent} | Resultado: ${truncate(toolResult, 200)}`;
      appendMessage("tool-info", toolText);
    }

    loadConversations();
  } catch (err) {
    typingEl.remove();
    const msg = err.name === "AbortError"
      ? "La request demoro demasiado (timeout). Tu mensaje se guardo como borrador."
      : `Error de conexion: ${err.message}`;
    appendMessage("error", msg);
    saveDraft(text);
  }

  state.isSending = false;
  btn.disabled = false;
  micBtn.disabled = false;
  scrollToBottom();
}

export function needsToolHint(text) {
  const keywords = ["terraform", "infraestructura", "crear vm", "ecs", "vpc", "obs", "deploy", "gmail", "correo", "email", "mail", "bandeja", "inbox"];
  const lower = text.toLowerCase();
  return keywords.some((k) => lower.includes(k));
}
