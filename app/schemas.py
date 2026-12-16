from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

# --- Agent ---

class AgentOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    system_prompt: str
    model_name: str
    temperature: float
    enabled: bool
    is_multi: bool = False
    created_at: datetime

    class Config:
        from_attributes = True


# --- Chat ---

class ChatRequest(BaseModel):
    agent_id: int
    message: str
    conversation_id: Optional[int] = None


class QuoteCard(BaseModel):
    """Una cotización hecha en el turno, para el botón de descarga del chat.
    Misma forma que el evento `quote_ready` del stream."""
    quote_id: int
    url: str
    name: str
    totals: dict[str, float] = {}
    source: str = "bss"


class ChatResponse(BaseModel):
    conversation_id: int
    answer: str
    agent: str
    tool_used: bool
    tool_result: Optional[str] = None
    error: Optional[str] = None
    # Qué herramientas corrieron en el turno: el chat lo muestra al pie de la
    # respuesta. Vacío = respuesta del modelo solo, sin datos de la cuenta.
    tools: list[str] = []
    # Cotizaciones guardadas en el turno. El stream las manda como evento
    # `quote_ready` a medida que salen; acá van todas juntas al final.
    quotes: list[QuoteCard] = []


# --- Conversation ---

class ConversationOut(BaseModel):
    id: int
    title: Optional[str] = None
    agent_id: int
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class MessageOut(BaseModel):
    id: int
    conversation_id: int
    role: str
    content: str
    created_at: datetime
    # Ver ChatResponse.tools: lo mismo, reconstruido de la traza al recargar.
    tools: list[str] = []
    # Cotizaciones que se hicieron en este turno: sin esto el botón de descarga
    # vivía sólo en el evento del stream y desaparecía al reabrir el chat.
    quotes: list[QuoteCard] = []
    # Tarjetas de aprobación de operaciones por API (crear/borrar), con su
    # estado actual: lo mismo que `quotes`, para que no desaparezcan al recargar.
    approvals: list[dict] = []

    class Config:
        from_attributes = True


class ConversationDetail(BaseModel):
    id: int
    title: Optional[str] = None
    agent_id: int
    created_at: datetime
    updated_at: datetime
    messages: list[MessageOut] = []

    class Config:
        from_attributes = True


# --- Auth (login AK/SK Huawei Cloud) ---

class LoginRequest(BaseModel):
    access_key: str
    secret_key: str
    region: Optional[str] = None
    alias: Optional[str] = None


class LoginResponse(BaseModel):
    configured: bool
    access_key: str
    secret_key: str
    region: str
    # Id de la cred recién guardada: el front lo necesita para poder deshacer
    # SÓLO esta cuenta si la verificación contra Huawei falla (antes borraba todas).
    credential_id: int | None = None


# --- Usuarios de la app (multi-tenant) ---

class UserCreate(BaseModel):
    email: str
    password: str
    # `is_admin` NO se acepta del cliente: era escalación de privilegios directa
    # (cualquiera podía registrarse como admin). El rol lo decide el server.


class UserOut(BaseModel):
    id: int
    email: str
    is_active: bool
    is_admin: bool
    created_at: datetime

    class Config:
        from_attributes = True


class LoginAppRequest(BaseModel):
    email: str
    password: str


class PasswordChange(BaseModel):
    """Cambio de password del usuario logueado.

    Pide la actual aunque el JWT ya pruebe quién sos: un token robado (o una
    sesión abierta en una máquina ajena) alcanzaría para quedarse con la cuenta
    si el cambio sólo dependiera de estar autenticado.
    """

    current_password: str
    # El mínimo es el mismo que el de /api/users/register. Si acá fuera más
    # laxo, cambiar la password sería la forma de esquivar la regla del alta.
    new_password: str = Field(..., min_length=8, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: "UserOut"


# --- MCP ---

class MCPHealthResponse(BaseModel):
    terraform: dict


# --- TTS ---

class TTSRequest(BaseModel):
    text: str


# --- Tool Log ---

class ToolLogOut(BaseModel):
    id: int
    conversation_id: int
    tool_name: str
    request_payload: Optional[str] = None
    response_payload: Optional[str] = None
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


# --- Terraform Execution ---

class TFFileContent(BaseModel):
    filename: str
    content: str


class TFWriteRequest(BaseModel):
    conversation_id: int
    files: list[TFFileContent]


class TFCommandRequest(BaseModel):
    conversation_id: int
    command: str  # init, validate, plan, apply, destroy


class TFCommandResult(BaseModel):
    command: str
    success: bool
    stdout: str
    stderr: str
    returncode: int
    working_dir: str


class TFSelfHealResult(BaseModel):
    """Result of the full init → validate → plan pipeline with self-healing."""
    init: TFCommandResult
    validate_result: Optional[TFCommandResult] = None
    plan_result: Optional[TFCommandResult] = None
    heal_attempts: int = 0
    healed: bool = False
    files_written: list[str] = []
    error: Optional[str] = None
    cost_delta: Optional[dict] = None  # estimación Δ costo pre-apply (cost_estimate.estimate_plan_delta)
    guardrails: Optional[dict] = None  # resultado de tf_guardrails.evaluate (pre-apply)
    apply_blocked: bool = False  # True si guardrails bloquea el apply


class TFImportRequest(BaseModel):
    """Body para /api/tf/import — traer infra existente al state."""
    resource_type: str  # ecs, vpc, evs, eip, elb, rds, subnet, nat
    resource_id: str
    name: str
    region: Optional[str] = None


class TFModuleInstantiateRequest(BaseModel):
    """Body para /api/tf/modules/{name}/instantiate."""
    params: dict = {}
    conversation_id: Optional[int] = None


class TFDriftRequest(BaseModel):
    """Body para /api/tf/drift* y /api/tf/guardrails/evaluate."""
    conversation_id: int


# --- Observabilidad (Huawei Cloud en tiempo real) ---

class ObsMetricRequest(BaseModel):
    namespace: str
    metric_name: str
    dim_key: str
    dim_value: str
    period: int = 300
    window_min: int = 15


class ObsResourceMetricsRequest(BaseModel):
    resource_type: str  # ecs | rds | elb
    resource_id: str
    window_min: int = 15
    period: int = 300


# Resolver forward refs (TokenOut -> UserOut).
TokenOut.model_rebuild()
