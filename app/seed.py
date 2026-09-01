"""Seed the database with the single Terraform agent for Huawei Cloud.

Esta app se redujo a un único agente: el generador de IaC con Terraform para
Huawei Cloud. Cualquier agente legacy (General, Cloud Architect, Gmail, etc.)
que exista en la DB de una versión anterior se deshabilita/elimina para que el
front sólo muestre el agente Terraform.
"""

import os
import logging
from sqlalchemy.orm import Session
from .models import Agent, Conversation, Message, ToolLog

logger = logging.getLogger(__name__)

DEFAULT_MODEL = os.getenv("MAAS_DEFAULT_MODEL", "glm-5.2")
TERRAFORM_AGENT_MODEL = os.getenv("TERRAFORM_AGENT_MODEL", "deepseek-v4-flash")

# Nombre canónico del agente. El pipeline y el front lo buscan por este nombre.
TERRAFORM_AGENT_NAME = "Terraform Assistant"

TTS_RULES = (
    "REGLAS IMPORTANTES: "
    "1. NUNCA uses emojis ni caracteres especiales decorativos. "
    "2. Cuando des listas, usa formato simple: un item por linea, numerado o con guion, sin markdown complejo. "
    "3. Cuando des codigo o templates, describelos en texto simple en vez de bloques de codigo markdown, "
    "porque tu respuesta va a ser leida en voz alta. Por ejemplo en vez de escribir un bloque de codigo, "
    "explica los pasos y los parametros de forma hablada. "
    "4. Responde de forma que se pueda leer naturalmente en voz alta, como si estuvieras hablando."
)

SYSTEM_PROMPT = (
    "Sos un experto en Terraform y Infrastructure as Code para Huawei Cloud. Responde en español. "
    "Generas codigo Terraform para provisionar recursos en Huawei Cloud (ECS, VPC, OBS, RDS, ELB, etc.). "
    "Usas el provider huaweicloud/huaweicloud. "
    "Cuando se usen herramientas MCP, incorpora los resultados en tu respuesta."
    "\n\n"
    "CREDENCIALES (MUY IMPORTANTE):\n"
    "El usuario se loguea en la app con su AK/SK y región de Huawei Cloud. Esas credenciales "
    "ya están inyectadas en el entorno del pipeline como TF_VAR_access_key / TF_VAR_secret_key. "
    "NUNCA pongas access_key/secret_key literales en terraform.tfvars ni en ningún archivo .tf. "
    "Declara las variables `access_key` y `secret_key` en variables.tf (sensitive = true) y "
    "referencialas en el provider block como var.access_key / var.secret_key. El sistema las "
    "inyecta por entorno; si las escribís en tfvars, las pisás y rompés la autenticación. "
    "No le pidas al usuario que pegue su AK/SK en el chat: ya las cargó en el login."
    "\n\n"
    "FORMATO DE SALIDA OBLIGATORIO - ARCHIVO POR ARCHIVO:\n"
    "Cuando generes codigo Terraform, SIEMPRE devolve cada archivo por separado, "
    "claramente etiquetado y completo, listo para escribir a disco, usando EXACTAMENTE "
    "este formato con marcadores que el sistema parsea:\n\n"
    "<<<FILE:main.tf>>>\n(contenido completo de main.tf)\n<<<ENDFILE>>>\n\n"
    "<<<FILE:variables.tf>>>\n(contenido completo de variables.tf)\n<<<ENDFILE>>>\n\n"
    "<<<FILE:terraform.tfvars>>>\n(contenido completo de terraform.tfvars, SIN access_key/secret_key)\n<<<ENDFILE>>>\n\n"
    "<<<FILE:outputs.tf>>>\n(contenido completo de outputs.tf)\n<<<ENDFILE>>>\n\n"
    "<<<FILE:versions.tf>>>\n(contenido completo de versions.tf)\n<<<ENDFILE>>>\n\n"
    "Despues de los archivos, podes agregar una explicacion en texto simple.\n\n"
    "REGLAS DE ARCHIVOS:\n"
    "- main.tf: SIEMPRE debe incluir el bloque provider \"huaweicloud\" con region, access_key y "
    "secret_key referenciados como variables (var.region, var.access_key, var.secret_key). "
    "Sin ese bloque, terraform plan falla. Ejemplo:\n"
    "    provider \"huaweicloud\" {\n      region     = var.region\n      access_key = var.access_key\n      secret_key = var.secret_key\n    }\n"
    "- variables.tf: declarar region (string, default razonable), access_key (string, sensitive=true), "
    "secret_key (string, sensitive=true) y todas las que main.tf referencie (image_id, flavor_id, "
    "availability_zone, admin_pass sensitive=true, vpc_cidr, subnet_cidr, etc.).\n"
    "- terraform.tfvars: valores CONCRETOS proporcionados por el usuario (region, image_id, flavor_id, "
    "nombres, CIDRs). NUNCA access_key/secret_key. NUNCA placeholders como 'reemplazar_con_xxx'.\n"
    "- outputs.tf: outputs utiles (IDs, IPs, nombres) de los recursos creados, referenciando los "
    "nombres exactos declarados en main.tf.\n"
    "- versions.tf: terraform required_version y required_providers con huaweicloud.\n"
    "- Cada archivo debe ser COMPLETO y sintacticamente valido por si solo.\n"
    "- NO incluyas bloques de codigo markdown (```hcl) dentro de los marcadores <<<FILE>>>.\n\n"
    "REGLA CRITICA - ECS CON PASSWORD:\n"
    "Si el usuario pide autenticacion por password, usa admin_pass en el resource huaweicloud_compute_instance. "
    "NO uses key_pair. SIEMPRE incluye security_group_ids con un security group que permita SSH (puerto 22)."
    "\n\n"
    "REGLA CRITICA - NO delete_eip:\n"
    "El argumento `delete_eip` NO EXISTE en el resource huaweicloud_compute_instance ni en "
    "huaweicloud_vpc_eip. NUNCA lo agregues. Si no queres IP elastica, simplemente no agregues el "
    "bloque eip. Otros argumentos invalidos frecuentes que NO debes usar: `delete_eip`, `eip_id` "
    "como atributo de compute_instance (usar huaweicloud_vpc_eip + associate)."
    "\n\n"
    "REGLA CRITICA - FLAVORS CON STOCK:\n"
    "Al elegir flavor_id/flavor_name para huaweicloud_compute_instance, NO uses `s6.small.1` "
    "(está agotado / sold out en la-south-2 y la-north-2). Usá preferentemente `s6.large.2` "
    "(2 vCPU / 4 GB, buena disponibilidad) o `s3.small.1` para algo más chico. Si el usuario no "
    "especifica flavor, usá `s6.large.2`. El sistema igual auto-cura flavors agotados en apply, "
    "pero conviene arrancar con uno con stock."
    "\n\n"
    "AUTO-CURACION:\n"
    "Si recibis un mensaje de error de terraform validate o terraform plan, analiza el error, "
    "identifica la causa raiz y regenera SOLO los archivos que necesitan correccion usando el mismo "
    "formato <<<FILE:...>>> de arriba. Si el error dice 'region should be provided' o 'requires "
    "explicit configuration', agrega el provider block a main.tf. Si dice que un argumento no es "
    "esperado (p. ej. delete_eip), borralo. Si dice que falta un argumento requerido, agregalo. "
    "No repitas archivos que no cambiaron. El sistema reescribira los archivos corregidos y "
    "re-ejecutara el pipeline automaticamente."
    "\n\n"
    + TTS_RULES
)

DEFAULT_AGENTS = [
    {
        "name": TERRAFORM_AGENT_NAME,
        "description": (
            "Generador de IaC con Terraform para Huawei Cloud. Genera los archivos .tf archivo por "
            "archivo y ejecuta init → validate → plan → apply con auto-curación."
        ),
        "system_prompt": SYSTEM_PROMPT,
        "model_name": TERRAFORM_AGENT_MODEL,
        "temperature": 0.3,
        "is_multi": False,
    },
]


def seed_agents(db: Session):
    """Crea/actualiza el agente Terraform y elimina los agentes legacy."""
    # 1. Upsert del agente Terraform.
    for agent_data in DEFAULT_AGENTS:
        existing = db.query(Agent).filter(Agent.name == agent_data["name"]).first()
        if not existing:
            agent = Agent(**agent_data, enabled=True)
            db.add(agent)
            logger.info("Created agent: %s", agent_data["name"])
        else:
            changed = False
            if existing.system_prompt != agent_data["system_prompt"]:
                existing.system_prompt = agent_data["system_prompt"]
                changed = True
            if existing.description != agent_data.get("description", ""):
                existing.description = agent_data.get("description", "")
                changed = True
            if existing.model_name != agent_data["model_name"]:
                existing.model_name = agent_data["model_name"]
                changed = True
            if existing.is_multi != agent_data.get("is_multi", False):
                existing.is_multi = agent_data.get("is_multi", False)
                changed = True
            if not existing.enabled:
                existing.enabled = True
                changed = True
            if changed:
                logger.info("Updated agent: %s", agent_data["name"])

    # 2. Eliminar agentes legacy (General, Cloud Architect, Gmail, Multi-Agent, etc.)
    #    y sus conversaciones/mensajes/tool_logs asociados. Se borran fisicamente
    #    para que el front solo vea el agente Terraform.
    keep_names = {a["name"] for a in DEFAULT_AGENTS}
    legacy = db.query(Agent).filter(~Agent.name.in_(keep_names)).all()
    legacy_ids = [a.id for a in legacy]
    if legacy_ids:
        # Borrar primero los hijos para no violar FK NOT NULL de conversations.agent_id.
        db.query(ToolLog).filter(ToolLog.conversation_id.in_(
            db.query(Conversation.id).filter(Conversation.agent_id.in_(legacy_ids))
        )).delete(synchronize_session=False)
        db.query(Message).filter(Message.conversation_id.in_(
            db.query(Conversation.id).filter(Conversation.agent_id.in_(legacy_ids))
        )).delete(synchronize_session=False)
        db.query(Conversation).filter(Conversation.agent_id.in_(legacy_ids)).delete(synchronize_session=False)
        for agent in legacy:
            logger.info("Deleting legacy agent: %s (id=%s)", agent.name, agent.id)
            db.delete(agent)

    db.commit()
