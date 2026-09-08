import { state, CONST } from "./state.js";
import { api } from "./api.js";
import { esc, scrollToBottom } from "./dom.js";
import { appendMessage, highlightHcl } from "./render.js";
import { tfMark, chevron, download, play, check, trash, spinner, x, warn, refresh, pencil } from "./icons.js";
import { ejecutarConAprobacion } from "./approvals.js";

const ICO = { ok: check(14), err: x(14), wait: spinner(14), warn: warn(14), refresh: refresh(14) };

/** Descarga un único archivo TF. */
export function downloadTfFile(filename) {
  const content = state.tfFiles[filename];
  if (!content) return;
  const blob = new Blob([content], { type: "text/plain" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

/** Edita un archivo TF inline — reemplaza el bloque de código por un textarea. */
export function editTfFile(filename) {
  const id = `tf-file-${filename.replace(/[^a-z0-9.]/gi, "-")}`;
  const card = document.getElementById(id);
  if (!card) return;

  const codeEl = card.querySelector(".tf-file-code");
  const editBtn = card.querySelector(".tf-edit-btn");

  if (card.dataset.editing === "true") {
    const textarea = card.querySelector(".tf-editor");
    if (textarea) {
      state.tfFiles[filename] = textarea.value;
      codeEl.innerHTML = `<code>${highlightHcl(textarea.value)}</code>`;
      codeEl.style.display = "block";
      textarea.remove();
      const lines = textarea.value.split("\n").length;
      const size = new Blob([textarea.value]).size;
      card.querySelector(".tf-file-meta").textContent = `${lines} lines · ${size} bytes`;
    }
    card.dataset.editing = "false";
    editBtn.innerHTML = `${pencil(14)} Editar`;
    editBtn.title = `Editar ${filename}`;
    return;
  }

  card.dataset.editing = "true";
  editBtn.innerHTML = `${check(14)} Guardar`;
  editBtn.title = `Guardar ${filename}`;

  const textarea = document.createElement("textarea");
  textarea.className = "tf-editor";
  textarea.value = state.tfFiles[filename] || "";
  textarea.rows = Math.min(30, Math.max(8, state.tfFiles[filename].split("\n").length + 2));

  codeEl.style.display = "none";
  codeEl.parentNode.insertBefore(textarea, codeEl.nextSibling);
  textarea.focus();
}

/** Descarga todos los archivos TF como zip (JSZip) o individualmente como fallback. */
export function downloadAllTfFiles() {
  if (window.JSZip) {
    const zip = new JSZip();
    for (const [name, content] of Object.entries(state.tfFiles)) zip.file(name, content);
    zip.generateAsync({ type: "blob" }).then((blob) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "terraform-config.zip";
      a.click();
      URL.revokeObjectURL(url);
    });
  } else {
    for (const filename of Object.keys(state.tfFiles)) {
      setTimeout(() => downloadTfFile(filename), 100);
    }
  }
}

/** Barra de acciones de Terraform. */
export function showTfActionBar() {
  const old = document.getElementById("tf-action-bar");
  if (old) old.remove();

  const bar = document.createElement("div");
  bar.id = "tf-action-bar";
  bar.className = "tf-action-bar";

  const fileCount = Object.keys(state.tfFiles).length;
  const fileNames = Object.keys(state.tfFiles).join(", ");

  bar.innerHTML = `
    <div class="tf-bar-info">
      <span class="tf-bar-icon">${tfMark(20)}</span>
      <strong>TerraBot</strong>
      <span class="tf-bar-files">${fileCount} archivo(s): ${esc(fileNames)}</span>
      <span class="tf-bar-badge">IaC · Huawei Cloud</span>
      <button class="tf-bar-collapse" id="tf-bar-collapse" title="Colapsar">${chevron(16)}</button>
    </div>
    <div id="tf-bar-body" class="tf-bar-body">
      <div class="tf-rail" id="tf-rail">
        <div class="tf-rail-step" data-step="init"><span class="tf-rail-node">1</span><span class="tf-rail-label">init</span></div>
        <div class="tf-rail-step" data-step="validate"><span class="tf-rail-node">2</span><span class="tf-rail-label">validate</span></div>
        <div class="tf-rail-step" data-step="plan"><span class="tf-rail-node">3</span><span class="tf-rail-label">plan</span></div>
        <div class="tf-rail-step" data-step="apply"><span class="tf-rail-node">4</span><span class="tf-rail-label">apply</span></div>
      </div>
      <div class="tf-bar-actions">
        <button class="tf-btn tf-btn-secondary" id="tf-download-all" title="Descargar todos los archivos">
          ${download(16)} Descargar todo
        </button>
        <button class="tf-btn" id="tf-pipeline-btn" title="Ejecutar init → validate → plan">
          ${play(16)} Init + Validate + Plan
        </button>
        <button class="tf-btn tf-btn-apply" id="tf-apply-btn" title="terraform apply" disabled>
          ${check(16)} Apply
        </button>
        <button class="tf-btn tf-btn-destroy" id="tf-destroy-btn" title="terraform destroy" disabled>
          ${trash(16)} Destroy
        </button>
      </div>
      <div id="tf-output" class="tf-output" style="display:none"></div>
    </div>
  `;

  document.getElementById("messages").appendChild(bar);
  scrollToBottom();

  // Cableo handlers (sin onclick inline).
  document.getElementById("tf-bar-collapse").onclick = toggleTfBar;
  document.getElementById("tf-download-all").onclick = downloadAllTfFiles;
  document.getElementById("tf-pipeline-btn").onclick = runTfPipeline;
  document.getElementById("tf-apply-btn").onclick = () => runTfCommand("apply");
  document.getElementById("tf-destroy-btn").onclick = () => runTfCommand("destroy");
}

export function toggleTfBar() {
  const body = document.getElementById("tf-bar-body");
  const btn = document.getElementById("tf-bar-collapse");
  if (!body) return;
  if (body.style.display === "none") {
    body.style.display = "block";
    btn.classList.remove("collapsed");
  } else {
    body.style.display = "none";
    btn.classList.add("collapsed");
  }
}

export function hideTfActionBar() {
  const bar = document.getElementById("tf-action-bar");
  if (bar) bar.remove();
}

/** Escribe archivos TF al backend y luego corre un comando. */
async function writeAndRunTf(command) {
  if (!state.tfConversationId) {
    appendMessage("error", "No hay conversación activa con archivos Terraform.");
    return;
  }

  const outputEl = document.getElementById("tf-output");
  outputEl.style.display = "block";
  outputEl.innerHTML = `<div class="tf-step">${ICO.wait} Escribiendo archivos...</div>`;

  try {
    const files = Object.entries(state.tfFiles).map(([filename, content]) => ({ filename, content }));
    await api("/tf/write", {
      method: "POST",
      body: JSON.stringify({ conversation_id: state.tfConversationId, files }),
    });
    outputEl.innerHTML += `<div class="tf-step tf-step-ok">${ICO.ok} Archivos escritos</div>`;
  } catch (err) {
    outputEl.innerHTML += `<div class="tf-step tf-step-err">${ICO.err} Error escribiendo archivos: ${esc(err.message)}</div>`;
    return;
  }

  outputEl.innerHTML += `<div class="tf-step">${ICO.wait} terraform ${command}...</div>`;

  // apply y destroy mutan infra: pasan por el arnés de permisos. Según el modo
  // de la conversación se ejecutan, se proponen para aprobación, o se deniegan.
  if (command === "apply" || command === "destroy") {
    const steps0 = outputEl.querySelectorAll(".tf-step");
    steps0[steps0.length - 1].remove();
    return await ejecutarConAprobacion(outputEl, state.tfConversationId, command);
  }

  try {
    const result = await api("/tf/run", {
      method: "POST",
      body: JSON.stringify({ conversation_id: state.tfConversationId, command }),
      // apply/destroy crean/destruyen recursos reales (ECS, VPC, EIP) y pueden
      // tardar varios minutos, especialmente con auto-curación de flavors.
      timeoutMs: command === "apply" || command === "destroy" ? 600_000 : CONST.API_TIMEOUT_MS,
      retryCount: 0,
    });

    const steps = outputEl.querySelectorAll(".tf-step");
    const lastStep = steps[steps.length - 1];

    if (result.success) {
      lastStep.className = "tf-step tf-step-ok";
      lastStep.innerHTML = `${ICO.ok} terraform ${command} — OK`;
    } else {
      lastStep.className = "tf-step tf-step-err";
      lastStep.innerHTML = `${ICO.err} terraform ${command} — FALLÓ`;
    }

    const output = (result.stdout || "") + (result.stderr ? "\n" + result.stderr : "");
    if (output.trim()) {
      const pre = document.createElement("pre");
      pre.className = "tf-cli-output";
      pre.textContent = output.trim().slice(-3000);
      outputEl.appendChild(pre);
    }

    return result;
  } catch (err) {
    const steps = outputEl.querySelectorAll(".tf-step");
    const lastStep = steps[steps.length - 1];
    lastStep.className = "tf-step tf-step-err";
    lastStep.innerHTML = `${ICO.err} Error: ${esc(err.message)}`;
    return null;
  }
}

/** Corre un comando individual de terraform (init, validate, plan, apply, destroy). */
export async function runTfCommand(command) {
  if (state.tfPipelineRunning) return;
  state.tfPipelineRunning = true;
  disableTfButtons();
  if (command === "apply") setRailStep("apply", "active");

  const result = await writeAndRunTf(command);
  if (command === "apply") setRailStep("apply", result?.success ? "done" : "fail");

  state.tfPipelineRunning = false;
  enableTfButtons();
}

/** Pipeline completo: init → validate → plan con auto-curación. */
export async function runTfPipeline() {
  if (state.tfPipelineRunning) return;
  state.tfPipelineRunning = true;
  disableTfButtons();

  const outputEl = document.getElementById("tf-output");
  outputEl.style.display = "block";
  outputEl.innerHTML = `<div class="tf-step">${ICO.wait} Ejecutando pipeline (init → validate → plan)...</div>`;
  resetRail();
  setRailStep("init", "active");

  try {
    const files = Object.entries(state.tfFiles).map(([filename, content]) => ({ filename, content }));
    await api("/tf/write", {
      method: "POST",
      body: JSON.stringify({ conversation_id: state.tfConversationId, files }),
    });

    const result = await api("/tf/pipeline", {
      method: "POST",
      body: JSON.stringify({ conversation_id: state.tfConversationId, command: "pipeline" }),
      timeoutMs: 600_000,   // 10 min — init→validate→plan + auto-curación tarda varios minutos
      retryCount: 0,        // no reintentar un pipeline largo
    });

    outputEl.innerHTML = "";

    addPipelineStep(outputEl, "init", result.init);
    if (result.validate_result) addPipelineStep(outputEl, "validate", result.validate_result);
    if (result.plan_result) addPipelineStep(outputEl, "plan", result.plan_result);

    if (result.heal_attempts > 0) {
      outputEl.innerHTML += `<div class="tf-step ${result.healed ? 'tf-step-ok' : 'tf-step-warn'}">
        ${ICO.refresh} Auto-curación: ${result.heal_attempts} intento(s) — ${result.healed ? 'exitosa ' + ICO.ok : 'sin éxito ' + ICO.warn}
      </div>`;
    }

    const applyBtn = document.getElementById("tf-apply-btn");
    const destroyBtn = document.getElementById("tf-destroy-btn");
    if (result.validate_result?.success && result.plan_result?.success) {
      if (applyBtn) applyBtn.disabled = false;
      if (destroyBtn) destroyBtn.disabled = false;
      outputEl.innerHTML += `<div class="tf-step tf-step-ok">${ICO.ok} Pipeline completo — listo para <code>terraform apply</code></div>`;
    } else {
      outputEl.innerHTML += `<div class="tf-step tf-step-err">${ICO.err} Pipeline falló${result.error ? ': ' + esc(result.error) : ''}</div>`;
    }

    if (result.plan_result?.success && result.plan_result.stdout) {
      const pre = document.createElement("pre");
      pre.className = "tf-cli-output";
      const lines = result.plan_result.stdout.trim().split("\n");
      pre.textContent = lines.slice(-20).join("\n");
      outputEl.appendChild(pre);
    }
  } catch (err) {
    outputEl.innerHTML += `<div class="tf-step tf-step-err">${ICO.err} Error: ${esc(err.message)}</div>`;
  }

  state.tfPipelineRunning = false;
  enableTfButtonsWithState();
}

function addPipelineStep(container, command, result) {
  if (!result) return;
  const cls = result.success ? "tf-step-ok" : "tf-step-err";
  const icon = result.success ? ICO.ok : ICO.err;
  container.innerHTML += `<div class="tf-step ${cls}">${icon} terraform ${command} — ${result.success ? 'OK' : 'FALLÓ'}</div>`;
  setRailStep(command, result.success ? "done" : "fail");

  if (!result.success && result.stderr) {
    const pre = document.createElement("pre");
    pre.className = "tf-cli-output tf-cli-error";
    pre.textContent = result.stderr.trim().slice(-1500);
    container.appendChild(pre);
  }
}

function disableTfButtons() {
  document.querySelectorAll(".tf-btn").forEach((b) => { b.disabled = true; });
}

/** Marca el estado de un paso del rail (init/validate/plan/apply). */
function setRailStep(step, state) {
  const el = document.querySelector(`#tf-rail .tf-rail-step[data-step="${step}"]`);
  if (!el) return;
  el.classList.remove("rail-active", "rail-done", "rail-fail");
  if (state === "active") el.classList.add("rail-active");
  else if (state === "done") el.classList.add("rail-done");
  else if (state === "fail") el.classList.add("rail-fail");
}
function resetRail() {
  document.querySelectorAll("#tf-rail .tf-rail-step").forEach((s) => {
    s.classList.remove("rail-active", "rail-done", "rail-fail");
  });
}

function enableTfButtons() {
  document.querySelectorAll(".tf-btn").forEach((b) => { b.disabled = false; });
  const applyBtn = document.getElementById("tf-apply-btn");
  const destroyBtn = document.getElementById("tf-destroy-btn");
  if (applyBtn) applyBtn.disabled = true;
  if (destroyBtn) destroyBtn.disabled = true;
}

function enableTfButtonsWithState() {
  document.querySelectorAll(".tf-btn:not(.tf-btn-apply):not(.tf-btn-destroy)").forEach((b) => { b.disabled = false; });
}
