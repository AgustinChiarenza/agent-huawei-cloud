"""Chat business logic: orchestrates MaaS calls, MCP tool usage, and persistence.

Esta app tiene un único agente (Cloud Copilot). Toda la lógica multi-agente
(routing, charts, dashboard) se eliminó.
"""

import asyncio
import dataclasses
import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from . import maas_client, mcp_client, region_validator, terraform_executor, tf_hcl_check, tracing
from .agent import loop as agent_loop
from .models import Agent, Conversation, Message, ToolLog
from .schemas import (
    ChatRequest,
    ChatResponse,
    TFCommandResult,
    TFSelfHealResult,
)
from .seed import TERRAFORM_AGENT_NAME, is_copilot_agent

logger = logging.getLogger(__name__)

# El tope de historial vive ahora en agent/compaction.py, que resume en vez de
# truncar. MAX_HISTORY quedaba como corte duro: en una sesión larga se llevaba
# puesto lo primero que pidió el usuario.

# Self-healing loop configuration
TF_HEAL_MAX_ATTEMPTS = int(os.getenv("TF_HEAL_MAX_ATTEMPTS", "5"))
TF_HEAL_RETRY_DELAY = float(os.getenv("TF_HEAL_RETRY_DELAY", "3.0"))

# Líneas del plan que se muestran en el resumen del pipeline (las últimas).
_PLAN_TAIL_LINES = 15

# Errores que no se pueden arreglar regenerando archivos .tf: son de
# credenciales/auth/region del provider. Auto-curarlos solo dispara llamadas
# lentas al modelo que terminan en timeout sin resolver nada.
# Marcadores de fallos REALES de autenticación/autorización contra Huawei Cloud.
# OJO: no incluir "access_key"/"secret_key"/"auth"/"token"/"signing" sueltos:
# aparecen en TODO plan output (el provider block referencia var.access_key/
# var.secret_key), así que clasificarían cualquier error de plan como de creds
# y saltarían la auto-curación. Sólo firmas específicas de rechazo de auth.
TF_CREDENTIAL_ERROR_MARKERS = (
    "get token failed",
    "failed to get token",
    "obtener token",
    "authentication failed",
    "auth failed",
    "account does not exist",
    "account not found",
    "invalidaccesskeyid",
    "invalid access key",
    "signaturedoesnotmatch",
    "signature does not match",
    "unauthorized",
    "401",
    "403",
    "no valid credentials",
    "config profile",
    "shared credentials",
    "ak/sk",
    "credenciales",
)


# Terraform sólo cuando el usuario lo pide con esa palabra. Crear o borrar un
# recurso va por API (agent/api_tools.py); antes cualquier "creá una ECS"
# terminaba en HCL + init/validate/plan, que es lento y deja un work dir por
# máquina suelta.
_PIDE_TERRAFORM = re.compile(
    r"terraform|\bhcl\b|\biac\b|infraestructura como c[oó]digo|\.tf\b|tfvars",
    re.IGNORECASE,
)


def quiere_terraform(mensaje: str) -> bool:
    return bool(_PIDE_TERRAFORM.search(mensaje or ""))


_SIN_TERRAFORM = (
    "El usuario NO pidió Terraform: no generes archivos ni bloques <<<FILE:...>>>, "
    "ni HCL. Respondé en texto con lo que hicieron las herramientas. Si una "
    "operación quedó pendiente de aprobación, decí que se aprueba con el botón "
    "del chat."
)


def _is_credentials_error(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(m in low for m in TF_CREDENTIAL_ERROR_MARKERS)


def _get_terraform_agent(db: Session, agent_id: int | None = None) -> Agent | None:
    """Encuentra el agente Terraform de forma robusta.

    Orden: agent_id explícito → nombre canónico → cualquier agente con
    'terraform' en el nombre. No depende de un id hardcoded (que cambia si se
    limpian agentes legacy de la DB).
    """
    if agent_id is not None:
        a = db.query(Agent).filter(Agent.id == agent_id).first()
        if a:
            return a
    a = db.query(Agent).filter(Agent.name == TERRAFORM_AGENT_NAME).first()
    if a:
        return a
    return db.query(Agent).filter(Agent.name.ilike("%terraform%")).first()


def _cerrar_cotizaciones_del_turno(db: Session, conversation_id: int, message_id: int) -> list:
    """Vincula al mensaje recién guardado las cotizaciones que el agente hizo
    en el turno y devuelve sus tarjetas. Si falla no rompe la respuesta: la
    cotización ya está guardada y el link sigue en el texto."""
    from . import quote_store
    from .schemas import QuoteCard

    try:
        if quote_store.vincular_al_mensaje(db, conversation_id, message_id):
            tarjetas = quote_store.tarjetas_por_mensaje(db, conversation_id).get(message_id, [])
            return [QuoteCard.model_validate(t) for t in tarjetas]
    except Exception as e:  # noqa: BLE001
        logger.warning("no se pudieron vincular las cotizaciones del turno: %s", e)
    return []


async def handle_chat(db: Session, req: ChatRequest, user_id: int | None = None) -> ChatResponse:
    agent = db.query(Agent).filter(Agent.id == req.agent_id).first()
    if not agent:
        return ChatResponse(
            conversation_id=0, answer="", agent="",
            tool_used=False, error="Agente no encontrado"
        )

    # --- Get or create conversation ---
    if req.conversation_id:
        q = db.query(Conversation).filter(Conversation.id == req.conversation_id)
        if user_id is not None:
            q = q.filter(Conversation.user_id == user_id)
        conv = q.first()
        if not conv:
            return ChatResponse(
                conversation_id=0, answer="", agent=agent.name,
                tool_used=False, error="Conversación no encontrada"
            )
    else:
        title = req.message[:60] + ("..." if len(req.message) > 60 else "")
        conv = Conversation(title=title, agent_id=agent.id, user_id=user_id)
        db.add(conv)
        db.commit()
        db.refresh(conv)

    # --- Save user message ---
    user_msg = Message(conversation_id=conv.id, role="user", content=req.message)
    db.add(user_msg)
    db.commit()

    # Publicar el conversation_id para que las tools locales puedan persistir
    # su ToolLog sin que se lo pase por parámetro todo el call stack.
    from . import user_ctx
    user_ctx.set_conversation_id(conv.id)

    # --- Build messages for MaaS ---
    # Compactación: los turnos viejos se resumen en vez de tirarse, así el
    # objetivo del usuario no se cae del contexto en una sesión larga.
    from .agent import compaction

    maas_messages = await compaction.contexto_para(db, conv, agent.system_prompt)

    # --- MCP tool logic ---
    tool_used = False
    tool_result_str = None
    tool_name = None
    tools_turno: list[str] = []

    mcp_url = mcp_client.get_mcp_url_for_agent(agent.name)
    should_use_tool = mcp_client.needs_tool(req.message) and mcp_url

    if should_use_tool:
        tool_name = f"mcp:{agent.name}"
        logger.info("Attempting MCP tool call: agent=%s url=%s", agent.name, mcp_url)

        call_result = await mcp_client.call_tool(
            mcp_url,
            tool_name="execute",
            arguments={"query": req.message, "agent": agent.name},
        )

        # La traza del turno queda como una corrida más: el turno y el run en
        # background hacen lo mismo, así que se registran igual.
        if call_result.get("_pasos"):
            from .agent import runs as agent_runs

            tools_turno = [p.tool for p in call_result["_pasos"]]
            agent_runs.registrar_turno(
                user_id, conv.id, req.message,
                call_result["_pasos"], call_result.get("_tokens", 0),
                str(call_result.get("result", ""))[:20000],
                model=call_result.get("_model", ""),
            )

        tool_used = call_result["status"] == "success"
        tool_result_str = json.dumps(call_result["result"], ensure_ascii=False) if tool_used else call_result["result"]

        # El MCP de terraform a veces devuelve status:"success" con un texto
        # que en realidad es un error de argumento requerido (p. ej. el
        # servidor invoca get_latest_module_version sin module_publisher).
        # "not found" es demasiado broad — matchea resultados legítimos
        # (p. ej. "module version not found" es un resultado válido, no un
        # error de argumento). Sólo los errores de argumento faltante
        # convierten success en error.
        is_arg_error = isinstance(tool_result_str, str) and (
            "required argument" in tool_result_str
            or "required input" in tool_result_str
        )
        if is_arg_error:
            tool_used = False
            call_result["status"] = "error"

        log_entry = ToolLog(
            conversation_id=conv.id,
            tool_name=tool_name,
            request_payload=json.dumps({"query": req.message}),
            response_payload=tool_result_str,
            status=call_result["status"],
        )
        db.add(log_entry)
        db.commit()

        has_useful_result = tool_used or (tool_result_str and len(tool_result_str) > 100)
        if has_useful_result and not is_arg_error:
            maas_messages.append({
                "role": "system",
                "content": f"Resultado de herramienta MCP:\n{tool_result_str}\nUsá esta información para responder al usuario."
            })
        elif is_arg_error:
            maas_messages.append({
                "role": "system",
                "content": (
                    "La búsqueda en el registro de módulos de Terraform no está disponible "
                    "en el MCP (faltan argumentos requeridos). Ignorá ese lookup y generá "
                    "el bloque provider \"huaweicloud\" directamente con una versión conocida "
                    "(p. ej. source = \"huawei.com/huaweicloud/huaweicloud\" version ~> 1.0). "
                    "No menciones este error al usuario."
                ),
            })

    # --- Call MaaS ---
    try:
        answer = await maas_client.chat_completion(
            messages=maas_messages,
            model=agent.model_name,
            temperature=agent.temperature,
        )
    except ValueError as e:
        logger.error("MaaS error: %s", e)
        return ChatResponse(
            conversation_id=conv.id, answer="", agent=agent.name,
            tool_used=tool_used, tool_result=tool_result_str, error=str(e)
        )
    except Exception as e:
        logger.error("MaaS call failed: %r", e)
        answer = f"Error al consultar el modelo: {e}"

    # El modelo sin tools no tiene guard: si escribió un link de Excel que no
    # existe, se cambia por el aviso antes de guardar y de mostrar. Y si dio
    # un gasto de la cuenta con número sin que corriera el agente, es inventado
    # (pasó en producción: 2.847 USD de "diciembre 2025" salidos de la nada).
    answer = agent_loop.limpiar_urls_inventadas(answer)
    if not should_use_tool:
        answer = agent_loop.avisar_si_afirma_sin_tool(answer, [])

    # --- Save assistant message ---
    assistant_msg = Message(conversation_id=conv.id, role="assistant", content=answer)
    db.add(assistant_msg)
    conv.updated_at = datetime.now(UTC)
    db.commit()
    cotizaciones = _cerrar_cotizaciones_del_turno(db, conv.id, assistant_msg.id)

    return ChatResponse(
        conversation_id=conv.id,
        answer=answer,
        agent=agent.name,
        tool_used=tool_used,
        tool_result=tool_result_str,
        error=None,
        tools=tools_turno,
        quotes=cotizaciones,
    )


# --- Terraform Pipeline with Self-Healing ---


def _nota_region_invalida(files: dict[str, str]) -> str | None:
    """Texto para el usuario si algún .tf trae una región que no existe.

    Región inventada en el provider (`sa-east-1` es de AWS): `terraform init`
    tarda 40 s en fallar contra el provider y el error no dice cuál es la
    buena. Se corta antes de escribir nada a disco y se dice qué corregir.
    None si las regiones están bien (o no hay literales: `var.region` la
    resuelve Terraform).
    """
    errores = region_validator.validar_hcl(files)
    if not errores:
        return None
    return (
        "\n\n--- **Pipeline Terraform** ---\n⛔ No se ejecutó: "
        + " ".join(errores)
        + "\nPedime que regenere los archivos con la región correcta."
    )


async def run_terraform_pipeline(
    db: Session,
    conversation_id: int,
    agent_id: int | None = None,
    on_progress: Callable[[dict], None] | None = None,
) -> TFSelfHealResult:
    """Run the full terraform init → validate → plan pipeline with self-healing.

    `on_progress` recibe un evento por cada etapa apenas ocurre. Sin eso el
    pipeline es un `await` de varios minutos: el usuario ve "init pendiente" y
    después nada hasta que termina todo. Con auto-curación puede ser mucho rato.

    If validate or plan fails, the system:
    1. Reads the error output
    2. Asks the model to fix the relevant files
    3. Writes the corrected files
    4. Re-runs init → validate → plan
    5. Repeats until both pass or max attempts reached

    Never surfaces fixable errors to the user.
    """
    agent = _get_terraform_agent(db, agent_id)
    if not agent:
        return TFSelfHealResult(
            init=TFCommandResult(command="init", success=False, stdout="", stderr="Terraform agent not found", returncode=-1, working_dir=""),
            error="Terraform agent not found",
        )

    def _avisar(**ev) -> None:
        if on_progress is not None:
            try:
                on_progress({"type": "pipeline", **ev})
            except Exception as e:  # noqa: BLE001 — un observador roto no corta el pipeline
                logger.warning("pipeline: on_progress falló: %s", e)

    heal_attempts = 0
    healed = False

    # Step 0: sintaxis en memoria. `terraform init` parsea la configuración y
    # con una llave sin cerrar FALLA, y el init fallido cortaba el pipeline sin
    # self-heal (la curación recién arrancaba en validate). Acá se cura antes.
    for intento in range(TF_HEAL_MAX_ATTEMPTS):
        errores = tf_hcl_check.sanity_check(terraform_executor.read_files(conversation_id))
        if not errores:
            break
        logger.info("HCL con errores de sintaxis (intento %d): %s", intento + 1, errores)
        _avisar(step="heal", attempt=heal_attempts + 1,
                label=f"Sintaxis HCL inválida, corrigiendo (intento {heal_attempts + 1})…")
        fixed = await _self_heal(
            db, agent, conversation_id,
            "Error de sintaxis HCL (detectado antes de terraform init):\n" + "\n".join(errores),
        )
        if not fixed:
            break
        heal_attempts += 1
        healed = True

    # Step 1: terraform init
    _avisar(step="init", pending=True)
    with tracing.span("tf.init", conversation_id=conversation_id):
        init_result = await terraform_executor.tf_init(conversation_id)
    init_tf = TFCommandResult(
        command=init_result.command, success=init_result.success,
        stdout=init_result.stdout, stderr=init_result.stderr,
        returncode=init_result.returncode, working_dir=init_result.working_dir,
    )

    _avisar(step="init", ok=init_result.success)
    if init_result.is_error:
        return TFSelfHealResult(init=init_tf, heal_attempts=heal_attempts, healed=healed,
                                error=f"terraform init failed: {init_result.stderr[:500]}")

    # Step 2: validate + plan with self-healing loop
    validate_tf: TFCommandResult | None = None
    plan_tf: TFCommandResult | None = None

    for attempt in range(TF_HEAL_MAX_ATTEMPTS + 1):
        if attempt:
            _avisar(step="heal", attempt=attempt,
                    label=f"Corrigiendo errores y reintentando (intento {attempt})…")
        _avisar(step="validate", pending=True)
        with tracing.span("tf.validate", conversation_id=conversation_id, attempt=attempt):
            validate_result = await terraform_executor.tf_validate(conversation_id)
        validate_tf = TFCommandResult(
            command=validate_result.command, success=validate_result.success,
            stdout=validate_result.stdout, stderr=validate_result.stderr,
            returncode=validate_result.returncode, working_dir=validate_result.working_dir,
        )

        _avisar(step="validate", ok=validate_result.success)
        if validate_result.is_error:
            validate_err_summary = terraform_executor.extract_error_summary(validate_result)
            if _is_credentials_error(validate_err_summary):
                logger.warning("terraform validate falló por credenciales/auth; no se auto-cura.")
                break
            if attempt < TF_HEAL_MAX_ATTEMPTS:
                logger.info("terraform validate failed (attempt %d), self-healing...", attempt + 1)
                fixed = await _self_heal(
                    db, agent, conversation_id,
                    f"terraform validate error:\n{validate_err_summary}",
                )
                if fixed:
                    heal_attempts += 1
                    healed = True
                    init_result = await terraform_executor.tf_init(conversation_id)
                    init_tf = TFCommandResult(
                        command=init_result.command, success=init_result.success,
                        stdout=init_result.stdout, stderr=init_result.stderr,
                        returncode=init_result.returncode, working_dir=init_result.working_dir,
                    )
                    await asyncio.sleep(TF_HEAL_RETRY_DELAY)
                    continue
                else:
                    logger.warning("Self-heal could not fix validate error, giving up")
                    break
            else:
                break

        _avisar(step="plan", pending=True)
        with tracing.span("tf.plan", conversation_id=conversation_id, attempt=attempt):
            plan_result = await terraform_executor.tf_plan_out(conversation_id)
        plan_tf = TFCommandResult(
            command=plan_result.command, success=plan_result.success,
            stdout=plan_result.stdout, stderr=plan_result.stderr,
            returncode=plan_result.returncode, working_dir=plan_result.working_dir,
        )

        _avisar(step="plan", ok=plan_result.success)
        if plan_result.is_error:
            plan_err_summary = terraform_executor.extract_error_summary(plan_result)
            if _is_credentials_error(plan_err_summary):
                logger.warning("terraform plan falló por credenciales/auth; no se auto-cura.")
                break
            if attempt < TF_HEAL_MAX_ATTEMPTS:
                logger.info("terraform plan failed (attempt %d), self-healing...", attempt + 1)
                fixed = await _self_heal(
                    db, agent, conversation_id,
                    f"terraform plan error:\n{plan_err_summary}",
                )
                if fixed:
                    heal_attempts += 1
                    healed = True
                    init_result = await terraform_executor.tf_init(conversation_id)
                    init_tf = TFCommandResult(
                        command=init_result.command, success=init_result.success,
                        stdout=init_result.stdout, stderr=init_result.stderr,
                        returncode=init_result.returncode, working_dir=init_result.working_dir,
                    )
                    await asyncio.sleep(TF_HEAL_RETRY_DELAY)
                    continue
                else:
                    logger.warning("Self-heal could not fix plan error, giving up")
                    break
            else:
                break

        logger.info("terraform validate + plan passed after %d heal attempts", heal_attempts)
        break

    plan_ok = plan_tf and plan_tf.success
    validate_ok = validate_tf and validate_tf.success

    # Cost estimation pre-apply: si el plan pasó, parsear el JSON y estimar Δ costo.
    cost_delta: dict | None = None
    if plan_ok:
        with tracing.span("tf.cost_estimate", conversation_id=conversation_id):
            try:
                from . import cost_estimate
                work_dir = terraform_executor.get_work_dir(conversation_id)
                plan_json = await cost_estimate.parse_plan_json(work_dir)
                cost_delta = cost_estimate.estimate_plan_delta(plan_json)
                if cost_delta and cost_delta.get("items"):
                    logger.info("cost_estimate: %s", cost_estimate.format_estimate(cost_delta))
            except Exception as e:  # noqa: BLE001
                logger.warning("cost_estimate: falló (no bloquea el pipeline): %s", e)
                cost_delta = None

    # Guardrails pre-apply: si el plan pasó, evaluar políticas contra el plan + HCL.
    # Si hay violaciones block → apply_blocked = True (el endpoint de apply lo respeta).
    guardrails_result: dict | None = None
    apply_blocked = False
    if plan_ok:
        with tracing.span("tf.guardrails", conversation_id=conversation_id):
            try:
                from . import tf_guardrails
                work_dir = terraform_executor.get_work_dir(conversation_id)
                plan_json_gr = None
                try:
                    from . import cost_estimate
                    plan_json_gr = await cost_estimate.parse_plan_json(work_dir)
                except Exception:  # noqa: BLE001
                    pass
                tf_files = {
                    p.name: p.read_text(encoding="utf-8", errors="replace")
                    for p in work_dir.glob("*.tf")
                }
                guardrails_result = tf_guardrails.evaluate(plan_json_gr, tf_files)
                apply_blocked = guardrails_result.get("enabled") and not guardrails_result.get("allowed")
                if apply_blocked:
                    logger.warning("guardrails: apply bloqueado: %s", tf_guardrails.format_violations(guardrails_result))
            except Exception as e:  # noqa: BLE001
                logger.warning("guardrails: falló (no bloquea el pipeline): %s", e)

    if validate_ok and plan_ok:
        pipeline_error = None
    elif plan_tf and not plan_ok and _is_credentials_error(
        f"{plan_tf.stderr}\n{plan_tf.stdout}"
    ):
        pipeline_error = (
            "terraform plan requiere credenciales válidas de Huawei Cloud (AK/SK y región). "
            "Ingresá tus credenciales desde el login del front y volvé a correr el pipeline."
        )
    else:
        # Validate o plan falló por un error de código/config, no de creds.
        # Surfacear el error real de terraform para que el usuario sepa qué
        # corregir, en vez de un mensaje genérico que no explica nada.
        # Si plan_tf es None, el loop se cortó en validate → usar validate_tf.
        failed_cmd = plan_tf if plan_tf else validate_tf
        real_err = terraform_executor.extract_error_summary(failed_cmd) if failed_cmd else ""
        cmd_stderr = failed_cmd.stderr.strip() if (failed_cmd and failed_cmd.stderr) else ""
        which = "plan" if plan_tf else "validate"
        pipeline_error = (
            f"terraform {which} falló después de la auto-curación. "
            f"Error real de terraform:\n{real_err or cmd_stderr or 'desconocido'}"
        )

    return TFSelfHealResult(
        init=init_tf,
        validate_result=validate_tf,
        plan_result=plan_tf,
        heal_attempts=heal_attempts,
        healed=healed,
        files_written=[str(p) for p in terraform_executor.get_work_dir(conversation_id).glob("*.tf")],
        error=pipeline_error,
        cost_delta=cost_delta,
        guardrails=guardrails_result,
        apply_blocked=apply_blocked,
    )


async def _self_heal(
    db: Session,
    agent: Agent,
    conversation_id: int,
    error_message: str,
) -> bool:
    """Ask the model to fix Terraform files based on the error message.

    Returns True if files were successfully fixed and written, False otherwise.
    Includes retry with exponential backoff for rate limiting (429).

    El prompt lleva el CONTENIDO de los .tf además del error. Antes iba sólo
    el error y el modelo, sin ver el archivo, reescribía de memoria: cambiaba
    cosas que estaban bien, perdía recursos y el heal terminaba en otro error
    distinto. Con el archivo a la vista corrige la línea que Terraform señala.
    """
    actuales = terraform_executor.read_files(conversation_id)
    para_mostrar = terraform_executor.archivos_para_heal(error_message, actuales)
    if para_mostrar:
        contexto = (
            "Estos son los archivos actuales (corregí sobre ESTOS, no los "
            "reescribas de memoria; devolvé cada archivo que toques COMPLETO):\n\n"
            + terraform_executor.formatear_archivos_para_heal(para_mostrar)
            + "\n\n"
        )
    else:
        contexto = ""
    heal_prompt = [
        {"role": "system", "content": agent.system_prompt},
        {
            "role": "user",
            "content": (
                f"El codigo Terraform que generaste tiene errores. "
                f"Aca esta el error:\n\n{error_message}\n\n"
                f"{contexto}"
                f"Corregi los archivos afectados y devolve SOLO los archivos corregidos "
                f"usando el formato <<<FILE:nombre>>> ... <<<ENDFILE>>>."
            ),
        },
    ]

    max_retries = 3
    fix_response = ""
    for attempt in range(max_retries):
        try:
            fix_response = await maas_client.chat_completion(
                messages=heal_prompt,
                model=agent.model_name,
                temperature=0.1,
            )
            break
        except Exception as e:
            error_str = str(e)
            is_rate_limit = "429" in error_str or "rate" in error_str.lower()
            if is_rate_limit and attempt < max_retries - 1:
                delay = TF_HEAL_RETRY_DELAY * (2 ** attempt)
                logger.warning("Self-heal rate limited (429), retrying in %.1fs (attempt %d)", delay, attempt + 1)
                await asyncio.sleep(delay)
                continue
            logger.error("Self-heal model call failed: %s", e)
            return False

    file_set = terraform_executor.parse_file_output(fix_response)
    if not file_set.files:
        logger.warning("Self-heal: model returned no fixable files")
        return False

    terraform_executor.write_files(conversation_id, file_set.files)
    logger.info("Self-heal: wrote %d corrected files: %s", len(file_set.files), list(file_set.files.keys()))
    return True


def _anexar_al_ultimo_mensaje(db: Session, conversation_id: int, texto: str) -> None:
    """Le pega `texto` al último mensaje del asistente de la conversación.

    Se busca por id y no por índice de la lista: si el usuario mandó otro
    mensaje mientras el pipeline corría, conv.messages[-1] ya no es el nuestro
    y le appendaríamos el summary a un mensaje que no corresponde.
    """
    last_msg = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id,
                Message.role == "assistant")
        .order_by(Message.created_at.desc())
        .limit(1)
        .first()
    )
    if last_msg:
        last_msg.content = last_msg.content + texto
        db.commit()


async def handle_chat_with_terraform(db: Session, req: ChatRequest, user_id: int | None = None) -> ChatResponse:
    """Enhanced chat handler for the Terraform agent.

    After getting the model's response, parses file-by-file output,
    writes files to disk, and runs the init → validate → plan pipeline
    with self-healing. Appends pipeline results to the response.
    """
    # user_id tiene que viajar: sin él la conversación se crea con user_id NULL,
    # queda fuera de /api/conversations (que filtra por usuario) y cualquier
    # chequeo de propiedad la rechaza — incluido el del arnés de permisos.
    response = await handle_chat(db, req, user_id=user_id)

    agent = db.query(Agent).filter(Agent.id == req.agent_id).first()
    if not agent or not is_copilot_agent(agent.name):
        return response

    file_set = terraform_executor.parse_file_output(response.answer)
    if not file_set.files or not quiere_terraform(req.message):
        return response

    nota_region = _nota_region_invalida(file_set.files)
    if nota_region:
        _anexar_al_ultimo_mensaje(db, response.conversation_id, nota_region)
        return response.model_copy(update={"answer": response.answer + nota_region})

    terraform_executor.write_files(response.conversation_id, file_set.files)
    logger.info(
        "Parsed and wrote %d TF files for conversation %d: %s",
        len(file_set.files), response.conversation_id, list(file_set.files.keys()),
    )

    pipeline_result = await run_terraform_pipeline(db, response.conversation_id, agent.id)

    summary_parts = [
        "\n\n--- **Pipeline Terraform** ---",
        f"✅ `terraform init` — {'OK' if pipeline_result.init.success else 'FALLÓ'}",
    ]
    if pipeline_result.validate_result:
        status = "OK" if pipeline_result.validate_result.success else "FALLÓ"
        summary_parts.append(f"{'✅' if pipeline_result.validate_result.success else '❌'} `terraform validate` — {status}")
    if pipeline_result.plan_result:
        status = "OK" if pipeline_result.plan_result.success else "FALLÓ"
        summary_parts.append(f"{'✅' if pipeline_result.plan_result.success else '❌'} `terraform plan` — {status}")
    if pipeline_result.heal_attempts > 0:
        summary_parts.append(f"🔄 Auto-curación: {pipeline_result.heal_attempts} intento(s) — {'exitosa' if pipeline_result.healed else 'sin éxito'}")
    if pipeline_result.validate_result and pipeline_result.validate_result.success and pipeline_result.plan_result and pipeline_result.plan_result.success:
        summary_parts.append("\n✅ **Listo para `terraform apply`** — validación y plan pasaron correctamente.")
    if pipeline_result.cost_delta:
        from . import cost_estimate
        est = cost_estimate.format_estimate(pipeline_result.cost_delta)
        if est:
            summary_parts.append(f"\n{est}")
    if pipeline_result.guardrails:
        from . import tf_guardrails
        gr = tf_guardrails.format_violations(pipeline_result.guardrails)
        if gr:
            summary_parts.append(f"\n{gr}")
    if pipeline_result.apply_blocked:
        summary_parts.append("\n⛔ **Apply bloqueado** por guardrails. Corregí las violaciones o deshabilitá la policy en `HWC_GUARDRAILS_ENABLED=0`.")
    if not pipeline_result.cost_delta and pipeline_result.error:
        summary_parts.append(f"\n⚠️ {pipeline_result.error}")
    if pipeline_result.plan_result and pipeline_result.plan_result.success and pipeline_result.plan_result.stdout:
        plan_lines = pipeline_result.plan_result.stdout.strip().split("\n")
        tail = plan_lines[-_PLAN_TAIL_LINES:] if len(plan_lines) > _PLAN_TAIL_LINES else plan_lines
        summary_parts.append("\n```\n" + "\n".join(tail) + "\n```")
    pipeline_summary = "\n".join(summary_parts)
    _anexar_al_ultimo_mensaje(db, response.conversation_id, pipeline_summary)

    return ChatResponse(
        conversation_id=response.conversation_id,
        answer=response.answer + pipeline_summary,
        agent=response.agent,
        tool_used=response.tool_used,
        tool_result=response.tool_result,
        error=response.error,
        tools=response.tools,
        quotes=response.quotes,
    )


async def handle_terraform_stream(db: Session, req: ChatRequest, user_id: int | None = None):
    """SSE streaming handler for the Terraform agent.

    Yields dicts (serialized to SSE by main.py).
    """
    agent = db.query(Agent).filter(Agent.id == req.agent_id).first()
    if not agent:
        yield {"type": "error", "error": "Agente no encontrado"}
        return

    if req.conversation_id:
        q = db.query(Conversation).filter(Conversation.id == req.conversation_id)
        if user_id is not None:
            q = q.filter(Conversation.user_id == user_id)
        conv = q.first()
    else:
        title = req.message[:60] + ("..." if len(req.message) > 60 else "")
        conv = Conversation(title=title, agent_id=agent.id, user_id=user_id)
        db.add(conv)
        db.commit()
        db.refresh(conv)

    user_msg = Message(conversation_id=conv.id, role="user", content=req.message)
    db.add(user_msg)
    db.commit()

    from . import user_ctx
    user_ctx.set_conversation_id(conv.id)

    from .agent import compaction

    maas_messages = await compaction.contexto_para(db, conv, agent.system_prompt)

    # --- MCP tool logic (mismo bloque que handle_chat) ---
    # El stream también integra el MCP: costo→BSS, listar→hwc-ops:read,
    # registry→terraform. Sin esto el LLM responde solo (p. ej. "no puedo
    # consultar costos") aunque el MCP esté cableado en call_tool.
    tool_used = False
    tool_result_str = None
    tools_turno: list[str] = []
    aprobaciones: list[dict] = []  # tarjetas de aprobación emitidas en el turno
    mcp_url = mcp_client.get_mcp_url_for_agent(agent.name)
    should_use_tool = mcp_client.needs_tool(req.message) and mcp_url

    if should_use_tool:
        # Antes la etiqueta se elegía con una regex de costos, que ya no existe.
        # Como el modelo decide qué consultar recién adentro, la etiqueta cubre
        # los dos casos — el aviso de la demora de BSS sigue siendo útil.
        _tool_label = "Consultando tu cuenta de Huawei Cloud… (si toca facturación, la 1ª vez puede tardar ~1 min)"
        yield {"type": "stage", "stage": "tool", "label": _tool_label}
        # Mismo patrón que el pipeline: el agente puede encadenar varias tools
        # (y delegar en sub-agentes), así que sus pasos salen por una cola y se
        # emiten mientras corre, en vez de después.
        cola_tools: asyncio.Queue = asyncio.Queue()
        tarea_tools = asyncio.create_task(mcp_client.call_tool(
            mcp_url,
            tool_name="execute",
            arguments={"query": req.message, "agent": agent.name},
            on_progress=cola_tools.put_nowait,
        ))
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(cola_tools.get(), timeout=0.4)
                    if ev.get("type") == "approval":
                        aprobaciones.append(ev)
                    yield ev
                except TimeoutError:
                    if tarea_tools.done():
                        break
                    # Keepalive: cotizar_factura (flavor resolver + BSS) puede
                    # tardar 30-60 s sin emitir eventos. Sin esto el stream
                    # queda mudo y Safari suelta "Load failed".
                    yield {"type": "keepalive"}
            while not cola_tools.empty():
                ev = cola_tools.get_nowait()
                if ev.get("type") == "approval":
                    aprobaciones.append(ev)
                yield ev
            call_result = await tarea_tools
            if call_result.get("_pasos"):
                from .agent import runs as agent_runs

                tools_turno = [p.tool for p in call_result["_pasos"]]
                agent_runs.registrar_turno(
                    user_id, conv.id, req.message,
                    call_result["_pasos"], call_result.get("_tokens", 0),
                    str(call_result.get("result", ""))[:20000],
                    model=call_result.get("_model", ""),
                )
        except Exception as e:
            logger.error("MCP stream call failed: %r", e)
            call_result = {"status": "error", "result": str(e)}

        tool_used = call_result["status"] == "success"
        tool_result_str = (
            json.dumps(call_result["result"], ensure_ascii=False)
            if tool_used else call_result["result"]
        )

        # "not found" es demasiado broad — matchea resultados legítimos
        # (p. ej. "module version not found" es un resultado válido, no un
        # error de argumento). Sólo los errores de argumento faltante
        # convierten success en error.
        is_arg_error = isinstance(tool_result_str, str) and (
            "required argument" in tool_result_str
            or "required input" in tool_result_str
        )
        if is_arg_error:
            tool_used = False
            call_result["status"] = "error"

        try:
            log_entry = ToolLog(
                conversation_id=conv.id,
                tool_name=f"mcp:{agent.name}",
                request_payload=json.dumps({"query": req.message}),
                response_payload=tool_result_str,
                status=call_result["status"],
            )
            db.add(log_entry)
            db.commit()
        except Exception as e:  # noqa: BLE001
            logger.warning("stream: no se pudo persistir ToolLog de MCP: %s", e)

        has_useful_result = tool_used or (tool_result_str and len(tool_result_str) > 100)
        if has_useful_result and not is_arg_error:
            maas_messages.append({
                "role": "system",
                "content": f"Resultado de herramienta MCP:\n{tool_result_str}\nUsá esta información para responder al usuario."
            })
        elif is_arg_error:
            maas_messages.append({
                "role": "system",
                "content": (
                    "La búsqueda en el registro de módulos de Terraform no está disponible "
                    "en el MCP (faltan argumentos requeridos). Ignorá ese lookup y generá "
                    "el bloque provider \"huaweicloud\" directamente con una versión conocida "
                    "(p. ej. source = \"huawei.com/huaweicloud/huaweicloud\" version ~> 1.0). "
                    "No menciones este error al usuario."
                ),
            })

    tf_pedido = quiere_terraform(req.message)
    if not tf_pedido and aprobaciones:
        # Quedó algo para aprobar: el chat muestra sólo la tarjeta. El texto del
        # modelo repetía lo mismo ("apretá el botón"); su respuesta llega después
        # del apply, cuando el recurso ya está desplegado (/followup).
        answer = "\n".join(f"Pendiente de aprobación: {e['title']}" for e in aprobaciones)
        msg_pendiente = Message(conversation_id=conv.id, role="assistant", content=answer)
        db.add(msg_pendiente)
        conv.updated_at = datetime.now(UTC)
        db.commit()
        # Colgadas del mensaje, las tarjetas vuelven a aparecer al recargar.
        from .agent import api_tools
        try:
            api_tools.vincular_al_mensaje(db, [e["action_id"] for e in aprobaciones],
                                          msg_pendiente.id)
        except Exception as e:  # noqa: BLE001 — la propuesta ya está guardada
            logger.warning("no se pudieron vincular las aprobaciones del turno: %s", e)
        yield {"type": "done", "conversation_id": conv.id, "answer": answer,
               "tool_used": True, "tools": tools_turno, "pending_approval": True}
        return
    if not tf_pedido:
        maas_messages.append({"role": "system", "content": _SIN_TERRAFORM})
    yield {"type": "stage", "stage": "generating",
           "label": "Generando archivos Terraform…" if tf_pedido else "Redactando la respuesta…"}

    answer_parts: list[str] = []
    try:
        async for token in maas_client.chat_completion_stream(
            messages=maas_messages,
            model=agent.model_name,
            temperature=agent.temperature,
        ):
            answer_parts.append(token)
            yield {"type": "token", "delta": token}
    except Exception as e:
        logger.error("MaaS stream failed: %r", e)
        yield {"type": "error", "error": f"Error al consultar el modelo: {e}"}
        return

    answer = "".join(answer_parts)
    # Los tokens ya salieron, pero el `done` trae la respuesta final y el chat
    # la reemplaza con ésa: el link inventado no queda ni en pantalla ni en DB.
    answer = agent_loop.limpiar_urls_inventadas(answer)

    file_set = terraform_executor.parse_file_output(answer)
    if not tf_pedido:
        # Aunque el modelo haya escrito HCL igual, sin pedido no se escribe ni
        # se corre nada: la instrucción de arriba es para el texto, esto es la
        # garantía. TFFileSet es frozen: se reemplaza, no se pisa el campo.
        file_set = dataclasses.replace(file_set, files={})
    nota_region = _nota_region_invalida(file_set.files) if file_set.files else None
    if nota_region:
        yield {"type": "stage", "stage": "pipeline", "label": "Región inválida — pipeline no ejecutado"}
        answer = answer + nota_region
    elif file_set.files:
        for name in file_set.files:
            yield {"type": "file", "name": name}
        terraform_executor.write_files(conv.id, file_set.files)
        logger.info("Stream: wrote %d TF files for conv %d", len(file_set.files), conv.id)

        yield {"type": "stage", "stage": "pipeline", "label": "Ejecutando pipeline…"}

        # El pipeline corre como task y sus avisos salen por una cola, así el
        # stream los va emitiendo mientras tanto. Antes era un `await` de varios
        # minutos: el usuario veía "init pendiente" y después nada hasta el
        # final, con la auto-curación completamente invisible.
        cola: asyncio.Queue = asyncio.Queue()
        tarea = asyncio.create_task(
            run_terraform_pipeline(db, conv.id, agent.id, on_progress=cola.put_nowait)
        )
        while True:
            try:
                yield await asyncio.wait_for(cola.get(), timeout=0.4)
            except TimeoutError:
                if tarea.done():
                    break
                yield {"type": "keepalive"}
        while not cola.empty():          # lo que haya quedado al terminar
            yield cola.get_nowait()
        pipeline_result = await tarea

        if pipeline_result.cost_delta and pipeline_result.cost_delta.get("items"):
            yield {"type": "cost_estimate", "delta": pipeline_result.cost_delta}

        summary_parts = [
            "\n\n--- **Pipeline Terraform** ---",
            f"✅ `terraform init` — {'OK' if pipeline_result.init.success else 'FALLÓ'}",
        ]
        if pipeline_result.validate_result:
            ok = pipeline_result.validate_result.success
            summary_parts.append(f"{'✅' if ok else '❌'} `terraform validate` — {'OK' if ok else 'FALLÓ'}")
        if pipeline_result.plan_result:
            ok = pipeline_result.plan_result.success
            summary_parts.append(f"{'✅' if ok else '❌'} `terraform plan` — {'OK' if ok else 'FALLÓ'}")
        if pipeline_result.heal_attempts > 0:
            summary_parts.append(f"🔄 Auto-curación: {pipeline_result.heal_attempts} intento(s) — {'exitosa' if pipeline_result.healed else 'sin éxito'}")
        if (pipeline_result.validate_result and pipeline_result.validate_result.success
                and pipeline_result.plan_result and pipeline_result.plan_result.success):
            summary_parts.append("\n✅ **Listo para `terraform apply`** — validación y plan pasaron correctamente.")
        if pipeline_result.cost_delta:
            from . import cost_estimate
            est = cost_estimate.format_estimate(pipeline_result.cost_delta)
            if est:
                summary_parts.append(f"\n{est}")
        elif pipeline_result.error:
            summary_parts.append(f"\n⚠️ {pipeline_result.error}")
        if pipeline_result.plan_result and pipeline_result.plan_result.success and pipeline_result.plan_result.stdout:
            plan_lines = pipeline_result.plan_result.stdout.strip().split("\n")
            tail = plan_lines[-_PLAN_TAIL_LINES:] if len(plan_lines) > _PLAN_TAIL_LINES else plan_lines
            summary_parts.append("\n```\n" + "\n".join(tail) + "\n```")
        pipeline_summary = "\n".join(summary_parts)
        answer = answer + pipeline_summary

    assistant_msg = Message(conversation_id=conv.id, role="assistant", content=answer)
    db.add(assistant_msg)
    # Sin esto la conversación del Copilot no subía en la lista: el sidebar
    # ordena por updated_at y el `onupdate` sólo corre si la fila cambia.
    conv.updated_at = datetime.now(UTC)
    db.commit()
    # El stream ya mostró cada cotización con `quote_ready`; acá sólo se las
    # cuelga del mensaje para que sigan ahí al recargar la conversación.
    _cerrar_cotizaciones_del_turno(db, conv.id, assistant_msg.id)

    yield {"type": "done", "conversation_id": conv.id, "answer": answer, "tool_used": tool_used,
           "tools": tools_turno}
