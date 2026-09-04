// Estado compartido de la aplicación (objeto mutable para live-binding entre módulos).
export const state = {
  agents: [],
  selectedAgentId: null,
  currentConversationId: null,
  conversations: [],
  isSending: false,
  connectionStatus: "ok",

  // Auth (AK/SK Huawei Cloud)
  credentials: { configured: false },

  // Contexto cloud resuelto vía IAM (verify): región + project_id.
  // Lo consume el command bar (.cmd-chips) del topbar.
  cloud: { region: null, projectId: null },

  // Terraform
  tfFiles: {},            // { "main.tf": "content...", ... }
  tfConversationId: null,
  tfPipelineRunning: false,

  // Grabación (STT)
  mediaRecorder: null,
  audioChunks: [],
  isRecording: false,

  // Archivo adjunto
  attachedFileText: null,
  attachedFileName: null,
};

export const CONST = {
  API_TIMEOUT_MS: 180_000,
  MAX_RETRIES: 2,
  RETRY_DELAY_MS: 2000,
};
