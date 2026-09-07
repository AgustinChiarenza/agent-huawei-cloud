"""Import asistido: traer infra existente al state de Terraform sin recrear.

Flow: declarar resource vacío → `terraform import` → `terraform plan -generate-config-out`
→ leer el HCL generado. Requiere Terraform >= 1.5 (ya en versions.tf).

Usa work dirs sintéticos con conv_id negativo (rango -30M) para no chocar con
conversaciones (>0) ni acciones (-10M).
"""
from __future__ import annotations

import logging

from . import terraform_executor

logger = logging.getLogger(__name__)

# resource type (obs/api) → (terraform resource type, id-attr)
IMPORT_MAP: dict[str, tuple[str, str]] = {
    "ecs": ("huaweicloud_compute_instance", "id"),
    "vpc": ("huaweicloud_vpc", "id"),
    "subnet": ("huaweicloud_vpc_subnet", "id"),
    "evs": ("huaweicloud_evs_volume", "id"),
    "eip": ("huaweicloud_vpc_eip", "id"),
    "elb": ("huaweicloud_elb_loadbalancer", "id"),
    "rds": ("huaweicloud_rds_instance", "id"),
    "nat": ("huaweicloud_nat_gateway", "id"),
}

# Rango de conv_ids sintéticos para imports (no choca con acciones -10M ni chats >0).
_IMPORT_CONV_BASE = 30_000_000


def importable_types() -> list[str]:
    """Tipos de recurso importables (para el front)."""
    return sorted(IMPORT_MAP.keys())


def _conv_id_for(resource_type: str, resource_id: str) -> int:
    """conv_id sintético negativo y determinista para aislar el work dir."""
    return -(_IMPORT_CONV_BASE + abs(hash((resource_type, resource_id))) % 1_000_000)


def _safe_name(name: str) -> str:
    return name.replace("-", "_").replace(".", "_").replace(":", "_") or "imported"


def empty_resource_hcl(resource_type: str, name: str, region: str = "la-south-2") -> dict[str, str]:
    """HCL mínimo con un resource block vacío válido para `terraform import`.

    Después del import, `plan -generate-config-out` completa el HCL desde el state.
    """
    tf_type, _ = IMPORT_MAP[resource_type]
    safe = _safe_name(name)
    return {
        "versions.tf": (
            'terraform {\n'
            '  required_version = ">= 1.5"\n'
            '  required_providers {\n'
            '    huaweicloud = {\n'
            '      source  = "huaweicloud/huaweicloud"\n'
            '      version = ">= 1.0"\n'
            '    }\n'
            '  }\n'
            '}\n'
        ),
        "providers.tf": (
            'provider "huaweicloud" {\n'
            '  region     = var.region\n'
            '  access_key = var.access_key\n'
            '  secret_key = var.secret_key\n'
            '}\n'
        ),
        "variables.tf": (
            'variable "region" {\n'
            '  type    = string\n'
            f'  default = "{region}"\n'
            '}\n'
            'variable "access_key" {\n  type      = string\n  sensitive = true\n}\n'
            'variable "secret_key" {\n  type      = string\n  sensitive = true\n}\n'
        ),
        "main.tf": (
            f'resource "{tf_type}" "{safe}" {{\n'
            '  # Importado desde infra existente — el HCL completo se genera con\n'
            '  # `terraform plan -generate-config-out` tras el import.\n'
            '}\n'
        ),
    }


async def import_resource(resource_type: str, resource_id: str, name: str, region: str = "la-south-2") -> dict:
    """Trae un recurso existente al state y genera su HCL.

    Returns:
        {ok, hcl?, address, resource_type, resource_id, work_dir, steps[]}
        o {ok: False, error, step, steps[]}
    """
    if resource_type not in IMPORT_MAP:
        return {"ok": False, "error": f"tipo no importable: {resource_type}", "step": "validate"}
    tf_type, _ = IMPORT_MAP[resource_type]
    safe = _safe_name(name)
    address = f"{tf_type}.{safe}"
    conv_id = _conv_id_for(resource_type, resource_id)
    steps: list[dict] = []

    # 1. Escribir HCL mínimo.
    try:
        files = empty_resource_hcl(resource_type, name, region)
        work_dir = terraform_executor.write_files(conv_id, files)
        steps.append({"step": "write", "ok": True})
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e), "step": "write", "steps": steps}

    # 2. init.
    init = await terraform_executor.tf_init(conv_id)
    steps.append({"step": "init", "ok": init.success, "stderr": init.stderr[-500:] if init.stderr else ""})
    if not init.success:
        return {"ok": False, "error": f"terraform init falló: {init.stderr[:500]}", "step": "init",
                "steps": steps, "work_dir": str(work_dir)}

    # 3. import.
    imp = await terraform_executor.tf_import(conv_id, address, resource_id)
    steps.append({"step": "import", "ok": imp.success, "stderr": imp.stderr[-500:] if imp.stderr else ""})
    if not imp.success:
        return {"ok": False, "error": f"terraform import falló: {imp.stderr[:500]}", "step": "import",
                "steps": steps, "work_dir": str(work_dir)}

    # 4. plan -generate-config-out (intento primario; funciona para recursos sin
    #    required args/blocks). Si falla —p. ej. huaweicloud_compute_instance exige
    #    `name` y `network` y generate-config no suprime esa validación— se
    #    sintetiza el HCL desde el state + schema del provider (tf_state).
    plan = await terraform_executor.tf_plan_generate_config(conv_id)
    steps.append({"step": "plan_generate", "ok": plan.success, "stderr": plan.stderr[-500:] if plan.stderr else ""})

    hcl: str | None = None
    generated = work_dir / "generated.tf"
    if plan.success and generated.exists():
        hcl = generated.read_text(encoding="utf-8", errors="replace")

    if hcl is None:
        # Fallback robusto: sintetizar desde state + schema (no valida config).
        from . import tf_state
        try:
            hcl = await tf_state.synthesize_from_workdir(work_dir, tf_type, safe)
        except Exception as e:  # noqa: BLE001
            logger.warning("tf_import: synthesize falló: %s", e)
        steps.append({"step": "synthesize", "ok": hcl is not None})
        if hcl is None:
            return {"ok": True, "hcl": None, "address": address, "resource_type": resource_type,
                    "resource_id": resource_id, "work_dir": str(work_dir), "steps": steps,
                    "warning": "import OK pero ni generate-config ni synthesize produjeron HCL. El recurso está en state; generá el HCL a mano."}

    return {"ok": True, "hcl": hcl, "address": address, "resource_type": resource_type,
            "resource_id": resource_id, "work_dir": str(work_dir), "steps": steps}
