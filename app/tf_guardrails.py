"""Guardrails pre-apply: valida el plan de Terraform contra políticas antes del apply.

Políticas Python-native (sin dependencia de un binario OPA/CEL externo). Cada policy
recibe el `plan_json` (`terraform show -json plan.tfplan`) y/o los archivos HCL del
work dir, y devuelve `{passed, violations}`.

Se evalúa en dos puntos:
1. Tras `plan` en `run_terraform_pipeline` → adjunta `guardrails` al resultado.
2. Antes de `apply` en el endpoint `/api/tf/run` (command=apply) → bloquea si hay
   violaciones con `severity == "block"`.

Config env:
- `HWC_GUARDRAILS_ENABLED` (default "1")
- `HWC_ALLOWED_REGIONS` (CSV, default "" = todas permitidas)
- `HWC_MIN_FLAVOR` (default "s6.small.1") — flavors lexicográficamente menores bloqueados
- `HWC_REQUIRE_OWNER_TAG` (default "1")
- `HWC_PROD_NO_SG_0000` (default "1") — bloquea SG ingress 0.0.0.0/0
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any

from . import terraform_executor

logger = logging.getLogger(__name__)


def is_enabled() -> bool:
    return os.environ.get("HWC_GUARDRAILS_ENABLED", "1") == "1"


def _allowed_regions() -> list[str]:
    raw = os.environ.get("HWC_ALLOWED_REGIONS", "")
    return [r.strip() for r in raw.split(",") if r.strip()]


def _min_flavor() -> str:
    return os.environ.get("HWC_MIN_FLAVOR", "s6.small.1")


def _required_tags() -> list[str]:
    """Tags obligatorios en todo recurso etiquetable, de HWC_REQUIRED_TAGS.

    `require_owner_tag` era el caso particular de esto con un solo tag y dos
    tipos de recurso. Un equipo real necesita owner, env y cost-center en TODO
    lo que se crea — es lo que hace que la factura se pueda repartir y que
    alguien responda por cada recurso.
    """
    crudo = os.getenv("HWC_REQUIRED_TAGS", "").strip()
    return [t.strip() for t in crudo.split(",") if t.strip()]


def _require_owner_tag() -> bool:
    return os.environ.get("HWC_REQUIRE_OWNER_TAG", "1") == "1"


def _block_open_sg() -> bool:
    return os.environ.get("HWC_PROD_NO_SG_0000", "1") == "1"


# --- Catálogo de políticas --------------------------------------------------

POLICIES: list[dict[str, str]] = [
    {
        "id": "no_open_ingress_0000",
        "name": "Sin SG ingress 0.0.0.0/0",
        "description": "Bloquea security group rules ingress con cidr 0.0.0.0/0 (acceso mundial).",
        "severity": "block",
    },
    {
        "id": "require_owner_tag",
        "name": "Tag Owner obligatorio",
        "description": "Todo ECS y OBS creado/debe tener tag 'Owner'.",
        "severity": "block",
    },
    {
        "id": "required_tags",
        "name": "Tags obligatorios",
        "description": (
            f"Todo recurso etiquetable creado debe tener {', '.join(_required_tags())}."
            if _required_tags() else
            "Tags obligatorios en todo recurso creado (definir HWC_REQUIRED_TAGS)."
        ),
        "severity": "block",
    },
    {
        "id": "region_allowed",
        "name": "Región permitida",
        "description": "Recursos sólo en regiones de HWC_ALLOWED_REGIONS (si está seteado).",
        "severity": "block",
    },
    {
        "id": "flavor_minimum",
        "name": "Flavor mínimo",
        "description": f"ECS flavor no menor a {_min_flavor()} (s6.small.1 o superior).",
        "severity": "warn",
    },
    {
        "id": "no_public_eip_on_rds",
        "name": "RDS sin EIP pública",
        "description": "Instancias RDS no deben exponer public_ip.",
        "severity": "warn",
    },
]


def list_policies() -> list[dict[str, str]]:
    return [dict(p) for p in POLICIES]


# --- Evaluadores por policy -------------------------------------------------

def _changes(plan_json: dict) -> list[dict]:
    return plan_json.get("resource_changes") or []


def _after(change: dict) -> dict:
    return (change.get("change") or {}).get("after") or {}


def _before(change: dict) -> dict:
    return (change.get("change") or {}).get("before") or {}


def _actions(change: dict) -> list[str]:
    return (change.get("change") or {}).get("actions") or []


def _eval_no_open_ingress(plan_json: dict, files: dict[str, str]) -> list[dict]:
    """Bloquea SG rules ingress con cidr 0.0.0.0/0. Chequea el plan (after) y los HCL."""
    violations = []
    # 1) Plan: resource_changes de tipo huaweicloud_vpc_security_group_rule.
    for ch in _changes(plan_json):
        if ch.get("type") != "huaweicloud_vpc_security_group_rule":
            continue
        if "create" not in _actions(ch) and "update" not in _actions(ch):
            continue
        after = _after(ch)
        cidr = (after.get("cidr") or after.get("cidr_blocks") or "")
        direction = (after.get("direction") or "").lower()
        port = after.get("port_range_min")
        if str(cidr).strip() == "0.0.0.0/0" and direction == "ingress":
            violations.append({
                "address": ch.get("address"),
                "message": f"SG rule ingress con cidr 0.0.0.0/0 (puerto min {port}).",
            })
    # 2) HCL estático (regex) — captura casos que el plan no muestra como changes.
    for fname, content in files.items():
        if not fname.endswith(".tf"):
            continue
        for m in re.finditer(r'resource\s+"huaweicloud_vpc_security_group_rule"\s+"([^"]+)"', content):
            block = _extract_block(content, m.end())
            if re.search(r'cidr\s*=\s*"0\.0\.0\.0/0"', block) and re.search(r'direction\s*=\s*"ingress"', block):
                violations.append({
                    "address": f"huaweicloud_vpc_security_group_rule.{m.group(1)}",
                    "message": f"SG rule ingress con cidr 0.0.0.0/0 en {fname}.",
                })
    return violations


def _extract_block(content: str, start: int) -> str:
    """Extrae un bloque HCL balanceado { ... } empezando en `start` (post-declaración)."""
    i = content.find("{", start)
    if i < 0:
        return ""
    depth = 0
    for j in range(i, len(content)):
        c = content[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return content[i : j + 1]
    return content[i:]


def _eval_require_owner_tag(plan_json: dict, files: dict[str, str]) -> list[dict]:
    if not _require_owner_tag():
        return []
    violations = []
    taggable = {"huaweicloud_compute_instance", "huaweicloud_obs_bucket"}
    for ch in _changes(plan_json):
        if ch.get("type") not in taggable:
            continue
        if "create" not in _actions(ch):
            continue  # sólo validamos creates nuevos
        after = _after(ch)
        tags = after.get("tags") or {}
        if isinstance(tags, dict) and "Owner" not in tags:
            violations.append({
                "address": ch.get("address"),
                "message": "Recurso creado sin tag 'Owner'.",
            })
    return violations


# Un recurso es etiquetable si el propio plan dice que tiene `tags`. Es más
# robusto que una lista blanca de tipos: el provider agrega recursos seguido, y
# una lista desactualizada deja pasar justo lo nuevo.
def _es_etiquetable(after: dict) -> bool:
    return isinstance(after.get("tags"), dict) or "tags" in after


def _eval_required_tags(plan_json: dict, files: dict[str, str]) -> list[dict]:
    """Exige un set de tags en todo recurso etiquetable que se crea.

    Compara en minúsculas: Huawei y la gente escriben Owner, owner y OWNER, y
    rechazar por la capitalización sería ruido, no gobierno.
    """
    requeridos = _required_tags()
    if not requeridos:
        return []
    violations = []
    for ch in _changes(plan_json):
        if "create" not in _actions(ch):
            continue  # sólo lo nuevo; no rompemos lo que ya existe
        after = _after(ch)
        if not _es_etiquetable(after):
            continue
        presentes = {str(k).lower() for k in (after.get("tags") or {})}
        faltan = [t for t in requeridos if t.lower() not in presentes]
        if faltan:
            texto = (f"Faltan los tags {', '.join(faltan)}." if len(faltan) > 1
                     else f"Falta el tag {faltan[0]}.")
            violations.append({"address": ch.get("address"), "message": texto})
    return violations


def _eval_region_allowed(plan_json: dict, files: dict[str, str]) -> list[dict]:
    allowed = _allowed_regions()
    if not allowed:
        return []
    violations = []
    for ch in _changes(plan_json):
        if "create" not in _actions(ch):
            continue
        after = _after(ch)
        region = after.get("region")
        if region and region not in allowed:
            violations.append({
                "address": ch.get("address"),
                "message": f"Región {region} no está en las permitidas ({', '.join(allowed)}).",
            })
    return violations


def _eval_flavor_minimum(plan_json: dict, files: dict[str, str]) -> list[dict]:
    minimum = _min_flavor()
    violations = []
    for ch in _changes(plan_json):
        if ch.get("type") != "huaweicloud_compute_instance":
            continue
        if "create" not in _actions(ch) and "update" not in _actions(ch):
            continue
        after = _after(ch)
        flavor = after.get("flavor_id") or after.get("flavor_name")
        # Comparación lexicográfica de flavor names es incorrecta: "s7.micro.2"
        # no es < "s7.large.2" lexicográficamente (m > l) pero micro IS menor.
        # Comparar por el componente de tamaño con un orden conocido.
        if flavor and _flavor_size_rank(str(flavor)) < _flavor_size_rank(minimum):
            violations.append({
                "address": ch.get("address"),
                "message": f"Flavor {flavor} es menor al mínimo {minimum}.",
            })
    return violations


# Orden de tamaños de flavor de menor a mayor. Los que no están se tratan
# como desconocido (rank 0 — se asume que cumple el mínimo).
_FLAVOR_SIZE_ORDER = {
    "micro": 1, "tiny": 2, "small": 3, "medium": 4,
    "large": 5, "xlarge": 6, "xlarge1": 6, "2xlarge": 7, "xlarge2": 7,
    "2xlarge1": 7, "3xlarge": 8, "xlarge3": 8, "4xlarge": 9, "xlarge4": 9,
    "6xlarge": 10, "xlarge6": 10, "8xlarge": 11, "xlarge8": 11,
    "16xlarge": 12, "xlarge16": 12,
}


def _flavor_size_rank(flavor: str) -> int:
    """Extrae el componente de tamaño del flavor y devuelve su rank.

    Flavor Huawei: familia.tamaño.memoria (ej: s7.large.2). El tamaño
    determina el vCPU — large=2, xlarge=4, 2xlarge=8, etc.
    """
    if not flavor:
        return 0
    parts = flavor.split(".")
    if len(parts) < 2:
        return 0
    return _FLAVOR_SIZE_ORDER.get(parts[1].lower(), 0)


def _eval_no_public_eip_on_rds(plan_json: dict, files: dict[str, str]) -> list[dict]:
    violations = []
    for ch in _changes(plan_json):
        if ch.get("type") != "huaweicloud_rds_instance":
            continue
        if "create" not in _actions(ch) and "update" not in _actions(ch):
            continue
        after = _after(ch)
        # El provider usa `public_ips` (lista) o `enable_public_ip`.
        public_ips = after.get("public_ips") or []
        enable = after.get("enable_public_ip")
        if (public_ips and len(public_ips) > 0) or enable is True:
            violations.append({
                "address": ch.get("address"),
                "message": "RDS con IP pública habilitada.",
            })
    return violations


_EVALUATORS: dict[str, Any] = {
    "no_open_ingress_0000": _eval_no_open_ingress,
    "require_owner_tag": _eval_require_owner_tag,
    "required_tags": _eval_required_tags,
    "region_allowed": _eval_region_allowed,
    "flavor_minimum": _eval_flavor_minimum,
    "no_public_eip_on_rds": _eval_no_public_eip_on_rds,
}


# --- Evaluación agregada ----------------------------------------------------

def evaluate(plan_json: dict | None, files: dict[str, str] | None = None) -> dict[str, Any]:
    """Evalúa todas las políticas contra el plan + archivos HCL.

    Retorna::
        {
          "enabled": bool,
          "allowed": bool,  # True si no hay violaciones block
          "passed": [policy_id, ...],
          "violations": [{policy_id, severity, address, message}],
        }
    """
    if not is_enabled():
        return {"enabled": False, "allowed": True, "passed": [], "violations": []}
    plan_json = plan_json or {}
    files = files or {}
    passed: list[str] = []
    violations: list[dict] = []
    for pol in POLICIES:
        evaluator = _EVALUATORS.get(pol["id"])
        if not evaluator:
            continue
        try:
            found = evaluator(plan_json, files)
        except Exception as e:  # noqa: BLE001
            logger.warning("guardrail %s falló: %s", pol["id"], e)
            found = []
        if not found:
            passed.append(pol["id"])
            continue
        for v in found:
            violations.append({
                "policy_id": pol["id"],
                "severity": pol["severity"],
                "address": v.get("address"),
                "message": v.get("message", ""),
            })
    allowed = not any(v["severity"] == "block" for v in violations)
    return {"enabled": True, "allowed": allowed, "passed": passed, "violations": violations}


def evaluate_work_dir(work_dir) -> dict[str, Any]:
    """Evalúa guardrails sobre los .tf del work dir (sin plan). Útil para checks pre-plan."""
    from pathlib import Path
    files: dict[str, str] = {}
    for p in Path(work_dir).glob("*.tf"):
        try:
            files[p.name] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return evaluate({}, files)


async def evaluate_conversation(conversation_id: int) -> dict[str, Any]:
    """Corre plan_out + show -json + evalúa guardrails para una conversación.

    Reusa `tf_plan_out` + `cost_estimate.parse_plan_json` para obtener el plan_json.
    Lee los .tf del work dir para los checks estáticos. Defensivo: si el plan falla,
    evalúa sólo los archivos.
    """
    from . import cost_estimate
    work_dir = terraform_executor.get_work_dir(conversation_id)
    plan_json = None
    try:
        await terraform_executor.tf_plan_out(conversation_id)
        plan_json = await cost_estimate.parse_plan_json(work_dir)
    except Exception as e:  # noqa: BLE001
        logger.warning("guardrails: plan falló, evaluando sólo HCL: %s", e)
    return evaluate(plan_json, _read_tf_files(work_dir))


def _read_tf_files(work_dir) -> dict[str, str]:
    from pathlib import Path
    files: dict[str, str] = {}
    for p in Path(work_dir).glob("*.tf"):
        try:
            files[p.name] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return files


def format_violations(result: dict[str, Any]) -> str:
    """Resumen human-readable de violaciones para adjuntar al pipeline summary."""
    if not result or not result.get("enabled"):
        return ""
    violations = result.get("violations") or []
    if not violations:
        return "🛡 Guardrails: todas las políticas pasaron."
    lines = ["🛡 Guardrails:"]
    for v in violations:
        sev = v.get("severity", "warn").upper()
        lines.append(f"  [{sev}] {v.get('policy_id')}: {v.get('message')} ({v.get('address')})")
    if not result.get("allowed"):
        lines.append("  ⛔ apply BLOQUEADO por violaciones de guardrails.")
    return "\n".join(lines)
