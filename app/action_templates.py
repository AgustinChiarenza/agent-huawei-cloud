"""Templates deterministas de HCL para acciones correctivas.

Sin LLM: el resize de un ECS genera un main.tf + variables.tf + versions.tf
canónicos que importan el recurso existente y cambian el flavor. Reusa el
patrón del reconciler de terraform_executor (provider block, versions.tf).
"""
from __future__ import annotations


def resize_hcl(name: str, flavor_id: str, region: str = "la-south-2") -> dict[str, str]:
    """Genera los .tf para resize de un ECS existente.

    El recurso se declara con el nuevo flavor_id. Combinado con
    `terraform import huaweicloud_compute_instance.<name> <id>` antes del plan,
    terraform detecta el drift de flavor y lo aplica en el apply.

    Returns: {filename: content} listo para `terraform_executor.write_files`.
    """
    safe_name = name.replace("-", "_").replace(".", "_")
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
            f'resource "huaweicloud_compute_instance" "{safe_name}" {{\n'
            f'  flavor_id = "{flavor_id}"\n'
            '  # image_id, name, etc. se heredan del state tras `terraform import`.\n'
            '}\n'
        ),
    }
