from datetime import UTC, datetime

from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from .database import Base


def _utcnow() -> datetime:
    """UTC now timezone-aware (datetime.utcnow está deprecado)."""
    return datetime.now(UTC)


class User(Base):
    """Usuario de la app (multi-tenant). Login con email + password (bcrypt)."""

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), nullable=False, unique=True, index=True)
    password_hash = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)
    is_admin = Column(Boolean, default=False)
    created_at = Column(DateTime, default=_utcnow)

    huawei_credential = relationship(
        "HuaweiCredential", back_populates="user", cascade="all, delete-orphan"
    )
    conversations = relationship("Conversation", back_populates="user")


class HuaweiCredential(Base):
    """AK/SK + región de Huawei Cloud de un usuario, cifradas en reposo (Fernet).

    N:N con user — un usuario puede tener varias cuentas Huawei (prod, dev, otra
    región). Una y sólo una está marcada `is_active` por usuario (la que se usa por
    defecto en requests sin header `X-Credential-Id`). `alias` es un label libre
    ("prod", "dev-la-south-2", …) para el selector del topbar.

    Las AK/SK se desencriptan solo en memoria para pasarlas al subprocess de
    Terraform / clientes SDK; nunca se loguean ni se vuelcan a os.environ del padre.
    """

    __tablename__ = "huawei_credentials"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    access_key_enc = Column(Text, nullable=False)
    secret_key_enc = Column(Text, nullable=False)
    region = Column(String(64), nullable=False)
    alias = Column(String(64), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    user = relationship("User", back_populates="huawei_credential")


class Agent(Base):
    __tablename__ = "agents"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    system_prompt = Column(Text, nullable=False)
    model_name = Column(String(100), nullable=False)
    temperature = Column(Float, default=0.7)
    enabled = Column(Boolean, default=True)
    is_multi = Column(Boolean, default=False)
    created_at = Column(DateTime, default=_utcnow)

    conversations = relationship("Conversation", back_populates="agent")


class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)  # multi-tenant
    # Cuánto se le permite al agente en esta conversación: solo_lectura | plan |
    # apply_auto (ver app/agent/permissions.py). Default "plan", que es lo que la
    # app ya hacía: planifica sola, y mutar lo pide el usuario.
    permission_mode = Column(String(16), nullable=False, server_default="plan")
    # Resumen de los turnos que ya salieron del contexto (ver agent/compaction).
    # Es también el "resumen de sesión" al retomar una conversación vieja.
    summary = Column(Text, nullable=True)
    summary_upto_id = Column(Integer, nullable=True)  # hasta qué mensaje cubre
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    agent = relationship("Agent", back_populates="conversations")
    user = relationship("User", back_populates="conversations")
    # cascade: al borrar una conversación, sus mensajes y tool_logs quedaban
    # huérfanos en la DB (no se borraban). delete-orphan los limpia automáticamente.
    messages = relationship("Message", back_populates="conversation",
                            order_by="Message.created_at", cascade="all, delete-orphan")
    tool_logs = relationship("ToolLog", back_populates="conversation",
                             cascade="all, delete-orphan")


class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False)
    role = Column(String(20), nullable=False)  # "user" or "assistant"
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=_utcnow)

    conversation = relationship("Conversation", back_populates="messages")


class ToolLog(Base):
    __tablename__ = "tool_logs"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False)
    tool_name = Column(String(100), nullable=False)
    request_payload = Column(Text, nullable=True)
    response_payload = Column(Text, nullable=True)
    status = Column(String(20), nullable=False)  # "success", "error", "skipped"
    created_at = Column(DateTime, default=_utcnow)

    conversation = relationship("Conversation", back_populates="tool_logs")


class Insight(Base):
    """Alerta proactiva generada por el agente IA a partir de un detector."""

    __tablename__ = "insights"

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(40), nullable=False)  # idle|stopped_billable|cpu_spike|cost_projection|new_stopped|...
    severity = Column(String(20), nullable=False)  # info|warn|critical
    title = Column(String(255), nullable=False)
    body = Column(Text, nullable=False)
    data_json = Column(Text, nullable=True)
    fingerprint = Column(String(120), nullable=False, index=True)  # dedup estable
    acknowledged = Column(Boolean, default=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)  # multi-tenant
    created_at = Column(DateTime, default=_utcnow)


class DailyReport(Base):
    """Reporte diario generado por el agente IA (1 por fecha por usuario)."""

    __tablename__ = "daily_reports"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(String(10), nullable=False, index=True)  # YYYY-MM-DD
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)  # multi-tenant
    body_md = Column(Text, nullable=False)
    data_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)

    __table_args__ = (UniqueConstraint("user_id", "date", name="uq_daily_reports_user_date"),)


class AppSetting(Base):
    """Settings clave-valor persistidos (budget mensual, umbrales, etc.).
    Overridea a los defaults de env cuando están seteados. Por usuario."""

    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)  # multi-tenant
    key = Column(String(64), nullable=False)
    value = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_app_settings_user_key"),)


class AgentRun(Base):
    """Una corrida del agente que sobrevive al turno que la pidió.

    El loop normal vive dentro de un request: arranca, encadena y devuelve. Para
    un pedido largo —"revisá toda la cuenta y armame un informe"— eso obliga a
    dejar el HTTP colgado varios minutos. Un run corre en background y deja acá
    su estado y sus pasos, así se puede seguir desde otra pestaña, o más tarde.

    Es también la traza que necesita el panel de runs: qué tools usó, cuántos
    pasos, cuántos tokens.
    """

    __tablename__ = "agent_runs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=True, index=True)
    goal = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, default="running", index=True)  # running|done|failed|cancelled
    steps_json = Column(Text, nullable=True)   # [{tool, ok, ms}] — se va llenando
    result = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    tokens = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=_utcnow)
    finished_at = Column(DateTime, nullable=True)


class ProposedAction(Base):
    """Acción correctiva propuesta por el loop proactivo a partir de un finding
    FinOps (idle, evs_unused, elb_no_backends…). Flujo: pending → approved → applied
    (o rejected/failed). Ejecución gated 2 pasos: approve (ver) → apply (ejecutar)."""

    __tablename__ = "proposed_actions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    kind = Column(String(32), nullable=False)  # stop_ecs|start_ecs|resize_ecs|delete_evs|delete_elb
    target_type = Column(String(20), nullable=False)  # ecs|evs|elb
    target_id = Column(String(128), nullable=False)
    target_name = Column(String(255), nullable=True)
    reason = Column(String(500), nullable=False)
    params_json = Column(Text, nullable=True)  # flavor, region, etc.
    status = Column(String(16), nullable=False, default="pending", index=True)  # pending|approved|rejected|applied|failed
    result_json = Column(Text, nullable=True)  # output de la ejecución
    created_at = Column(DateTime, default=_utcnow)
    resolved_at = Column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("user_id", "kind", "target_id", "status", name="uq_action_pending_dedup"),)


class Quote(Base):
    """Una cotización guardada.

    Es un **snapshot**, no una consulta viva: los precios de Huawei cambian, y
    una cotización que ya se mandó tiene que seguir diciendo lo que decía el día
    que se mandó. Por eso se guardan las dos cosas:

    - `request_json`: qué se pidió (región, flavor, discos, EIP…). Permite
      reabrirla y volver a cotizar con precios de hoy, o clonarla y variar algo.
    - `lines_json` / `totals_json`: qué se coteó y cuánto dio **entonces**. Es lo
      que se exporta a Excel y lo que se muestra al reabrir.

    `source` dice si el precio salió del rating de BSS (con el descuento de la
    cuenta) o del catálogo estático de lista: dos cotizaciones del mismo pedido
    pueden diferir por eso y hay que poder distinguirlas.
    """

    __tablename__ = "quotes"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    name = Column(String(255), nullable=False)
    region = Column(String(64), nullable=False)
    billing_mode = Column(String(16), nullable=False, default="on_demand")
    period_type = Column(Integer, nullable=True)
    period_num = Column(Integer, nullable=True)
    request_json = Column(Text, nullable=False)
    lines_json = Column(Text, nullable=False)
    totals_json = Column(Text, nullable=False)
    currency = Column(String(16), nullable=True)
    source = Column(String(16), nullable=False, default="bss")  # bss|catalog
    # De qué conversación salió (None si vino de la vista del cotizador) y a qué
    # respuesta del asistente pertenece. El mensaje no existe todavía cuando se
    # cotiza —se guarda al cerrar el turno—, así que `message_id` se completa
    # después: ver `quote_store.vincular_al_mensaje`. Con esto la conversación
    # vuelve a mostrar el botón de descarga al recargarse.
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id"), nullable=True)
    created_at = Column(DateTime, default=_utcnow, index=True)
