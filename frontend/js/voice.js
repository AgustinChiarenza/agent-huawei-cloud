import { state, CONST } from "./state.js";
import { authHeaders } from "./api.js";
import { appendMessage } from "./render.js";
import { sendMessageWithVoice } from "./chat.js";

export function toggleRecording() {
  if (state.isRecording) stopRecording();
  else startRecording();
}

async function startRecording() {
  if (state.isSending) return;

  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    state.mediaRecorder = new MediaRecorder(stream, { mimeType: "audio/webm;codecs=opus" });
    state.audioChunks = [];

    state.mediaRecorder.ondataavailable = (e) => {
      if (e.data.size > 0) state.audioChunks.push(e.data);
    };

    state.mediaRecorder.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop());
      const blob = new Blob(state.audioChunks, { type: "audio/webm" });
      await sendAudioForTranscription(blob);
    };

    state.mediaRecorder.start();
    state.isRecording = true;
    updateMicUI();
  } catch (err) {
    appendMessage("error", `No se pudo acceder al microfono: ${err.message}`);
  }
}

function stopRecording() {
  if (state.mediaRecorder && state.mediaRecorder.state !== "inactive") {
    state.mediaRecorder.stop();
  }
  state.isRecording = false;
  updateMicUI();
}

function updateMicUI() {
  const btn = document.getElementById("mic-btn");
  if (state.isRecording) {
    btn.classList.add("recording");
    btn.title = "Detener grabacion";
  } else {
    btn.classList.remove("recording");
    btn.title = "Hablar";
  }
}

async function sendAudioForTranscription(blob) {
  const micBtn = document.getElementById("mic-btn");
  micBtn.disabled = true;

  appendMessage("tool-info", "Procesando voz...");

  try {
    const formData = new FormData();
    formData.append("audio", blob, "recording.webm");

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 30_000);

    const res = await fetch("/api/stt", {
      method: "POST",
      headers: authHeaders(),
      body: formData,
      signal: controller.signal,
    });
    clearTimeout(timer);

    if (!res.ok) {
      const errText = await res.text().catch(() => "");
      throw new Error(`STT error: ${errText}`);
    }

    const data = await res.json();
    const transcript = data.transcript || "";

    const lastMsg = document.querySelector(".msg.tool-info:last-of-type");
    if (lastMsg && lastMsg.textContent.includes("Procesando voz")) lastMsg.remove();

    if (!transcript.trim()) {
      appendMessage("tool-info", "No se detecto voz. Intentalo de nuevo.");
    } else {
      sendMessageWithVoice(transcript);
    }
  } catch (err) {
    const lastMsg = document.querySelector(".msg.tool-info:last-of-type");
    if (lastMsg && lastMsg.textContent.includes("Procesando voz")) lastMsg.remove();
    appendMessage("error", `Error de STT: ${err.message}`);
  }

  micBtn.disabled = false;
}
