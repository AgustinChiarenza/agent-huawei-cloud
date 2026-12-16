"""Acciones correctivas propuestas a partir de findings FinOps.

El loop proactivo (`insights_loop`) llama a `propose_from_finding` por cada finding
nuevo. Si el finding mapea a una acción accionable (idle severo → stop, evs_unused →
delete, elb_no_backends → delete), se crea un `ProposedAction` pending (con dedup).
El usuario ve la cola en el front y aprueba/rechaza. `execute` (Fase 4) corre la
acción vía SDK (stop/start/delete) o Terraform (resize).

Módulo separado de insights_service para evitar imports circulares (insights_loop
importa actions lazy).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from .models import ProposedAction

logger = logging.getLogger(__name__)

# Idle CPU severo: solo proponer stop si CPU < 10% (no todo idle < 20%).
IDLE_STOP_CPU_PCT = 10.0

# Mapping finding.kind → (action_kind, target_type). None si no se auto-propone.
_FINDING_TO_ACTION: dict[str, tuple[str, str] | None] = {
    "idle": ("stop_ecs", "ecs"),
    "evs_unused": ("delete_evs", "evs"),
    "elb_no_backends": ("delete_elb", "elb"),
    # No auto-proponer:
    "stopped_billable": None,  # stopped pay-per-use no factura; no acción obvia
    "cpu_spike": None,         # upsizing requiere análisis; on-demand via rightsizing
    "cost_projection": None,
    "cost_anomaly": None,
    "sg_open": None,           # seguridad, no FinOps
    "elb_5xx": None,
    "cts_security": None,
    "no_metrics": None,
    "disk_full": None,
    "rds_cpu_high": None,
    "cce_cpu_high": None,
    "cts_disabled": None,
    "iam_disabled": None,
}


def _target_from_finding(kind: str, data: dict[str, Any]) -> tuple[str, str] | None:
    """Extrae (target_id, target_name) del data del finding. None si no hay id."""
    tid = data.get("id")
    if not tid:
        return None
    return (str(tid), data.get("name"))


def propose_from_finding(
    db: Session, finding_kind: str, finding_data: dict[str, Any], finding_title: str, user_id: int
) -> ProposedAction | None:
    """Crea un ProposedAction pending a partir de un finding, si aplica.

    Reglas:
    - idle: solo si cpu_avg < IDLE_STOP_CPU_PCT (10%). idle moderado (10-20%) no.
    - dedup: si ya existe pending para (user, kind, target) → no recrea.
    - finding sin id → None.

    Devuelve la acción creada o None.
    """
    mapping = _FINDING_TO_ACTION.get(finding_kind)
    if not mapping:
        return None
    action_kind, target_type = mapping

    # idle: filtrar por cpu_avg severo.
    if finding_kind == "idle":
        cpu = finding_data.get("cpu_avg")
        if cpu is None or cpu >= IDLE_STOP_CPU_PCT:
            return None

    tgt = _target_from_finding(finding_kind, finding_data)
    if not tgt:
        return None
    target_id, target_name = tgt

    # Dedup: si ya hay pending para (user, kind, target) → skip.
    existing = db.query(ProposedAction).filter(
        ProposedAction.user_id == user_id,
        ProposedAction.kind == action_kind,
        ProposedAction.target_id == target_id,
        ProposedAction.status == "pending",
    ).first()
    if existing:
        return None

    reason = finding_title
    params: dict[str, Any] = {}
    if finding_kind == "idle":
        params["cpu_avg"] = finding_data.get("cpu_avg")

    action = ProposedAction(
        user_id=user_id,
        kind=action_kind,
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
        reason=reason,
        params_json=json.dumps(params) if params else None,
        status="pending",
    )
    db.add(action)
    db.commit()
    logger.info("actions: propuso %s para %s %s (user %d)", action_kind, target_type, target_id, user_id)
    return action


def list_pending(db: Session, user_id: int) -> list[ProposedAction]:
    return db.query(ProposedAction).filter(
        ProposedAction.user_id == user_id,
        ProposedAction.status.in_(["pending", "approved"]),
    ).order_by(ProposedAction.created_at.desc()).all()


def list_all(db: Session, user_id: int, limit: int = 50) -> list[ProposedAction]:
    return db.query(ProposedAction).filter(
        ProposedAction.user_id == user_id,
    ).order_by(ProposedAction.created_at.desc()).limit(limit).all()


def get(db: Session, action_id: int, user_id: int) -> ProposedAction | None:
    return db.query(ProposedAction).filter(
        ProposedAction.id == action_id, ProposedAction.user_id == user_id
    ).first()


def approve(db: Session, action_id: int, user_id: int) -> ProposedAction | None:
    """Marca approved (no ejecuta). El front confirma antes de apply."""
    a = get(db, action_id, user_id)
    if not a or a.status != "pending":
        return None
    a.status = "approved"
    db.commit()
    return a


def reject(db: Session, action_id: int, user_id: int) -> ProposedAction | None:
    a = get(db, action_id, user_id)
    if not a or a.status not in ("pending", "approved"):
        return None
    a.status = "rejected"
    a.resolved_at = datetime.now(UTC)
    db.commit()
    return a


def _set_result(a: ProposedAction, status: str, result: dict[str, Any]) -> None:
    a.status = status
    a.result_json = json.dumps(result)
    a.resolved_at = datetime.now(UTC)


# --- Ejecución gated (Fase 4) -----------------------------------------------

def _stop_start_ecs(target_id: str, action_kind: str) -> dict[str, Any]:
    """stop_ecs / start_ecs via SDK directo (gated, no MCP, no TF)."""
    from huaweicloudsdkecs.v2 import BatchStartServersRequest, BatchStopServersRequest, ServerId

    from . import obs_client

    client = obs_client.client("ecs")
    servers = [ServerId(id=target_id)]
    if action_kind == "stop_ecs":
        req = BatchStopServersRequest(servers=servers, os_stop=None)
        resp = client.batch_stop_servers(req)
    else:
        req = BatchStartServersRequest(servers=servers)
        resp = client.batch_start_servers(req)
    return {"ok": True, "raw": str(resp)}


def _delete_evs(target_id: str) -> dict[str, Any]:
    from huaweicloudsdkevs.v2 import DeleteVolumeRequest

    from . import obs_client

    client = obs_client.client("evs")
    resp = client.delete_volume(DeleteVolumeRequest(volume_id=target_id))
    return {"ok": True, "raw": str(resp)}


def _delete_elb(target_id: str) -> dict[str, Any]:
    from huaweicloudsdkelb.v3 import DeleteLoadBalancerRequest

    from . import obs_client

    client = obs_client.client("elb")
    resp = client.delete_load_balancer(DeleteLoadBalancerRequest(loadbalancer_id=target_id))
    return {"ok": True, "raw": str(resp)}


async def proponer_tf(db: Session, conversation_id: int, user_id: int, comando: str) -> ProposedAction:
    """Propone un `terraform apply|destroy` para que alguien lo apruebe.

    El mismo gate `propose → approve → apply` que ya usaban las acciones FinOps,
    ahora también para Terraform: un solo mecanismo de aprobación en vez de dos.

    Guardrails y costo se evalúan ACÁ, al proponer, no al ejecutar. Quien aprueba
    tiene que poder decidir mirando qué se crea, qué se destruye y cuánto cuesta
    — sin leer el HCL y sin correr nada.
    """
    from . import cost_estimate, terraform_executor, tf_guardrails

    resumen: dict[str, Any] = {"comando": comando}
    try:
        gr = await tf_guardrails.evaluate_conversation(conversation_id)
        resumen["guardrails"] = {
            "allowed": gr.get("allowed", True),
            "violations": gr.get("violations") or [],
        }
    except Exception as e:  # noqa: BLE001 — sin guardrails se propone igual, marcado
        logger.warning("proponer_tf: guardrails falló: %s", e)
        resumen["guardrails"] = {"error": str(e)[:200]}

    try:
        work_dir = terraform_executor.get_work_dir(conversation_id)
        plan_json = await cost_estimate.parse_plan_json(work_dir)
        delta = cost_estimate.estimate_plan_delta(plan_json)
        resumen["costo"] = delta
        # Las claves son las que devuelve estimate_plan_delta: created_count y
        # deleted_count. No hay contador de "modifica" — el estimador mira el
        # delta de costo, y una modificación aparece como su efecto en el monto.
        resumen["cambios"] = {
            "crea": delta.get("created_count", 0),
            "destruye": delta.get("deleted_count", 0),
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("proponer_tf: costo falló: %s", e)
        resumen["costo"] = {"error": str(e)[:200]}

    # Una propuesta pendiente por (conversación, comando): aprobar dos veces lo
    # mismo no tiene sentido y el UniqueConstraint del modelo lo impide igual.
    previa = (
        db.query(ProposedAction)
        .filter(
            ProposedAction.user_id == user_id,
            ProposedAction.kind == f"tf_{comando}",
            ProposedAction.target_id == str(conversation_id),
            ProposedAction.status.in_(["pending", "approved"]),
        )
        .first()
    )
    if previa is not None:
        previa.params_json = json.dumps(resumen, ensure_ascii=False)
        previa.status = "pending"
        db.commit()
        db.refresh(previa)
        return previa

    a = ProposedAction(
        user_id=user_id,
        kind=f"tf_{comando}",
        target_type="conversation",
        target_id=str(conversation_id),
        target_name=f"conversación {conversation_id}",
        reason=f"terraform {comando} pedido en modo plan: requiere aprobación",
        params_json=json.dumps(resumen, ensure_ascii=False),
        status="pending",
    )
    db.add(a)
    db.commit()
    db.refresh(a)
    logger.info("actions: propuesto tf_%s para conv %d (action %d)", comando, conversation_id, a.id)
    return a


async def _ejecutar_tf(a: ProposedAction) -> dict[str, Any]:
    """Corre el terraform aprobado. Guardrails se re-evalúan justo antes.

    Entre proponer y aprobar pueden haber cambiado los .tf: aprobar una cosa y
    ejecutar otra es exactamente lo que el arnés tiene que evitar.
    """
    from . import terraform_executor, tf_guardrails

    conversation_id = int(a.target_id)
    comando = a.kind.removeprefix("tf_")

    try:
        gr = await tf_guardrails.evaluate_conversation(conversation_id)
        if gr.get("enabled") and not gr.get("allowed"):
            return {
                "ok": False,
                "error": "blocked_by_guardrails",
                "violations": gr.get("violations"),
            }
    except Exception as e:  # noqa: BLE001
        if os.getenv("HWC_GUARDRAILS_STRICT", "0") == "1":
            return {"ok": False, "error": f"guardrails falló (fail-closed): {e}"}
        logger.warning("_ejecutar_tf: guardrails falló (fail-open): %s", e)

    runner = {
        "apply": terraform_executor.tf_apply_with_healing,
        "destroy": terraform_executor.tf_destroy,
    }.get(comando)
    if runner is None:
        return {"ok": False, "error": f"comando no soportado: {comando}"}

    res = await runner(conversation_id)
    return {
        "ok": res.success,
        "comando": comando,
        "returncode": res.returncode,
        "stdout": res.stdout[-4000:],
        "stderr": res.stderr[-2000:],
    }


async def execute(db: Session, action_id: int, user_id: int) -> ProposedAction | None:
    """Ejecuta una acción approved. Marca applied/failed + result_json + resolved_at.

    stop/start/delete via SDK directo (en thread); resize via Terraform (import + plan + apply).
    Requiere creds en el ContextVar (seteado por _cloud_creds_mw o explícito).
    """
    a = get(db, action_id, user_id)
    if not a or a.status != "approved":
        return None

    try:
        if a.kind in ("stop_ecs", "start_ecs"):
            res = await asyncio.to_thread(_stop_start_ecs, a.target_id, a.kind)
        elif a.kind == "delete_evs":
            res = await asyncio.to_thread(_delete_evs, a.target_id)
        elif a.kind == "delete_elb":
            res = await asyncio.to_thread(_delete_elb, a.target_id)
        elif a.kind == "resize_ecs":
            res = await _execute_resize(a)
        elif a.kind.startswith("tf_"):
            res = await _ejecutar_tf(a)
        elif a.kind.startswith("api_"):
            # Crear/borrar por API pedido desde el chat (agent/api_tools.py).
            from .agent import api_tools
            res = await api_tools.ejecutar_aprobada(a)
        else:
            _set_result(a, "failed", {"error": f"kind desconocido: {a.kind}"})
            db.commit()
            return a
        _set_result(a, "applied", res)
    except Exception as e:  # noqa: BLE001
        logger.exception("actions: execute falló para %d: %s", action_id, e)
        _set_result(a, "failed", {"error": str(e)})
    db.commit()
    return a


async def _execute_resize(a: ProposedAction) -> dict[str, Any]:
    """Resize via Terraform: import + sintetizar bloque completo + pisar flavor + plan + apply.

    El bloque vacío con solo `flavor_id` (viejo `resize_hcl`) falla en plan porque
    el provider exige `name` y `network`. Acá importamos el recurso, sintetizamos
    el HCL completo desde el state + schema (tf_state), pisamos solo `flavor_id`
    al nuevo valor y dejamos que plan detecte el drift de flavor.

    params_json debe traer `new_flavor` y `region`. target_name es el address TF.
    """
    from . import action_templates, cost_estimate, terraform_executor, tf_state

    params = json.loads(a.params_json) if a.params_json else {}
    new_flavor = params.get("new_flavor")
    region = params.get("region", "la-south-2")
    if not new_flavor:
        raise ValueError("resize requiere params.new_flavor")

    name = a.target_name or a.target_id
    safe_name = name.replace("-", "_").replace(".", "_")
    # Work dir dedicado por acción (conversation_id sintético negativo para aislar).
    action_conv_id = -(10_000_000 + a.id)

    # 1. Escribir el esqueleto (versions/providers/variables + bloque vacío) y init.
    files = action_templates.resize_hcl(name, new_flavor, region)
    terraform_executor.write_files(action_conv_id, files)

    steps: list[dict] = []
    init = await terraform_executor.tf_init(action_conv_id)
    steps.append({"step": "init", "ok": init.success})
    if not init.success:
        return {"ok": False, "steps": steps, "error": init.output}

    # 2. Importar el recurso existente al state.
    imp = await terraform_executor.tf_import(
        action_conv_id, f"huaweicloud_compute_instance.{safe_name}", a.target_id
    )
    steps.append({"step": "import", "ok": imp.success})
    if not imp.success:
        return {"ok": False, "steps": steps, "error": imp.output}

    # 3. Sintetizar el bloque completo desde state + schema y pisar flavor_id.
    work_dir = terraform_executor.get_work_dir(action_conv_id)
    full_hcl = await tf_state.synthesize_from_workdir(
        work_dir, "huaweicloud_compute_instance", safe_name
    )
    if not full_hcl:
        steps.append({"step": "synthesize", "ok": False})
        return {"ok": False, "steps": steps,
                "error": "no se pudo sintetizar el HCL desde el state tras el import"}
    full_hcl = tf_state.override_attribute(full_hcl, "flavor_id", new_flavor)
    (work_dir / "main.tf").write_text(full_hcl, encoding="utf-8")
    steps.append({"step": "synthesize", "ok": True})

    # 4. Plan (ahora válido: name + network presentes, solo flavor difiere).
    plan = await terraform_executor.tf_plan_out(action_conv_id)
    steps.append({"step": "plan", "ok": plan.success})
    if not plan.success:
        return {"ok": False, "steps": steps, "error": plan.output}

    # Cost delta del resize.
    cost_delta = None
    try:
        plan_json = await cost_estimate.parse_plan_json(work_dir)
        cost_delta = cost_estimate.estimate_plan_delta(plan_json)
    except Exception:  # noqa: BLE001
        pass

    apply = await terraform_executor.tf_apply_with_healing(action_conv_id)
    steps.append({"step": "apply", "ok": apply.success})
    return {
        "ok": apply.success,
        "steps": steps,
        "cost_delta": cost_delta,
        "apply_output": apply.output[:2000],
    }
