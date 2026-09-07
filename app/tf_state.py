"""Sintetiza HCL válido desde el state de Terraform + el schema del provider.

`terraform plan -generate-config-out` NO suprime la validación de argumentos
requeridos para el provider huaweicloud (p. ej. `name` y el bloque `network`
de `huaweicloud_compute_instance`), así que el flujo de import falla para
recursos con required args/blocks aun cuando el recurso ya esté en state.

Este módulo lo reemplaza: lee el state con `terraform state pull` (JSON crudo,
sin validar la config) y el schema con `terraform providers schema -json` para
saber qué attrs son computed/read-only, y sintetiza un bloque HCL válido y
applyable. Es la base robusta para import y resize.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from . import terraform_executor

logger = logging.getLogger(__name__)

# Atributos que Terraform rechaza si se declaran en config (read-only puros),
# además de los que el schema marque computed=True & optional=False.
_FORCED_READONLY = {"id"}


async def pull_state(work_dir: Path) -> dict | None:
    """`terraform state pull` → state JSON parseado. None si falla."""
    res = await terraform_executor.run_terraform("state", work_dir, extra_args=["pull"])
    if not res.success:
        logger.warning("tf_state: state pull falló: %s", (res.stderr or res.stdout)[:300])
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as e:
        logger.warning("tf_state: state pull no es JSON: %s", e)
        return None


async def provider_schemas(work_dir: Path) -> dict | None:
    """`terraform providers schema -json` → schema JSON parseado. None si falla."""
    res = await terraform_executor.run_terraform(
        "providers", work_dir, extra_args=["schema", "-json"]
    )
    if not res.success:
        logger.warning("tf_state: providers schema falló: %s", (res.stderr or res.stdout)[:300])
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as e:
        logger.warning("tf_state: providers schema no es JSON: %s", e)
        return None


def _resource_schema(schemas: dict, tf_type: str) -> dict | None:
    """Busca el resource_schema de `tf_type` en cualquier provider del JSON."""
    for prov in schemas.get("provider_schemas", {}).values():
        rs = prov.get("resource_schemas", {}) or {}
        if tf_type in rs:
            return rs[tf_type]
    return None


def _is_writeable(attr: dict) -> bool:
    """True si el attr puede declararse en config (no es computed puro)."""
    if attr.get("required"):
        return True
    # computed puro (sin optional) → read-only.
    return not (attr.get("computed") and not attr.get("optional"))


def _hcl_scalar(val: Any) -> str | None:
    """Renderiza un valor escalar/lista a literal HCL. None si no se puede."""
    if val is None:
        return None
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val)
    if isinstance(val, list):
        items = [_hcl_scalar(v) for v in val]
        if any(i is None for i in items):
            return None
        return "[" + ", ".join(items) + "]"
    if isinstance(val, dict):
        # map attribute → { k = v, ... }
        pairs = []
        for k, v in val.items():
            rv = _hcl_scalar(v)
            if rv is None:
                return None
            pairs.append(f"{k} = {rv}")
        return "{ " + ", ".join(pairs) + " }" if pairs else "{}"
    return None


def _render_block(attrs: dict, schema_block: dict, indent: str) -> str:
    """Renderiza el cuerpo de un bloque HCL desde attrs + schema del bloque."""
    lines: list[str] = []
    attr_schemas = schema_block.get("attributes", {}) or {}
    block_types = schema_block.get("block_types", {}) or {}

    for name, val in attrs.items():
        if name in _FORCED_READONLY:
            continue
        # Attr read-only del schema → omitir.
        if name in attr_schemas and not _is_writeable(attr_schemas[name]):
            continue
        # Bloque anidado (list of dicts) → bloques HCL repetidos.
        if name in block_types and isinstance(val, list):
            nested_schema = block_types[name].get("block", {})
            for item in val:
                if not isinstance(item, dict):
                    continue
                lines.append(f"{indent}{name} {{")
                body = _render_block(item, nested_schema, indent + "  ")
                if body:
                    lines.append(body)
                lines.append(f"{indent}}}")
            continue
        # Attr escalar/map/list → render literal HCL.
        rendered = _hcl_scalar(val)
        if rendered is None:
            continue
        lines.append(f"{indent}{name} = {rendered}")
    return "\n".join(lines)


def synthesize_resource_hcl(
    tf_type: str, name: str, state: dict, schemas: dict
) -> str | None:
    """Sintetiza `resource "tf_type" "name" { ... }` válido desde state + schema."""
    inst = None
    for r in state.get("resources", []):
        if r.get("type") == tf_type and r.get("name") == name:
            instances = r.get("instances") or []
            if instances:
                inst = instances[0]
            break
    if not inst:
        logger.warning("tf_state: %s.%s no está en state", tf_type, name)
        return None
    attrs = inst.get("attributes") or {}
    rs = _resource_schema(schemas, tf_type) or {}
    block_schema = rs.get("block", {}) if rs else {}
    body = _render_block(attrs, block_schema, "  ")
    body_line = body + "\n" if body else ""
    return f'resource "{tf_type}" "{name}" {{\n{body_line}}}\n'


async def synthesize_from_workdir(
    work_dir: Path, tf_type: str, name: str
) -> str | None:
    """Conveniencia: pull state + schema + sintetiza un bloque HCL."""
    state = await pull_state(work_dir)
    if not state:
        return None
    schemas = await provider_schemas(work_dir)
    if not schemas:
        return None
    return synthesize_resource_hcl(tf_type, name, state, schemas)


def override_attribute(hcl: str, attr: str, value: str) -> str:
    """Pisa `attr = "..."` (o lo agrega) dentro del primer resource block.

    Usado por resize: sintetiza el bloque completo desde state y después cambia
    solo `flavor_id` al nuevo valor, dejando el resto igual para que plan
    detecte solo el drift de flavor.
    """
    import re

    pattern = re.compile(rf'(\n\s*){re.escape(attr)}\s*=\s*"[^"]*"')
    if pattern.search(hcl):
        return pattern.sub(lambda m: m.group(1) + f'{attr} = {json.dumps(value)}', hcl, count=1)
    # No estaba presente → insertarlo después de la línea `resource ... {`.
    lines = hcl.splitlines()
    for i, ln in enumerate(lines):
        if ln.strip().startswith("resource ") and ln.rstrip().endswith("{"):
            lines.insert(i + 1, f"  {attr} = {json.dumps(value)}")
            break
    return "\n".join(lines) + "\n"
