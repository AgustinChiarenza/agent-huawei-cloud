"""Rutas de Terraform: escritura de archivos, pipeline init→validate→plan,
apply con guardrails, import de recursos existentes, módulos y drift.

Extraído de `main` (convención del proyecto: archivos < 800 líneas).

Todo endpoint que recibe un `conversation_id` pasa por
`require_owned_conversation`: estas rutas operan sobre el work dir de esa
conversación, así que sin el check un usuario podría correr terraform sobre la
infraestructura de otro.
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import chat_service, credentials, terraform_executor
from ..auth import current_user
from ..database import get_db
from ..deps import require_cloud_creds, require_owned_conversation, run_sync
from ..models import User
from ..schemas import (
    TFCommandRequest,
    TFCommandResult,
    TFDriftRequest,
    TFImportRequest,
    TFModuleInstantiateRequest,
    TFSelfHealResult,
    TFWriteRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# --- Terraform Execution ---


@router.post("/api/tf/write")
async def tf_write_files(req: TFWriteRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Write Terraform files to the conversation's working directory."""
    require_owned_conversation(db, req.conversation_id, user.id)
    files_dict = {f.filename: f.content for f in req.files}
    work_dir = terraform_executor.write_files(req.conversation_id, files_dict)
    return {"status": "ok", "working_dir": str(work_dir), "files": list(files_dict.keys())}


@router.post("/api/tf/run", response_model=TFCommandResult)
async def tf_run_command(req: TFCommandRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Run a terraform command (init, validate, plan, apply, destroy)."""

    valid_commands = {"init", "validate", "plan", "apply", "destroy"}
    if req.command not in valid_commands:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid command. Must be one of: {', '.join(sorted(valid_commands))}",
        )

    cmd_map = {
        "init": terraform_executor.tf_init,
        "validate": terraform_executor.tf_validate,
        "plan": terraform_executor.tf_plan,
        "apply": terraform_executor.tf_apply_with_healing,
        "destroy": terraform_executor.tf_destroy,
    }

    # --- Arnés de permisos -------------------------------------------------
    # El modo de la conversación decide si esto se puede ejecutar, si hace falta
    # que alguien lo apruebe, o si directamente no va.
    from ..agent import permissions

    conv = require_owned_conversation(db, req.conversation_id, user.id)
    modo = permissions.modo_de(getattr(conv, "permission_mode", None))
    efecto = permissions.efecto_de_comando(req.command)
    try:
        permissions.verificar(modo, efecto, f"terraform {req.command}")
    except permissions.Denegado as d:
        raise HTTPException(status_code=403, detail={
            "error": "denegado_por_modo",
            "modo": d.modo.value,
            "efecto": d.efecto.value,
            "message": d.motivo,
        })

    if permissions.requiere_aprobacion(modo, efecto):
        # No se ejecuta: se propone. La aprobación se hace en
        # /api/actions/{id}/approve y recién ahí corre, con guardrails y costo
        # ya evaluados y visibles para quien aprueba.
        from .. import actions
        propuesta = await actions.proponer_tf(db, req.conversation_id, user.id, req.command)
        raise HTTPException(status_code=202, detail={
            "error": "requiere_aprobacion",
            "action_id": propuesta.id,
            "modo": modo.value,
            "message": (
                f"'terraform {req.command}' muta infraestructura y esta conversación "
                f"está en modo '{modo.value}'. Queda propuesto para aprobación."
            ),
        })

    # Guardrails pre-mutación: aplica a apply Y a destroy. Antes sólo miraba
    # apply, así que un destroy —que es más destructivo— no evaluaba ninguna
    # política antes de borrar.
    if efecto is permissions.Efecto.APPLY:
        try:
            from .. import tf_guardrails
            if tf_guardrails.is_enabled():
                gr = await tf_guardrails.evaluate_conversation(req.conversation_id)
                if gr.get("enabled") and not gr.get("allowed"):
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "error": "blocked_by_guardrails",
                            "violations": gr.get("violations"),
                            "message": tf_guardrails.format_violations(gr),
                        },
                    )
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            # Guardrails falló. Por defecto fail-open (sólo logueamos, el apply sigue).
            # Si HWC_GUARDRAILS_STRICT=1 → fail-closed: bloqueamos el apply ante un
            # error de evaluación (prefiere no mutar infra que mutarla sin validación).
            if os.getenv("HWC_GUARDRAILS_STRICT", "0") == "1":
                logger.error("guardrails pre-mutación falló (fail-closed): %s", e)
                raise HTTPException(
                    status_code=500,
                    detail="Guardrails falló al evaluar el plan y HWC_GUARDRAILS_STRICT=1 (fail-closed). Revisá el log del servidor.",
                )
            logger.warning("guardrails pre-mutación falló (fail-open): %s", e)

    result = await cmd_map[req.command](req.conversation_id)
    return TFCommandResult(
        command=result.command,
        success=result.success,
        stdout=result.stdout,
        stderr=result.stderr,
        returncode=result.returncode,
        working_dir=result.working_dir,
    )


@router.post("/api/tf/pipeline", response_model=TFSelfHealResult)
async def tf_pipeline(req: TFCommandRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Run the full init → validate → plan pipeline with self-healing.

    If validate or plan fails, the system asks the model to fix the files
    and retries automatically. Only returns after both pass or max attempts reached.
    """

    if req.command != "pipeline":
        raise HTTPException(status_code=400, detail="Use /api/tf/run for individual commands. This endpoint runs the full pipeline.")

    require_owned_conversation(db, req.conversation_id, user.id)
    result = await chat_service.run_terraform_pipeline(
        db=db,
        conversation_id=req.conversation_id,
    )
    return result


@router.post("/api/tf/import")
async def tf_import(req: TFImportRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Trae un recurso existente al state de Terraform y genera su HCL.

    Flow: resource block vacío → terraform import → plan -generate-config-out.
    Requiere TF >= 1.5. Devuelve el HCL completo del recurso.
    """
    require_cloud_creds(user, db)
    from .. import tf_import as tf_import_mod
    creds = credentials.resolve_creds()
    region = req.region or (creds.region if creds else "la-south-2")
    return await tf_import_mod.import_resource(req.resource_type, req.resource_id, req.name, region or "la-south-2")


@router.get("/api/tf/importable-types")
async def tf_importable_types():
    """Tipos de recurso importables (para el front)."""
    from .. import tf_import as tf_import_mod
    return {"types": tf_import_mod.importable_types()}


@router.get("/api/tf/modules")
async def tf_modules_list():
    """Lista los módulos disponibles en el registry local."""
    from .. import tf_modules
    return {"modules": tf_modules.list_modules()}


@router.post("/api/tf/modules/{name}/instantiate")
async def tf_modules_instantiate(name: str, req: TFModuleInstantiateRequest,
                                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Instancia un módulo: escribe root main.tf con el module block + corre init→validate→plan."""
    require_cloud_creds(user, db)
    from .. import tf_modules
    # Sin este check, un usuario podía instanciar un módulo (y correr terraform)
    # sobre el work dir de una conversación ajena — mismo IDOR que ya cubren el
    # resto de los endpoints de TF.
    if req.conversation_id:
        require_owned_conversation(db, req.conversation_id, user.id)
    conv_id = req.conversation_id or -(40_000_000 + abs(hash(name)) % 1_000_000)
    return await run_sync(tf_modules.instantiate, name, req.params, conv_id)


# --- Drift detection (Bloque 3) ---------------------------------------------

@router.post("/api/tf/drift")
async def tf_drift_detect(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Detecta drift: compara state de TF vs live (SDK) por recurso.
    Requiere creds (para el inventario live). El state se lee del work dir del conv."""
    require_cloud_creds(user, db)
    require_owned_conversation(db, req.conversation_id, user.id)
    from .. import tf_drift
    return await tf_drift.detect_drift(req.conversation_id)


@router.post("/api/tf/drift/plan")
async def tf_drift_plan(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Señal rápida de drift vía `terraform plan -detailed-exitcode` (exit 2 = drift)."""
    require_cloud_creds(user, db)
    require_owned_conversation(db, req.conversation_id, user.id)
    from .. import tf_drift
    return await tf_drift.plan_drift(req.conversation_id)


@router.post("/api/tf/reconcile")
async def tf_reconcile(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Drift + recomendación de reconciliación (apply / import / state rm)."""
    require_cloud_creds(user, db)
    require_owned_conversation(db, req.conversation_id, user.id)
    from .. import tf_drift
    return await tf_drift.reconcile(req.conversation_id)


# --- Guardrails pre-apply (Bloque 4) ----------------------------------------

@router.get("/api/tf/guardrails")
async def tf_guardrails_list():
    """Lista las políticas de guardrails disponibles + si están habilitadas."""
    from .. import tf_guardrails
    return {"enabled": tf_guardrails.is_enabled(), "policies": tf_guardrails.list_policies()}


@router.post("/api/tf/guardrails/evaluate")
async def tf_guardrails_evaluate(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Evalúa guardrails contra el plan actual de la conversación."""
    require_cloud_creds(user, db)
    require_owned_conversation(db, req.conversation_id, user.id)
    from .. import tf_guardrails
    return await tf_guardrails.evaluate_conversation(req.conversation_id)
