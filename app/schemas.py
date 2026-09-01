from pydantic import BaseModel
from typing import Optional
from datetime import datetime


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


class ChatResponse(BaseModel):
    conversation_id: int
    answer: str
    agent: str
    tool_used: bool
    tool_result: Optional[str] = None
    error: Optional[str] = None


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


class LoginResponse(BaseModel):
    configured: bool
    access_key: str
    secret_key: str
    region: str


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
