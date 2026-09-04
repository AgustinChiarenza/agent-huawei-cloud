"""Drift detection: compara el state de Terraform contra la infra live de Huawei Cloud.

Dos modos complementarios:

1. `plan_drift(conv_id)` — corre `terraform plan -detailed-exitcode`. Exit code 2
   significa que hay cambios (la config o el live divergen del state). Es la señal
   rápida de "algo cambió". No requiere mapear atributos.

2. `detect_drift(conv_id)` — estructurado: `terraform state list` + `state show -json`
   por recurso, compara attrs clave contra el inventario live (vía
   `observability_service.list_resources`). Devuelve diffs por recurso.

3. `reconcile(conv_id)` — combina ambos + recomienda acción: `apply` (revertir drift
   live hacia la config) o `import` (adoptar live que no está en state).

Defensivo: si el SDK falla, el state está vacío o el recurso no es mapeable, se marca
`unknown` y no se rompe. Todo corre vía `run_terraform` (subprocess) + listers síncronos.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from . import terraform_executor

logger = logging.getLogger(__name__)

# Mapeo resource type Terraform → (tipo friendly del inventario live, attr del id en state).
# Sólo los tipos que sabemos comparar. El resto → `unknown` (no se rompe).
_STATE_TO_LIVE: dict[str, tuple[str, str]] = {
    "huaweicloud_compute_instance": ("ecs", "id"),
    "huaweicloud_vpc": ("vpc", "id"),
    "huaweicloud_vpc_subnet": ("subnet", "id"),
    "huaweicloud_evs_volume": ("evs", "id"),
    "huaweicloud_vpc_eip": ("eip", "id"),
    "huaweicloud_elb_loadbalancer": ("elb", "id"),
    "huaweicloud_rds_instance": ("rds", "id"),
}

# Attrs a comparar por tipo friendly. Livianos y estables (no timestamps).
_COMPARE_ATTRS: dict[str, list[str]] = {
    "ecs": ["name", "flavor", "status", "image"],
    "vpc": ["name", "status"],
    "subnet": ["name", "status"],
    "evs": ["name", "status"],
    "eip": ["name", "status"],
    "elb": ["name", "status"],
    "rds": ["name", "status", "flavor"],
}


# --- State introspection ----------------------------------------------------

async def state_list(conversation_id: int) -> list[str]:
    """`terraform state list` → lista de addresses en el state. [] si no hay state."""
    work_dir = terraform_executor.get_work_dir(conversation_id)
    result = await terraform_executor.run_terraform("state", work_dir, extra_args=["list"])
    if not result.success:
        logger.debug("state_list falló: %s", result.stderr[:200])
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


async def state_show_json(conversation_id: int, address: str) -> dict | None:
    """`terraform state show -json <address>` → attrs del recurso en state. None si falla."""
    work_dir = terraform_executor.get_work_dir(conversation_id)
    result = await terraform_executor.run_terraform(
        "state", work_dir, extra_args=["show", "-json", address]
    )
    if not result.success:
        return None
    try:
        return json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None


# --- plan -detailed-exitcode (señal rápida de drift) ------------------------

async def plan_drift(conversation_id: int) -> dict[str, Any]:
    """Corre `terraform plan -detailed-exitcode`.

    Exit codes: 0 = sin cambios, 1 = error, 2 = hay cambios (drift de config o live).
    Devuelve `{drift, exit_code, stdout, stderr, changes}` donde `changes` es un
    parseo liviano de las líneas "Plan: N to add, M to change, K to destroy".
    """
    work_dir = terraform_executor.get_work_dir(conversation_id)
    result = await terraform_executor.run_terraform(
        "plan", work_dir, extra_args=["-detailed-exitcode", "-input=false", "-no-color"]
    )
    # run_terraform marca success=True sólo si rc==0. Con -detailed-exitcode, rc==2
    # es "drift" (no un error real). Ajustamos la interpretación.
    rc = result.returncode
    drift = rc == 2
    error = rc == 1 or (rc != 0 and rc != 2)
    changes = _parse_plan_summary(result.stdout)
    return {
        "drift": drift,
        "error": error,
        "exit_code": rc,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "changes": changes,
    }


def _parse_plan_summary(stdout: str) -> dict[str, int]:
    """Extrae 'Plan: X to add, Y to change, Z to destroy.' del stdout."""
    import re
    m = re.search(r"Plan:\s+(\d+)\s+to add(?:,\s+(\d+)\s+to change)?(?:,\s+(\d+)\s+to destroy)?", stdout or "")
    if not m:
        return {"add": 0, "change": 0, "destroy": 0}
    return {
        "add": int(m.group(1) or 0),
        "change": int(m.group(2) or 0),
        "destroy": int(m.group(3) or 0),
    }


# --- Live inventory (vía observability_service) -----------------------------

def _live_index(types: list[str]) -> dict[str, dict[str, dict]]:
    """Trae el inventario live y lo indexa por (tipo friendly, id) → attrs.

    Usa `observability_service.list_resources` (vía SDK). Defensivo: si el SDK falla
    (creds, red), devuelve {} y el drift se reporta como `unknown`.
    """
    try:
        from . import observability_service
        items = observability_service.list_resources(types)
    except Exception as e:  # noqa: BLE001
        logger.warning("drift: inventario live falló: %s", e)
        return {}
    idx: dict[str, dict[str, dict]] = {}
    for r in items:
        t = r.get("type")
        rid = r.get("id")
        if t and rid:
            idx.setdefault(t, {})[str(rid)] = r
    return idx


def _normalize_state_attrs(state_json: dict) -> dict[str, Any]:
    """Normaliza los attrs del state show -json a claves comparables con el live."""
    values = state_json.get("values") or state_json.get("value") or {}
    # Terraform `state show -json` devuelve {"format_version":..., "values":{"root_module":{...}}}
    # o directamente el resource object según la versión. Cubrimos ambos.
    if "root_module" in values:
        resources = values["root_module"].get("resources") or []
        if resources:
            return resources[0].get("values") or {}
    # Fallback: claves planas.
    return values


def _attr_diffs(state_attrs: dict, live_attrs: dict, keys: list[str]) -> list[dict]:
    """Compara attrs clave entre state y live. Devuelve lista de diffs."""
    diffs = []
    for k in keys:
        state_val = state_attrs.get(k)
        live_val = live_attrs.get(k)
        # Normalizar a string para comparación robusta (None vs "" vs ausente).
        s_norm = _norm(state_val)
        l_norm = _norm(live_val)
        if s_norm != l_norm:
            diffs.append({"attr": k, "state": state_val, "live": live_val})
    return diffs


def _norm(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip().upper()


# --- detect_drift estructurado ----------------------------------------------

async def detect_drift(conversation_id: int) -> dict[str, Any]:
    """Compara state vs live por recurso.

    Retorna::
        {
          "resources": [
            {address, type, id, status: "in_sync"|"drifted"|"missing_live"|"unknown",
             diffs: [{attr, state, live}]},
          ],
          "summary": {total, drifted, in_sync, missing_live, unknown},
        }
    """
    addresses = await state_list(conversation_id)
    if not addresses:
        return {"resources": [], "summary": {"total": 0, "drifted": 0, "in_sync": 0, "missing_live": 0, "unknown": 0, "empty_state": True}}

    # Tipos friendly que necesitamos del live.
    needed_live_types = []
    for addr in addresses:
        tf_type = _addr_type(addr)
        if tf_type in _STATE_TO_LIVE:
            live_type = _STATE_TO_LIVE[tf_type][0]
            if live_type not in needed_live_types:
                needed_live_types.append(live_type)
    live = _live_index(needed_live_types) if needed_live_types else {}

    resources = []
    counts = {"drifted": 0, "in_sync": 0, "missing_live": 0, "unknown": 0}
    for addr in addresses:
        tf_type = _addr_type(addr)
        mapping = _STATE_TO_LIVE.get(tf_type)
        if not mapping:
            resources.append({"address": addr, "type": tf_type, "status": "unknown", "diffs": []})
            counts["unknown"] += 1
            continue
        live_type, id_attr = mapping
        state_json = await state_show_json(conversation_id, addr)
        if state_json is None:
            resources.append({"address": addr, "type": tf_type, "status": "unknown", "diffs": []})
            counts["unknown"] += 1
            continue
        state_attrs = _normalize_state_attrs(state_json)
        rid = str(state_attrs.get(id_attr) or "")
        live_attrs = live.get(live_type, {}).get(rid)
        if not live_attrs:
            # Recurso en state pero no en live → fue borrado a mano.
            resources.append({
                "address": addr, "type": tf_type, "id": rid,
                "status": "missing_live", "diffs": [],
            })
            counts["missing_live"] += 1
            continue
        keys = _COMPARE_ATTRS.get(live_type, ["name", "status"])
        diffs = _attr_diffs(state_attrs, live_attrs, keys)
        if diffs:
            resources.append({
                "address": addr, "type": tf_type, "id": rid,
                "status": "drifted", "diffs": diffs,
            })
            counts["drifted"] += 1
        else:
            resources.append({
                "address": addr, "type": tf_type, "id": rid,
                "status": "in_sync", "diffs": [],
            })
            counts["in_sync"] += 1

    return {
        "resources": resources,
        "summary": {"total": len(addresses), **counts, "empty_state": False},
    }


def _addr_type(address: str) -> str:
    """`huaweicloud_compute_instance.web` → `huaweicloud_compute_instance`."""
    return address.split(".", 1)[0] if "." in address else address


# --- reconcile: drift + recomendación ---------------------------------------

async def reconcile(conversation_id: int) -> dict[str, Any]:
    """Detecta drift y recomienda cómo reconciliar.

    Recomendación:
    - `missing_live` (en state, no en live) → `terraform apply` recreará el recurso
      (o `terraform state rm` para sacarlo del state).
    - `drifted` → `terraform apply` revertirá el live a la config (o `terraform import`
      para adoptar el live actual).
    - sin drift → `none`.
    """
    plan = await plan_drift(conversation_id)
    detail = await detect_drift(conversation_id)
    summary = detail["summary"]

    if summary.get("empty_state"):
        recommendation = "none"
        reason = "State vacío: no hay recursos para comparar."
    elif summary["missing_live"] > 0:
        recommendation = "apply_or_remove"
        reason = (
            f"{summary['missing_live']} recurso(s) en state pero no en live (borrados a mano). "
            "Corré `terraform apply` para recrearlos o `terraform state rm <addr>` para sacarlos del state."
        )
    elif summary["drifted"] > 0:
        recommendation = "apply_or_import"
        reason = (
            f"{summary['drifted']} recurso(s) con drift (cambiados a mano). "
            "Corré `terraform apply` para revertir el live a la config, o `terraform import` "
            "para adoptar el estado actual del live."
        )
    else:
        recommendation = "none"
        reason = "Sin drift: el state coincide con el live."

    return {
        "plan": plan,
        "detail": detail,
        "recommendation": recommendation,
        "reason": reason,
    }
