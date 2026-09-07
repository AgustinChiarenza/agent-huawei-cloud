"""Módulos locales reutilizables para Terraform.

Registry en código de módulos comunes (VPC+subnet+ECS+EIP, OBS bucket). El reconciler
(`terraform_executor._ensure_modules`) materializa `modules/<name>/*.tf` cuando un root
main.tf referencia `source = "./modules/<name>"`. Así el LLM sólo emite el `module {}`
block y el sistema escribe el módulo.

`instantiate` escribe un root main.tf con el module block + corre init→validate→plan.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from . import terraform_executor

logger = logging.getLogger(__name__)


# --- Módulo huawei-ecs: VPC + subnet + SG SSH + ECS + EIP ---
_HUAWEI_ECS_FILES = {
    "variables.tf": (
        'variable "name" {\n  type = string\n}\n'
        'variable "flavor_id" {\n  type    = string\n  default = "s6.large.2"\n}\n'
        'variable "image_id" {\n  type = string\n}\n'
        'variable "admin_pass" {\n  type      = string\n  sensitive = true\n}\n'
        'variable "availability_zone" {\n  type    = string\n  default = "la-south-2a"\n}\n'
        'variable "vpc_cidr" {\n  type    = string\n  default = "192.168.0.0/16"\n}\n'
        'variable "subnet_cidr" {\n  type    = string\n  default = "192.168.10.0/24"\n}\n'
        'variable "region" {\n  type    = string\n  default = "la-south-2"\n}\n'
        'variable "access_key" {\n  type      = string\n  sensitive = true\n}\n'
        'variable "secret_key" {\n  type      = string\n  sensitive = true\n}\n'
    ),
    "main.tf": (
        'terraform {\n'
        '  required_version = ">= 1.5"\n'
        '  required_providers {\n'
        '    huaweicloud = {\n'
        '      source  = "huaweicloud/huaweicloud"\n'
        '      version = ">= 1.0"\n'
        '    }\n'
        '  }\n'
        '}\n\n'
        'provider "huaweicloud" {\n'
        '  region     = var.region\n'
        '  access_key = var.access_key\n'
        '  secret_key = var.secret_key\n'
        '}\n\n'
        'resource "huaweicloud_vpc" "this" {\n'
        '  name = "${var.name}-vpc"\n'
        '  cidr = var.vpc_cidr\n'
        '}\n\n'
        'resource "huaweicloud_vpc_subnet" "this" {\n'
        '  name       = "${var.name}-subnet"\n'
        '  cidr       = var.subnet_cidr\n'
        '  vpc_id     = huaweicloud_vpc.this.id\n'
        '  gateway_ip = cidrhost(var.subnet_cidr, 1)\n'
        '}\n\n'
        'resource "huaweicloud_networking_secgroup" "this" {\n'
        '  name        = "${var.name}-sg"\n'
        '  description = "SSH access for ${var.name}"\n'
        '}\n\n'
        'resource "huaweicloud_networking_secgroup_rule" "ssh" {\n'
        '  direction         = "ingress"\n'
        '  ethertype         = "IPv4"\n'
        '  protocol          = "tcp"\n'
        '  port_range_min    = 22\n'
        '  port_range_max    = 22\n'
        '  remote_ip_prefix  = "0.0.0.0/0"\n'
        '  security_group_id = huaweicloud_networking_secgroup.this.id\n'
        '}\n\n'
        'resource "huaweicloud_compute_instance" "this" {\n'
        '  name              = var.name\n'
        '  flavor_id         = var.flavor_id\n'
        '  image_id          = var.image_id\n'
        '  availability_zone = var.availability_zone\n'
        '  admin_pass        = var.admin_pass\n'
        '  network {\n'
        '    uuid = huaweicloud_vpc_subnet.this.id\n'
        '  }\n'
        '  security_group_ids = [huaweicloud_networking_secgroup.this.id]\n'
        '}\n\n'
        'resource "huaweicloud_vpc_eip" "this" {\n'
        '  publicip {\n'
        '    type = "5_bgp"\n'
        '  }\n'
        '  bandwidth {\n'
        '    name        = "${var.name}-bw"\n'
        '    size        = 5\n'
        '    share_type  = "PER"\n'
        '    charge_mode = "traffic"\n'
        '  }\n'
        '}\n\n'
        # La EIP se asocia al PUERTO de la instancia, no a la instancia: el
        # provider no tiene `instance_id` acá (verificado contra
        # `terraform providers schema`). Con instance_id, validate cortaba con
        # "An argument named instance_id is not expected here".
        'resource "huaweicloud_vpc_eip_associate" "this" {\n'
        '  public_ip = huaweicloud_vpc_eip.this.address\n'
        '  port_id   = huaweicloud_compute_instance.this.network[0].port\n'
        '}\n'
    ),
    "outputs.tf": (
        'output "instance_id" {\n  value = huaweicloud_compute_instance.this.id\n}\n'
        'output "public_ip" {\n  value = huaweicloud_vpc_eip.this.address\n}\n'
        'output "vpc_id" {\n  value = huaweicloud_vpc.this.id\n}\n'
    ),
}

# --- Módulo huawei-obs-bucket: bucket private + lifecycle ---
_HUAWEI_OBS_BUCKET_FILES = {
    "variables.tf": (
        'variable "name" {\n  type = string\n}\n'
        'variable "acl" {\n  type    = string\n  default = "private"\n}\n'
        'variable "region" {\n  type    = string\n  default = "la-south-2"\n}\n'
        'variable "access_key" {\n  type      = string\n  sensitive = true\n}\n'
        'variable "secret_key" {\n  type      = string\n  sensitive = true\n}\n'
        'variable "versioning" {\n  type    = bool\n  default = true\n}\n'
    ),
    "main.tf": (
        'terraform {\n'
        '  required_version = ">= 1.5"\n'
        '  required_providers {\n'
        '    huaweicloud = {\n'
        '      source  = "huaweicloud/huaweicloud"\n'
        '      version = ">= 1.0"\n'
        '    }\n'
        '  }\n'
        '}\n\n'
        'provider "huaweicloud" {\n'
        '  region     = var.region\n'
        '  access_key = var.access_key\n'
        '  secret_key = var.secret_key\n'
        '}\n\n'
        # `versioning` es un ARGUMENTO bool, no un bloque, y `lifecycle_rule`
        # exige `name` (verificado contra `terraform providers schema`).
        'resource "huaweicloud_obs_bucket" "this" {\n'
        '  bucket        = var.name\n'
        '  acl           = var.acl\n'
        '  force_destroy = false\n'
        '  versioning    = var.versioning\n'
        '  lifecycle_rule {\n'
        '    name    = "expira-versiones-viejas"\n'
        '    enabled = true\n'
        '    prefix  = ""\n'
        '    noncurrent_version_expiration {\n'
        '      days = 90\n'
        '    }\n'
        '  }\n'
        '}\n'
    ),
    "outputs.tf": (
        'output "bucket" {\n  value = huaweicloud_obs_bucket.this.bucket\n}\n'
        'output "id" {\n  value = huaweicloud_obs_bucket.this.id\n}\n'
    ),
}


MODULES: dict[str, dict[str, Any]] = {
    "huawei-ecs": {
        "name": "huawei-ecs",
        "description": "VPC + subnet + security group SSH + ECS + EIP asociada. Infra completa de una VM.",
        "variables": [
            {"name": "name", "type": "string", "description": "Nombre base (sufija -vpc, -subnet, -sg)."},
            {"name": "flavor_id", "type": "string", "default": "s6.large.2", "description": "Flavor de la ECS."},
            {"name": "image_id", "type": "string", "description": "ID de imagen (OBS/IMS)."},
            {"name": "admin_pass", "type": "string", "sensitive": True, "description": "Password de admin."},
            {"name": "availability_zone", "type": "string", "default": "la-south-2a"},
            {"name": "vpc_cidr", "type": "string", "default": "192.168.0.0/16"},
            {"name": "subnet_cidr", "type": "string", "default": "192.168.10.0/24"},
        ],
        "files": _HUAWEI_ECS_FILES,
    },
    "huawei-obs-bucket": {
        "name": "huawei-obs-bucket",
        "description": "Bucket OBS private con versioning + lifecycle (expira versiones viejas a 90d).",
        "variables": [
            {"name": "name", "type": "string", "description": "Nombre del bucket (globalmente único)."},
            {"name": "acl", "type": "string", "default": "private"},
            {"name": "versioning", "type": "bool", "default": True},
        ],
        "files": _HUAWEI_OBS_BUCKET_FILES,
    },
}


_OUTPUT_RE = re.compile(r'output\s+"([^"]+)"')


def module_outputs(module_name: str) -> list[str]:
    """Outputs que expone un módulo, leídos de su propio outputs.tf.

    Derivados del template, no de una lista escrita a mano: así no pueden
    desincronizarse cuando alguien toca el módulo.
    """
    spec = MODULES.get(module_name)
    if spec is None:
        return []
    return _OUTPUT_RE.findall(spec["files"].get("outputs.tf", ""))


def list_modules() -> list[dict]:
    """Lista módulos para el front/LLM (sin el HCL crudo).

    Incluye los outputs: sin eso el modelo los inventa (`module.x.name` cuando
    el módulo expone `bucket`) y terraform corta con "This object does not have
    an attribute named ...".
    """
    return [
        {
            "name": m["name"],
            "description": m["description"],
            "variables": m["variables"],
            "outputs": module_outputs(m["name"]),
        }
        for m in MODULES.values()
    ]


def write_module(work_dir: Path, module_name: str) -> Path | None:
    """Escribe `work_dir/modules/<name>/*.tf` desde el template. Idempotente."""
    spec = MODULES.get(module_name)
    if spec is None:
        return None
    mod_dir = work_dir / "modules" / module_name
    mod_dir.mkdir(parents=True, exist_ok=True)
    for filename, content in spec["files"].items():
        (mod_dir / filename).write_text(content, encoding="utf-8")
    return mod_dir


# module "X" { source = "./modules/<name>" }
_MODULE_RE = re.compile(r'module\s+"[^"]+"\s*\{[^}]*?source\s*=\s*"\./modules/([^"]+)"', re.DOTALL)


def ensure_modules(work_dir: Path) -> list[str]:
    """Detecta módulos locales referenciados y los materializa.

    Retorna la lista de módulos escritos. Llamado desde `_reconcile_tf_files`.
    """
    written: list[str] = []
    referenced: set[str] = set()
    for p in work_dir.glob("*.tf"):
        text = p.read_text(encoding="utf-8", errors="replace")
        for m in _MODULE_RE.finditer(text):
            referenced.add(m.group(1))
    for name in referenced:
        if name in MODULES:
            if write_module(work_dir, name) is not None:
                written.append(name)
        else:
            logger.warning("ensure_modules: módulo '%s' referenciado pero no está en el registry", name)
    return written


def _root_hcl(module_name: str, params: dict, region: str = "la-south-2") -> dict[str, str]:
    """Root main.tf que referencia el módulo + versions/providers/variables."""
    spec = MODULES[module_name]
    safe = module_name.replace("-", "_")
    # Argumentos del module block desde params.
    args_lines = [f'  source = "./modules/{module_name}"']
    for var in spec["variables"]:
        vname = var["name"]
        if vname in ("region", "access_key", "secret_key"):
            continue  # se pasan por var.* del root
        if vname in params:
            val = params[vname]
            if isinstance(val, bool):
                args_lines.append(f'  {vname} = {str(val).lower()}')
            elif isinstance(val, (int, float)):
                args_lines.append(f'  {vname} = {val}')
            else:
                args_lines.append(f'  {vname} = "{val}"')
    args_lines.append('  region     = var.region')
    args_lines.append('  access_key = var.access_key')
    args_lines.append('  secret_key = var.secret_key')
    module_block = (
        f'module "{safe}" {{\n' + "\n".join(args_lines) + "\n}\n"
    )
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
            'variable "region" {\n  type    = string\n'
            f'  default = "{region}"\n}}\n'
            'variable "access_key" {\n  type      = string\n  sensitive = true\n}\n'
            'variable "secret_key" {\n  type      = string\n  sensitive = true\n}\n'
        ),
        "main.tf": module_block,
    }


def instantiate(module_name: str, params: dict, conversation_id: int) -> dict:
    """Escribe root main.tf con el module block + corre init→validate→plan.

    Returns: {ok, files, plan?, error?}
    """
    import asyncio
    if module_name not in MODULES:
        return {"ok": False, "error": f"módulo desconocido: {module_name}"}
    from . import credentials
    creds = credentials.resolve_creds()
    region = (creds.region if creds else "la-south-2") or "la-south-2"
    try:
        files = _root_hcl(module_name, params, region)
        work_dir = terraform_executor.write_files(conversation_id, files)
        # ensure_modules se invoca vía _reconcile_tf_files en write_files, pero
        # write_files corre el reconciler → ya materializó modules/<name>/.
        # Pipeline init → validate → plan.
        loop = asyncio.new_event_loop()
        try:
            init = loop.run_until_complete(terraform_executor.tf_init(conversation_id))
            validate = loop.run_until_complete(terraform_executor.tf_validate(conversation_id))
            plan = loop.run_until_complete(terraform_executor.tf_plan_out(conversation_id))
        finally:
            loop.close()
        ok = init.success and validate.success and plan.success
        return {
            "ok": ok,
            "files": list(files.keys()),
            "work_dir": str(work_dir),
            "init": {"success": init.success, "stderr": init.stderr[-300:]},
            "validate": {"success": validate.success, "stderr": validate.stderr[-300:]},
            "plan": {"success": plan.success, "stdout": plan.stdout[-800:], "stderr": plan.stderr[-300:]},
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("tf_modules.instantiate falló: %s", e)
        return {"ok": False, "error": str(e)}
