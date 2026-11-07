"""Tools que ejecuta la app, no el MCP.

`agent/tools.py` publica el catálogo del MCP —inventario, métricas, billing—.
Pero cotizar no es una consulta a Huawei: es lógica de esta app (arma el
paquete, elige la fuente de precio, arma el Excel). Vive acá y se enchufa en el
mismo `ejecutar` del loop, antes de que la llamada salga hacia el MCP.

El JSON Schema de abajo es lo único que el modelo va a leer, así que las dos
reglas del dominio están escritas ahí y no sólo en el código: si el schema no
dice que la EIP es opcional, el modelo va a inventarle una a cada cotización.

Son dos tools y la diferencia importa: `cotizar_ecs` es un paquete (una máquina,
o N iguales); `cotizar_infra` es el inventario de un cliente (N máquinas
distintas, un total, un costo por servidor). Cotizar una infra llamando N veces
a la primera obliga al modelo a sumar los totales él, y suma mal.

Las dos guardan la cotización a nombre del usuario del request y devuelven el
link del Excel: desde el chat se baja la misma planilla que desde el formulario.
"""
from __future__ import annotations

import logging
from typing import Any

from .. import cloud_bill, flavor_resolver, quote_fleet, quote_store, region_validator, user_ctx
from ..database import SessionLocal
from ..flavor_resolver import FlavorError
from ..quote_pricing import PERIOD_MONTH, PERIOD_YEAR, VOLUME_TYPES
from ..quote_service import (
    DEFAULT_SYSTEM_DISK_GB,
    EIP_TYPES,
    OS_SUFFIX,
    Disk,
    EcsQuoteRequest,
    QuoteError,
    anotar_flavor,
    quote_ecs,
)
from ..region_validator import RegionInvalida

logger = logging.getLogger(__name__)

COTIZAR_ECS = "cotizar_ecs"
COTIZAR_INFRA = "cotizar_infra"
COTIZAR_FACTURA = "cotizar_factura"
ESTIMAR_COSTO_PLAN = "estimar_costo_plan"
# Prefijo `finops_`: el sub-agente de FinOps la ve (ver subagents._es_finops).
FINOPS_HISTORIAL = "finops_historial"
FINOPS_DIARIO = "finops_diario"
FINOPS_COMPARAR = "finops_comparar"
FINOPS_TOP_RECURSOS = "finops_top_recursos"

_DISK_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "description": (
                "Tipo de disco EVS. Cada tipo cuesta distinto por GB. Acepta el "
                f"código ({', '.join(sorted(VOLUME_TYPES))}) o como se dice "
                "hablando ('general purpose', 'high io', 'sata'). Si el usuario "
                "no dijo ninguno, OMITILO: se usa disco de propósito general "
                "(GPSSD), que es el criterio por defecto. Sólo poné otro si lo pidió."
            ),
        },
        "size_gb": {"type": "integer", "minimum": 1},
    },
    "required": ["size_gb"],
}

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "region": {"type": "string", "description": (
            "Región de Huawei Cloud, ej. la-south-2 (Santiago). Si el usuario no "
            "la nombró, OMITILA: se usa la de la cuenta conectada. No la inventes "
            "ni uses códigos de AWS (sa-east-1 no existe en Huawei)."
        )},
        "flavor": {
            "type": "string",
            "description": (
                "Código del flavor, ej. x0.2u.4g (Flexus). Usalo SÓLO si el usuario "
                "nombró un flavor concreto. Si habló de vCPU y RAM ('4 vCPU con "
                "2 GB'), NO lo adivines: mandá vcpus y ram_gb y la tool elige el "
                "más barato que cumpla."
            ),
        },
        "vcpus": {
            "type": "integer", "minimum": 1,
            "description": (
                "Cantidad de vCPU pedidas. Alternativa a `flavor`: con vcpus + "
                "ram_gb la tool busca el flavor de cómputo general más barato de "
                "la región que cumpla, y te dice cuál eligió y por qué."
            ),
        },
        "ram_gb": {
            "type": "number", "minimum": 0.5,
            "description": "Memoria pedida en GB. Va junto con vcpus.",
        },
        "qty": {"type": "integer", "minimum": 1, "default": 1},
        "os_type": {"type": "string", "enum": sorted(OS_SUFFIX), "default": "linux"},
        "system_disk": dict(_DISK_SCHEMA, description=(
            "Disco de sistema. Si el usuario dijo un tamaño ('40gb de disco'), "
            "poné ese size_gb y omití el type. Si no dijo nada de disco, omitilo "
            "entero: se cotizan 40 GB de propósito general."
        )),
        "data_disks": {"type": "array", "items": _DISK_SCHEMA, "default": [],
                       "description": "Discos de datos adicionales. Vacío si no pidió."},
        "eip_mbps": {
            "type": ["integer", "null"], "minimum": 1,
            "description": (
                "Ancho de banda de la IP elástica en Mbps. OMITILO (o null) si la "
                "ECS no necesita IP pública — es un caso normal y frecuente "
                "(backend detrás de un balanceador, worker en subred privada). "
                "No le agregues una EIP a quien no la pidió: infla la cotización."
            ),
        },
        "eip_type": {"type": "string", "enum": sorted(EIP_TYPES), "default": "5_bgp"},
        "billing_mode": {
            "type": "string", "enum": ["on_demand", "prepaid", "reserved", "spot"],
            "default": "on_demand",
            "description": (
                "spot: Huawei no publica precio de spot, así que se cotiza el "
                "on-demand menos el descuento acordado y la línea queda "
                "rotulada como estimación. El descuento no aplica al disco."
            ),
        },
        "period_type": {"type": ["integer", "null"], "enum": [PERIOD_MONTH, PERIOD_YEAR, None],
                        "description": f"Sólo con prepaid: {PERIOD_MONTH}=mensual, {PERIOD_YEAR}=anual."},
        "period_num": {"type": "integer", "minimum": 1, "default": 1},
        "name": {"type": "string", "description": (
            "Nombre de la cotización, para el Excel y el listado. Si el usuario "
            "nombró al cliente o el proyecto, usalo."
        )},
    },
    # Nada es obligatorio a nivel schema: se puede pedir por vCPU/RAM en vez de
    # flavor, el disco tiene tipo por defecto y la región cae a la de la cuenta.
    # Con `region` requerida el modelo la INVENTABA (sa-east-1, de AWS) para
    # poder llamar; lo que falta de verdad lo reporta la tool con el motivo.
    "required": [],
}


# --- Cotizar una infra entera -----------------------------------------------
#
# El caso real es "te paso el inventario del cliente y decime cuánto sale en
# Huawei": una planilla con 12 servidores distintos. Con `cotizar_ecs` eso son 12
# llamadas y 12 totales que el modelo tiene que sumar —y suma mal—. Acá va todo
# junto y el total lo hace la app.

_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": (
            "Nombre del servidor como figura en el inventario del cliente "
            "('web-01', 'Base de datos', 'App server'). Se usa para mostrar "
            "cuánto sale cada uno."
        )},
        "qty": {"type": "integer", "minimum": 1, "default": 1,
                "description": "Cuántas máquinas iguales. Agrupá las idénticas acá."},
        "vcpus": {"type": "integer", "minimum": 1,
                  "description": "vCPU por máquina. Va con ram_gb."},
        "ram_gb": {"type": "number", "minimum": 0.5,
                   "description": "RAM por máquina en GB. Va con vcpus."},
        "flavor": {"type": "string", "description": (
            "Sólo si el inventario ya trae un flavor de Huawei. Si trae CPU y "
            "memoria (lo normal en un inventario de VMware, AWS u on-premise), "
            "mandá vcpus y ram_gb y la tool elige."
        )},
        "os_type": {"type": "string", "enum": sorted(OS_SUFFIX), "default": "linux"},
        "gpu": {"type": "boolean", "default": False, "description": (
            "True si esa máquina necesita GPU: el inventario dice GPU, CUDA, "
            "NVIDIA, inferencia o entrenamiento, o trae un tipo de instancia "
            "con acelerador (g4dn, g5, p3, p5, inf2 de AWS). Sin esto se elige "
            "cómputo general con los mismos vCPU y RAM y la GPU no se cotiza: "
            "el renglón sale a un quinto del precio y nada avisa."
        )},
        "system_disk": dict(_DISK_SCHEMA, description=(
            "Disco de sistema POR MÁQUINA. Omitilo si el inventario no lo dice: "
            "se cotizan 40 GB de propósito general."
        )),
        "data_disks": {"type": "array", "items": _DISK_SCHEMA, "default": [],
                       "description": "Discos de datos por máquina, si el inventario los trae."},
        "eip_mbps": {"type": ["integer", "null"], "minimum": 1, "description": (
            "Ancho de banda de IP pública en Mbps. Sólo para las máquinas que "
            "el inventario marca como públicas o expuestas a internet."
        )},
        "region": {"type": "string", "description": (
            "Sólo si ESE servidor va a otra región que el resto. Normalmente se "
            "omite y vale la región de la cotización."
        )},
        # `quote_fleet.a_request` ya leía el modo por renglón —un inventario
        # real mezcla reservados, por demanda y spot— pero el schema no lo
        # exponía, así que desde el chat no había forma de pedirlo.
        "billing_mode": {"type": "string",
                         "enum": ["on_demand", "prepaid", "reserved", "spot"],
                         "description": (
                             "Sólo si ESE servidor va en otro modo que el resto "
                             "de la cotización. Si se omite, hereda el de la "
                             "cotización entera."
                         )},
    },
    "required": ["name"],
}

_INFRA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "region": {"type": "string", "description": "Región de destino, ej. la-south-2."},
        "items": {"type": "array", "minItems": 1, "items": _ITEM_SCHEMA,
                  "description": "Un renglón por servidor (o por grupo de servidores iguales)."},
        "billing_mode": {"type": "string", "enum": ["on_demand", "prepaid", "reserved", "spot"],
                         "default": "on_demand",
                         "description": (
                             "spot: on-demand menos el descuento acordado "
                             "(Huawei no publica precio de spot); el disco no "
                             "se descuenta."
                         )},
        "period_type": {"type": ["integer", "null"], "enum": [PERIOD_MONTH, PERIOD_YEAR, None],
                        "description": f"Sólo con prepaid: {PERIOD_MONTH}=mensual, {PERIOD_YEAR}=anual."},
        "period_num": {"type": "integer", "minimum": 1, "default": 1},
        "name": {"type": "string", "description": (
            "Nombre de la cotización, para el Excel y el listado. Si el usuario "
            "nombró al cliente, usalo ('Migración ACME')."
        )},
    },
    # `region` opcional por el mismo motivo que en cotizar_ecs: requerida, el
    # modelo la inventaba.
    "required": ["items"],
}


# --- Cotizar factura de AWS --------------------------------------------------
#
# El usuario sube un PDF de su factura de AWS y quiere saber cuánto sale en
# Huawei. El agente extrae el texto del PDF con file_extractor y lo pasa acá.
# La tool parsea el bill, mapea cada item a un producto de Huawei y cotiza todo
# en una sola pasada: ECS, EVS, NAT, EIP, VPN, CCE, OBS, data transfer. Lo que
# no tiene equivalente directo va como passthrough con el costo de AWS.

_FACTURA_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["ecs", "evs", "nat", "nat_data", "eip", "eip_bw",
                     "vpn", "cce", "obs_storage", "obs_bw",
                     "rds", "rds_storage", "cbr",
                     "elb", "elb_data", "vpcep", "vpcep_data",
                     "er", "er_data", "functiongraph", "dataarts",
                     "dcs", "dds", "dms_kafka", "dms_rabbitmq", "sfs",
                     "waf", "apig", "modelarts", "gaussdb", "geminidb",
                     "css", "dis", "dli", "lts", "kms", "mrs", "drs",
                     "waf_dedicated", "vpn_gateway", "cdn", "ga", "workspace", "eg",
                     "hss", "sdrs", "apm", "cdm", "cfw", "servicestage",
                     "image_rec", "cbs", "ddm", "vod", "des",
                     "taurusdb", "taurusdb_storage", "mariadb",
                     "mariadb_storage", "css_storage", "esw",
                     "dws", "dws_storage", "rds_proxy", "cse", "nat_private",
                     "mas", "ga_accelerator", "dds_storage", "gaussdb_storage",
                     "geminidb_storage", "modelarts_storage",
                     "workspace_storage", "evs_snapshot",
                     "passthrough"],
            "description": (
                "Tipo de item. ecs=instancia, evs=disco, "
                "nat=nat gateway (spec: small/middle/large/xlarge, default "
                "small — ojo que el del medio es `middle`, no `medium`), "
                "nat_data=GB procesados por el nat: mandalo igual, se cotiza en "
                "$0 porque Huawei no lo cobra, y así se ve el ahorro frente a "
                "AWS, eip=ip elástica, eip_bw=ancho de banda "
                "de EIP (Mbps), vpn=vpn, cce=cluster kubernetes (spec: el "
                "tamaño suelto small/medium/large/xlarge cae en la familia s1, "
                "o el spec completo tipo cce.s2.xlarge si el bill dice la "
                "familia), "
                "obs_storage=object storage (GB/mes), obs_bw=egress de OBS/data "
                "transfer (GB), rds=base de datos, rds_storage=storage de RDS, "
                "cbr=backup por GB, "
                "elb=load balancer, elb_data=tráfico del ELB (GB), "
                "vpcep=VPC endpoint, vpcep_data=datos del VPC endpoint (GB), "
                "er=enterprise router (Transit Gateway), er_data=datos del ER (GB), "
                "functiongraph=Lambda, dataarts=Athena/Glue (paquete mensual), "
                "dcs=Redis (ElastiCache), dds=MongoDB (DocumentDB), "
                "dms_kafka=Kafka (MSK), dms_rabbitmq=RabbitMQ (Amazon MQ), "
                "sfs=SFS Turbo por GB (EFS), waf=WAF Cloud Mode, waf_dedicated=WAF Dedicated Instance, "
                "apig=API Gateway, modelarts=SageMaker, gaussdb=Aurora, "
                "geminidb=DynamoDB, css=OpenSearch, dis=Kinesis, "
                "dli=Athena por GB, lts=CloudWatch Logs por GB, kms=KMS, "
                "mrs=EMR, drs=DB Migration Service, vpn_gateway=VPN Gateway, "
                "cdn=CloudFront por GB, ga=Global Accelerator por GB, "
                "workspace=WorkSpaces VDI, eg=EventGrid/EventBridge, "
                "hss=Host Security/Inspector, sdrs=Business Recovery, "
                "apm=APM/CloudWatch APM, cdm=Cloud Data Migration, "
                "cfw=Cloud Firewall, servicestage=Elastic Beanstalk, "
                "image_rec=Rekognition, cbs=Lex, ddm=Distributed DB Middleware, "
                "vod=MediaConvert por GB, des=DataSync, "
                "taurusdb=Aurora MySQL, taurusdb_storage=volumen de "
                "TaurusDB (GB), mariadb=RDS MariaDB, "
                "mariadb_storage=volumen de MariaDB (GB), "
                "css_storage=volumen de Cloud Search (GB), "
                "esw=Enterprise Switch, "
                "dws=data warehouse (Redshift), "
                "dws_storage=volumen de DWS (GB), "
                "rds_proxy=RDS Proxy, cse=Cloud Service Engine, "
                "nat_private=NAT privado, mas=Multi-Active, "
                "ga_accelerator=la instancia del Global Accelerator (el tráfico "
                "va aparte en ga), "
                "dds_storage/gaussdb_storage/geminidb_storage/"
                "modelarts_storage/workspace_storage=el volumen de cada uno "
                "(GB), evs_snapshot=snapshot de EVS por GB, "
                "passthrough=sin equivalente directo. "
                "IMPORTANTE: S3 egress y data transfer van como obs_bw (por GB), "
                "NO como eip_bw (que es Mbps de ancho de banda asignado). "
                "Tráfico INTERNO entre recursos de la misma VPC/región NO se cotiza."
            ),
        },
        "label": {"type": "string", "description": "Descripción del item, ej. 'r5b.8xlarge Windows'."},
        "spec": {"type": "string", "description": (
            "Especificación: flavor para ECS, tipo de disco para EVS (código o nombre "
            "comercial de Huawei: 'General Purpose SSD'=GPSSD, 'High I/O'=SAS, "
            "'Ultra-high I/O'=SSD, 'Common I/O'=SATA), tipo de bandwidth para EIP. "
            "Omitir si no aplica."
        )},
        "qty": {"type": "integer", "minimum": 1, "default": 1, "description": "Cantidad de instancias/unidades."},
        "size": {"type": "number", "description": (
            "Tamaño: GB para disco/storage/bandwidth data. Omitir si no aplica."
        )},
        "vcpus": {"type": "integer", "description": "vCPU — para kind=ecs o kind=rds."},
        "ram_gb": {"type": "number", "description": "RAM en GB — para kind=ecs o kind=rds."},
        "os_type": {"type": "string", "enum": ["linux", "windows"], "default": "linux", "description": "SO — sólo para kind=ecs."},
        "gpu": {"type": "boolean", "default": False, "description": (
            "True si la instancia de origen tiene GPU o acelerador: g4dn, g5, "
            "g6, p3, p4d, p5, inf1, inf2, trn1 de AWS; NC/ND/NV de Azure; "
            "a2/a3/g2 de GCP. Sin esto se cotiza cómputo general con los mismos "
            "vCPU y RAM y la GPU desaparece del total: una g4dn.xlarge sale "
            "USD 76/mes en vez de USD 384. La tool también lo deduce del `spec`, "
            "así que mandá el tipo de instancia completo en `spec` igual."
        )},
        "source_cost": {"type": "number", "description": (
            "Costo original en la nube de origen (USD). OBLIGATORIO para todos los "
            "items — se usa para la reconciliación y el cálculo de coverage."
        )},
        "note": {"type": "string", "description": (
            "Nota explicativa. Para passthrough: qué servicio de Huawei es el "
            "equivalente. Para ecs: contexto (dedicated, spot, sagemaker, etc.)."
        )},
        "source_ref": {"type": "string", "description": (
            "Referencia al renglón del bill (ej. 'row 3'). Para la hoja de "
            "reconciliación. Omitir si no aplica."
        )},
        "arch": {"type": "string", "description": (
            "Arquitectura de la instancia origen (x86_64 o aarch64). Para "
            "detectar mismatch con el flavor destino. Omitir si no aplica."
        )},
        "has_system_disk": {"type": "boolean", "default": True, "description": (
            "Si la instancia tiene volúmenes EBS asociados en el bill, poner "
            "false para no duplicar el disco de sistema. Default true."
        )},
        "engine": {"type": "string", "enum": ["sqlserver", "mysql", "postgresql"],
                   "description": "Motor — para kind=rds y kind=rds_storage."},
        "edition": {"type": "string", "enum": ["web", "standard", "enterprise"],
                    "description": "Edición de SQL Server — sólo para kind=rds con "
                                   "engine=sqlserver. Default standard."},
        "ha": {"type": "boolean", "default": False, "description": (
            "Primario + standby (Multi-AZ en AWS) — para kind=rds y kind=rds_storage."
        )},
        "license": {"type": "string", "enum": ["included", "byol"], "default": "included",
                    "description": "Licencia de SQL Server incluida o BYOL — sólo kind=rds."},
    },
    "required": ["kind", "label"],
}

_FACTURA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": _FACTURA_ITEM_SCHEMA,
            "description": (
                "Items del bill identificados por vos. Leé el bill de cualquier "
                "nube (AWS, Azure, GCP, Oracle, etc.), identificá cada item de "
                "infra o servicio, mapealo a un producto de Huawei y pasalo acá. "
                "Si no sabés qué es algo, buscalo en internet. Lo que no tenga "
                "equivalente directo va como kind='passthrough' con source_cost "
                "y una note explicando el equivalente de Huawei."
            ),
        },
        "region": {"type": "string", "description": (
            "Región de Huawei Cloud destino, ej. la-south-2. Si el usuario no "
            "la nombró, omitila: se usa la de la cuenta conectada."
        )},
        "name": {"type": "string", "description": (
            "Nombre para la cotización y el Excel. Si el usuario nombró al "
            "cliente o el proyecto, usalo."
        )},
        "source_cloud": {"type": "string", "description": (
            "Nube de origen (aws, azure, gcp, oracle, etc.). Sólo para etiquetas."
        )},
    },
    "required": ["items"],
}


def definiciones() -> list[dict]:
    """Definiciones en formato de function calling, para sumar al catálogo."""
    return [{
        "type": "function",
        "function": {
            "name": COTIZAR_ECS,
            "description": (
                "Cotiza el costo mensual de una o más ECS de Huawei Cloud, como paquete: "
                "compute + disco de sistema + discos de datos + IP elástica opcional. "
                "Usa el rating de BSS si hay credenciales conectadas (precio real de la "
                "cuenta) y el catálogo de lista si no. Devuelve el detalle por línea y el "
                "total por moneda. Las líneas que no se pudieron cotizar vuelven sin precio "
                "y con el motivo: no valen cero.\n\n"
                "Entiende pedidos hablados: 'che cotizame 3 ECS 2gb 4vCPU con 40gb de disco "
                "cada una' se traduce a qty=3, ram_gb=2, vcpus=4, system_disk.size_gb=40 "
                "(sin type, que toma el default). Reglas de criterio, aplicalas sin "
                "preguntar:\n"
                "1. Si habla de vCPU y RAM en vez de un flavor, mandá vcpus y ram_gb: la "
                "tool elige el más barato de cómputo general que cumpla. No inventes un "
                "código de flavor.\n"
                "2. Disco sin tipo = propósito general (GPSSD). No preguntes por el tipo. "
                "Acepta tipos de AWS (gp2, gp3, io1, io2, st1, sc1) y los traduce.\n"
                "3. Sin IP pública salvo que la pida. Es lo normal, no un olvido.\n"
                "4. Los tamaños son POR MÁQUINA: '3 ECS con 40gb cada una' es qty=3 y "
                "size_gb=40, no 120.\n"
                "5. data_disks: discos de datos adicionales aparte del de sistema. "
                "Cada uno lleva size_gb y, opcional, type.\n"
                "Cuando la respuesta traiga `flavor_elegido`, decí qué flavor salió y "
                "contra qué compitió — sobre todo si había uno más barato descartado por "
                "ser burstable: eso el que cotiza lo tiene que saber.\n"
                "Si la respuesta trae `excel_url`, cerrá pasándole ese link al usuario "
                "tal cual vino, para que se baje la cotización en Excel.\n"
                "Para varios servidores DISTINTOS (el inventario de un cliente) no llames "
                "a esta tool varias veces: usá `cotizar_infra`, que los cotiza juntos y "
                "saca un solo total."
            ),
            "parameters": _SCHEMA,
        },
    }, {
        "type": "function",
        "function": {
            "name": COTIZAR_INFRA,
            "description": (
                "Cotiza una infraestructura ENTERA en Huawei Cloud: varios servidores "
                "distintos en una sola cotización, con el costo de cada uno y el total "
                "de todo. Devuelve además un Excel descargable.\n\n"
                "Usala cuando el usuario pasa el inventario de un cliente —una planilla, "
                "un listado, un párrafo con varias máquinas— y pregunta cuánto saldría en "
                "Huawei. Ejemplo: 'te paso la infra de este cliente: 2 web de 4 vCPU 8 GB, "
                "1 base de datos de 8 vCPU 32 GB con 500 GB de disco, 3 workers de 2 vCPU "
                "4 GB' son 3 renglones de `items`, con qty 2, 1 y 3.\n\n"
                "Reglas, aplicalas sin preguntar:\n"
                "1. Un renglón por tipo de servidor; las máquinas idénticas se agrupan con "
                "qty. No repitas el mismo renglón N veces.\n"
                "2. Los tamaños del inventario son POR MÁQUINA, no del grupo.\n"
                "3. CPU y memoria del inventario van como vcpus y ram_gb: la tool elige el "
                "flavor de cómputo general más barato que cumpla. No traduzcas vos a un "
                "código de flavor.\n"
                "4. Disco sin tipo = propósito general. IP pública sólo para las máquinas "
                "que el inventario marca como públicas.\n"
                "5. Si una fila del inventario no se entiende, mandá el resto igual: vuelve "
                "en `no_cotizados` con el motivo y se lo decís al usuario.\n"
                "6. Mandá el inventario COMPLETO en UNA sola llamada, aunque sean 200 "
                "renglones: la tool lo parte en tandas y lo cotiza junto. No lo partas vos "
                "en varias llamadas —cada una te vuelve a costar el inventario entero— ni "
                "le pidas al usuario que lo mande por partes.\n"
                "Al responder, mostrá el costo por servidor además del total, decí si el "
                "precio salió de la cuenta (bss) o del catálogo de lista, y pasá el link "
                "del Excel (`excel_url`) tal cual vino. Si la respuesta trae "
                "`resto_de_servidores`, el detalle vino recortado a los más caros: el "
                "total y `servidores_cotizados` son de TODOS, así que no digas que se "
                "cotizaron sólo los que ves — los demás están en el Excel."
            ),
            "parameters": _INFRA_SCHEMA,
        },
    }, {
        "type": "function",
        "function": {
            "name": COTIZAR_FACTURA,
            "description": (
                "Cotizador genérico para Huawei Cloud. Recibe items estructurados "
                "y cotiza TODO en una sola pasada: ECS, EVS, NAT, EIP, VPN, CCE, "
                "OBS, RDS, CBR, data transfer. Devuelve un Excel con 3 hojas: "
                "Summary, Quote y Reconciliation.\n\n"
                "USALA SIEMPRE que necesites generar una cotización con Excel. "
                "No es solo para bills — es el cotizador universal:\n"
                "- Bill de cualquier nube (AWS, Azure, GCP, Oracle): leé el bill, "
                "identificá TODOS los items, mapealos a productos de Huawei y "
                "pasalos. NUNCA dejes items fuera.\n"
                "- Infra con servicios además de ECS (OBS, NAT, VPN, CCE, RDS, etc.): "
                "armá los items y pasalos.\n"
                "- Correcciones a una cotización anterior: armá los items "
                "corregidos y volvé a llamar. Cada llamada genera un Excel NUEVO.\n"
                "Si no sabés qué es algo, buscalo en internet — no hay drama.\n\n"
                "Reglas, aplicalas sin preguntar:\n"
                "1. Para instancias (kind=ecs): mandá vcpus y ram_gb. La tool elige "
                "el flavor más barato que cumpla, preferiendo Flexus (x0). NO uses "
                "flavors T (t6, t7) — el usuario estandarizó en Flexus. "
                "No inventes un código de flavor de Huawei — pero "
                "SÍ mandá spec con el tipo de instancia ORIGEN (ej: 't3.medium', "
                "'t3a.medium', 'm5.large') para que la tool detecte si es burstable.\n"
                "2. Para discos (kind=evs): mandá size en GB y spec con el tipo TAL "
                "CUAL lo dijo el usuario (código o nombre comercial: 'General Purpose "
                "SSD', 'High I/O', 'Ultra-high I/O', 'Common I/O', o gp3/io1/st1/sc1 de "
                "AWS) — la tool lo traduce al código de Huawei; NO lo traduzcas vos "
                "(OJO: 'High I/O' es SAS, no SSD). Si no sabés el tipo, omití spec — "
                "se usa GPSSD.\n"
                "3. Para bases de datos (kind=rds): mandá engine, vcpus y ram_gb; "
                "la tool elige el flavor de RDS más barato que cumpla. Si el bill "
                "dice Multi-AZ mandá ha=true; si dice la edición de SQL Server "
                "(Web/Standard/Enterprise) mandá edition; si es BYOL, license=byol. "
                "NO inventes un código de flavor de RDS. Para el storage, "
                "kind=rds_storage con size en GB (y el mismo engine y ha).\n"
                "4. Para data transfer/egress de S3 (kind=obs_bw): mandá size "
                "en GB transferidos. NO uses eip_bw para data transfer — eip_bw "
                "es ancho de banda de EIP en Mbps, cotiza por Mbps/mes y da un "
                "precio totalmente distinto.\n"
                "5. Para ancho de banda de EIP (kind=eip_bw): mandá size en Mbps.\n"
                "6. Para storage (kind=obs_storage): mandá size en GB.\n"
                "7. Lo que no tenga equivalente directo → kind='passthrough' con "
                "source_cost y una note. NUNCA dejes items como 'pendiente'.\n"
                "8. source_cost es OBLIGATORIO para todos los items — se usa para "
                "la reconciliación y el cálculo de coverage.\n"
                "9. Si una instancia ECS tiene volúmenes EBS asociados en el bill, "
                "poné has_system_disk=false para no duplicar el disco.\n"
                "10. Saving Plans, Reserved Instances, Marketplace y similares no "
                "son infra: no los pasés.\n"
                "11. Si el bill tiene horas, convertí a cantidad: qty = "
                "max(1, round(horas / 730)).\n"
                "12. ELB (kind=elb): load balancer. kind=elb_data para "
                "tráfico/datos (size en GB). Equivalente de ALB/NLB de AWS. "
                "Cotizable ($0.053/h, catálogo local).\n"
                "13. VPC Endpoint (kind=vpcep): endpoint de servicio. "
                "BSS lo ratea (spec=vpcep.basic, $0.014/h). "
                "kind=vpcep_data para datos (size en GB) — passthrough.\n"
                "14. Enterprise Router (kind=er): equivalente de Transit Gateway. "
                "kind=er_data para datos (size en GB). Cotizable ($0.06/h por attachment).\n"
                "15. FunctionGraph (kind=functiongraph): equivalente de Lambda. "
                "Cotizable (pricing por uso, catálogo local).\n"
                "16. DataArts (kind=dataarts): equivalente de Athena/Glue. "
                "Paquete gestionado mensual (starter $428/mes) — passthrough.\n"
                "17. EIP por tráfico (kind=eip): si la EIP cobra por GB "
                "transferido, mandá size en GB.\n"
                "18. Tráfico INTERNO entre recursos de la misma VPC/región "
                "NO se cotiza — no lo pasés como item.\n"
                "19. DCS Redis (kind=dcs): ElastiCache. Cotizable ($0.730/h HA 8GB).\n"
                "20. DDS MongoDB (kind=dds): DocumentDB. Cotizable ($0.195/h).\n"
                "21. DMS Kafka (kind=dms_kafka): MSK. Cotizable ($0.041/h).\n"
                "22. DMS RabbitMQ (kind=dms_rabbitmq): Amazon MQ. Cotizable ($0.040/h).\n"
                "23. SFS Turbo (kind=sfs): EFS. Cotizable por GB ($0.000128/h/GB), mandá size en GB.\n"
                "24. WAF (kind=waf): Cloud Mode Professional. Cotizable ($0.2522/h = dominio $182.50/mo + reglas $1.022/mo + requests $0.60/mo por 1M).\n"
                "    WAF Dedicated (kind=waf_dedicated): instancia dedicada. Cotizable ($0.790/h por instancia).\n"
                "25. API Gateway (kind=apig): Cotizable ($3.460/h professional).\n"
                "26. ModelArts (kind=modelarts): SageMaker. Cotizable ($0.571/h CPU 8u).\n"
                "27. GaussDB (kind=gaussdb): Aurora. Cotizable ($0.344/h 4vCPU HA).\n"
                "28. GeminiDB (kind=geminidb): DynamoDB. Cotizable ($0.274/h 8GB).\n"
                "29. Cloud Search (kind=css): OpenSearch. Cotizable ($0.231/h 4vCPU).\n"
                "    Su volumen (kind=css_storage): cotizable por GB "
                "($0.000614/h/GB), mandá size en GB.\n"
                "30. DIS (kind=dis): Kinesis. Cotizable ($0.0117/h partition).\n"
                "31. DLI (kind=dli): Athena serverless. Cotizable por GB ($0.0055/GB), mandá size en GB.\n"
                "32. LTS (kind=lts): CloudWatch Logs. Cotizable por GB ($0.000125/GB), mandá size en GB.\n"
                "33. KMS (kind=kms): Key Management. Cotizable ($0.001388/h por key).\n"
                "34. MRS (kind=mrs): EMR. Cotizable ($0.044/h nodo).\n"
                "35. DRS (kind=drs): Database Migration Service. Cotizable ($0.140/h).\n"
                "36. VPN Gateway (kind=vpn_gateway): Cotizable ($0.0082/h).\n"
                "37. CBR (kind=cbr): AWS Backup. Cotizable por GB ($0.000069/h/GB), mandá size en GB.\n"
                "38. CDN (kind=cdn): CloudFront. Cotizable por GB ($0.023/GB), mandá size en GB.\n"
                "39. Global Accelerator (kind=ga): Cotizable por GB ($0.105/GB), mandá size en GB.\n"
                "40. Workspace (kind=workspace): WorkSpaces VDI. Cotizable ($0.0001/h por desktop).\n"
                "41. EventGrid (kind=eg): EventBridge. Cotizable ($0.500/evento).\n"
                "42. HSS (kind=hss): Inspector. Cotizable ($0.010/h por servidor).\n"
                "43. SDRS (kind=sdrs): Business Recovery. Cotizable ($0.0266/h).\n"
                "44. APM (kind=apm): CloudWatch APM. Cotizable ($0.040/h por instancia).\n"
                "45. CDM (kind=cdm): Cloud Data Migration. Cotizable ($0.010/h).\n"
                "46. CFW (kind=cfw): Cloud Firewall. Cotizable ($0.060/h).\n"
                "47. ServiceStage (kind=servicestage): Elastic Beanstalk. Cotizable ($0.030/h).\n"
                "48. Image Recognition (kind=image_rec): Rekognition. Cotizable ($0.0087/call).\n"
                "49. CBS (kind=cbs): Lex. Cotizable ($0.220/h por bot).\n"
                "50. DDM (kind=ddm): Distributed DB Middleware. Cotizable ($0.360/h por nodo).\n"
                "51. VOD (kind=vod): MediaConvert. Cotizable por GB ($0.0021/GB), mandá size en GB.\n"
                "52. DES (kind=des): DataSync. Cotizable ($0.040/h).\n"
                "53. TaurusDB (kind=taurusdb): Aurora MySQL. Cotizable ($0.26/h 4vCPU).\n"
                "    Su volumen (kind=taurusdb_storage): por GB ($0.0004/h/GB), mandá size en GB.\n"
                "54. RDS for MariaDB (kind=mariadb): Cotizable ($0.29/h 2vCPU HA).\n"
                "    Su volumen (kind=mariadb_storage): por GB ($0.00048/h/GB), mandá size en GB.\n"
                "55. Enterprise Switch (kind=esw): Cotizable ($7.50/h medium HA).\n"
                "56. DWS (kind=dws): Redshift. Cotizable ($0.43/h 4vCPU/16GB).\n"
                "    Su volumen (kind=dws_storage): por GB ($0.0006/h/GB), mandá size en GB.\n"
                "57. RDS Proxy (kind=rds_proxy): Cotizable ($0.16/h 2vCPU).\n"
                "58. CSE (kind=cse): registro de microservicios (~Cloud Map). "
                "Cotizable ($1.83/h s1.small).\n"
                "65. NAT Gateway (kind=nat): Cotizable por tamaño — small $0.1016/h, "
                "middle $0.1905/h, large $0.3746/h, xlarge $0.6604/h. AWS no tiene "
                "tamaños, así que si el bill no dice nada va small.\n"
                "66. Los GB que procesa el NAT (kind=nat_data) NO se cobran en "
                "Huawei: la línea sale en $0 con la nota. AWS cobra $0.045/GB, "
                "así que es un ahorro a mostrar, no un costo.\n"
                "67. CCE (kind=cce): EKS. Cotizable en las 12 variantes — "
                "s1.small $0.12/h, s1.medium $0.23/h, s1.large $0.44/h, "
                "s1.xlarge $1.09/h; s2/t2 son el doble o más (s2.xlarge $3.27/h). "
                "EKS no tiene tiers; si el bill no dice el tamaño del cluster va "
                "s1.small, que es el conservador.\n"
                "59. NAT privado (kind=nat_private): Cotizable ($0.102/h small). "
                "Es un producto distinto del NAT público (kind=nat).\n"
                "60. MAS (kind=mas): Multi-Active. Cotizable ($3.00/h).\n"
                "61. Global Accelerator: son DOS líneas. La instancia "
                "(kind=ga_accelerator, $0.356/h) y el tráfico (kind=ga, por GB).\n"
                "62. Snapshot de EVS (kind=evs_snapshot): snapshot de EBS. "
                "Por GB ($0.0000651/h/GB), mandá size en GB.\n"
                "63. Volúmenes que antes no se podían cotizar, todos por GB "
                "(mandá size): dds_storage ($0.00072), gaussdb_storage "
                "($0.000438), geminidb_storage ($0.000496), modelarts_storage "
                "($0.00013), workspace_storage ($0.00013).\n"
                "64. Workspace (kind=workspace): WorkSpaces. Cotizable "
                "($0.084/h 2vCPU/4GB); su disco va en workspace_storage.\n"
                "NUNCA inventes precios de memoria ni URLs. Siempre llamá esta "
                "tool para generar el Excel. Si la respuesta trae `excel_url`, "
                "pasale ese link al usuario tal cual vino."
            ),
            "parameters": _FACTURA_SCHEMA,
        },
    }, {
        "type": "function",
        "function": {
            "name": ESTIMAR_COSTO_PLAN,
            "description": (
                "Estima cuánto va a costar POR MES el Terraform generado en esta "
                "conversación: corre `terraform plan`, toma los recursos que el plan "
                "crea/elimina (ECS con su disco de sistema, volúmenes EVS, EIP con su "
                "ancho de banda) y los cotiza con el mismo cotizador que las tools de "
                "cotización. Devuelve el Δ mensual, los items con precio, los que "
                "quedaron sin precio y si excede el presupuesto configurado.\n\n"
                "Usala cuando el usuario pregunte cuánto va a costar lo que se generó, "
                "si entra en el presupuesto, o antes de un apply grande. No sirve para "
                "cotizar algo que todavía no está en Terraform: para eso están "
                "cotizar_ecs / cotizar_infra. Sin argumentos."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }, {
        "type": "function",
        "function": {
            "name": FINOPS_HISTORIAL,
            "description": (
                "Gasto mensual de la cuenta en los últimos N ciclos (BSS, incluye el "
                "corriente), con el desglose por servicio de cada mes y la variación "
                "contra el mes anterior. UNA llamada trae todos los meses: usala para "
                "comparar meses, ver la tendencia, o saber cuánto se gastó en un mes "
                "pasado. Para el detalle por recurso de UN ciclo usá bss_cycle_breakdown."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "months": {
                        "type": "integer",
                        "description": "Cuántos ciclos hacia atrás, contando el corriente. "
                                       "Default 6, máximo 24.",
                    },
                },
                "required": [],
            },
        },
    }, {
        "type": "function",
        "function": {
            "name": FINOPS_DIARIO,
            "description": (
                "Gasto de la cuenta día por día en un rango de fechas (BSS), con el "
                "total y el desglose por servicio de cada día, el día más caro y el "
                "promedio diario. Usala para 'cuánto gasté ayer / esta semana / "
                "los últimos N días', para ver si el gasto diario subió o bajó, o "
                "para ubicar en qué día se disparó. Para totales por mes usá "
                "finops_historial."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Cuántos días hacia atrás contando hoy. Default 30, "
                                       "máximo 90. Se ignora si pasás start_date.",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Primer día del rango, YYYY-MM-DD.",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "Último día del rango, YYYY-MM-DD. Default hoy.",
                    },
                },
                "required": [],
            },
        },
    }, {
        "type": "function",
        "function": {
            "name": FINOPS_COMPARAR,
            "description": (
                "Explica POR QUÉ cambió el gasto entre dos ciclos (BSS): total de cada "
                "uno, el delta, qué servicios subieron o bajaron y cuánto, y a nivel "
                "recurso qué apareció nuevo, qué desapareció y qué cambió de precio, "
                "ordenado por impacto. Usala para 'por qué subió / bajó', 'qué cambió "
                "respecto al mes pasado', 'de dónde sale la diferencia'. Para la "
                "serie completa de meses usá finops_historial."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "cycle": {
                        "type": "string",
                        "description": "Ciclo a explicar, YYYY-MM. Default el corriente.",
                    },
                    "previous_cycle": {
                        "type": "string",
                        "description": "Ciclo contra el que se compara, YYYY-MM. Default "
                                       "el mes anterior a `cycle`.",
                    },
                },
                "required": [],
            },
        },
    }, {
        "type": "function",
        "function": {
            "name": FINOPS_TOP_RECURSOS,
            "description": (
                "Los recursos más caros de un ciclo (BSS): nombre, servicio, región, "
                "monto, horas facturadas, precio unitario y qué porcentaje del total "
                "se lleva cada uno; marca los que ya fueron dados de baja. Usala para "
                "'qué recurso me cuesta más', 'cuáles son los 10 que más gastan', "
                "'cuál es el ECS más caro'. Para el total por servicio sin bajar a "
                "recurso alcanza con bss_cycle_breakdown."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "cycle": {
                        "type": "string",
                        "description": "Ciclo YYYY-MM. Default el corriente.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Cuántos recursos devolver. Default 10, máximo 50.",
                    },
                    "service": {
                        "type": "string",
                        "description": "Filtrar por servicio (ECS, EVS, RDS, ELB, NAT, "
                                       "OBS…). Sin esto, todos.",
                    },
                },
                "required": [],
            },
        },
    }]


def es_local(nombre: str) -> bool:
    return nombre in (COTIZAR_ECS, COTIZAR_INFRA, COTIZAR_FACTURA, ESTIMAR_COSTO_PLAN,
                      FINOPS_HISTORIAL, FINOPS_DIARIO, FINOPS_COMPARAR, FINOPS_TOP_RECURSOS)


async def ejecutar(nombre: str, args: dict, on_artifact=None) -> dict:
    """Ejecuta una tool local. Misma forma de retorno que `mcp_client.call_tool`.

    `on_artifact` recibe el Excel cuando la cotización queda guardada. El chat lo
    usa para mostrar el botón de descarga sin depender de que el modelo copie
    bien la URL en su respuesta.
    """
    try:
        if nombre == COTIZAR_ECS:
            return await _ejecutar_ecs(args, on_artifact)
        if nombre == COTIZAR_INFRA:
            return await _ejecutar_infra(args, on_artifact)
        if nombre == COTIZAR_FACTURA:
            return await _ejecutar_factura(args, on_artifact)
        if nombre == ESTIMAR_COSTO_PLAN:
            return await _ejecutar_estimar_plan()
        if nombre == FINOPS_HISTORIAL:
            return await _ejecutar_finops_historial(args)
        if nombre == FINOPS_DIARIO:
            return await _ejecutar_finops_diario(args)
        if nombre == FINOPS_COMPARAR:
            return await _ejecutar_finops_comparar(args)
        if nombre == FINOPS_TOP_RECURSOS:
            return await _ejecutar_finops_top_recursos(args)
    except RegionInvalida as e:
        # Se corta ANTES de resolver flavors o llamar a BSS: una región
        # inventada (`sa-east-1` es de AWS) terminaba en un 400 críptico de BSS
        # o, peor, en una cotización contra otra región. El mensaje trae la
        # sugerencia para que el modelo reintente con la correcta.
        return {"ok": False, "error": str(e), "regiones_sugeridas": e.sugerencias}
    return {"ok": False, "error": f"tool local desconocida: {nombre}"}


async def _ejecutar_estimar_plan() -> dict:
    """Δ costo mensual del Terraform de ESTA conversación (plan + cotizador).

    No recibe argumentos: la conversación viene del contexto del request. Un
    modelo que pudiera pasar un id ajeno estimaría —y planificaría— sobre el
    work dir de otro usuario.
    """
    from .. import cost_estimate

    cid = user_ctx.get_conversation_id()
    if cid is None:
        return {"ok": False, "error": "no hay conversación en contexto para estimar"}
    return await cost_estimate.estimar_conversacion(cid)


async def _ejecutar_finops_historial(args: dict) -> dict:
    """Serie mensual de gasto con desglose por servicio y delta contra el mes
    anterior.

    Sin esto, "compará los últimos 6 meses" eran 6 llamadas en serie a
    bss_cycle_breakdown con un presupuesto de 8 pasos, y una sola tardó 78 s
    en producción. `billing_history` ya pide los ciclos en paralelo y cachea
    en disco los cerrados; acá sólo se le da la forma que el modelo necesita.
    """
    import asyncio

    from .. import obs_billing
    from ..obs_client import ObsError

    try:
        meses = int(args.get("months") or 6)
    except (TypeError, ValueError):
        return {"ok": False, "error": "months tiene que ser un entero"}
    try:
        hist = await asyncio.to_thread(obs_billing.billing_history, meses)
    except ObsError as e:
        return {"ok": False, "error": str(e)}

    ciclos = []
    anterior: float | None = None
    for s in hist.get("series", []):
        total = s.get("total")
        fila: dict[str, Any] = {"cycle": s["cycle"], "total": total}
        if total is None:
            fila["note"] = "sin datos en BSS para este ciclo"
        else:
            fila["by_service"] = [
                {"service": sv.get("label") or sv.get("service_type"), "amount": sv.get("amount")}
                for sv in s.get("by_service", [])
            ]
            if anterior is not None:
                fila["delta_vs_previous"] = round(total - anterior, 2)
        if total is not None:
            anterior = total
        ciclos.append(fila)
    pico = hist.get("peak") or {}
    return {"ok": True, "result": {
        "cycles": ciclos,
        "total": hist.get("total"),
        "peak": {"cycle": pico.get("cycle"), "total": pico.get("total")} if pico else None,
        "currency": "USD",
    }}


_MAX_DIAS_DIARIO = 90


async def _ejecutar_finops_diario(args: dict) -> dict:
    """Gasto día por día en un rango, con el desglose por servicio de cada día.

    `finops_historial` responde por mes; "cuánto gasté ayer" o "en qué día se
    disparó" no tenían tool y el modelo contestaba con el total del ciclo o,
    peor, con una cifra propia. `bss_daily_breakdown` ya arma la serie diaria
    para el dashboard; acá se le pone el rango que pidió el modelo y se le
    suma lo que necesita para contestar sin hacer cuentas: pico y promedio.
    """
    import asyncio
    import datetime as dt

    from .. import obs_billing
    from ..obs_client import ObsError

    def _fecha(valor: Any, campo: str) -> dt.date | None:
        if not valor:
            return None
        try:
            return dt.date.fromisoformat(str(valor))
        except ValueError:
            raise ValueError(f"{campo} tiene que ser YYYY-MM-DD") from None

    hoy = dt.datetime.now(dt.UTC).date()
    try:
        desde = _fecha(args.get("start_date"), "start_date")
        hasta = _fecha(args.get("end_date"), "end_date") or hoy
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if desde is None:
        try:
            dias = int(args.get("days") if args.get("days") is not None else 30)
        except (TypeError, ValueError):
            return {"ok": False, "error": "days tiene que ser un entero"}
        if dias < 1:
            return {"ok": False, "error": "days tiene que ser al menos 1"}
        desde = hasta - dt.timedelta(days=min(dias, _MAX_DIAS_DIARIO) - 1)
    if desde > hasta:
        return {"ok": False, "error": "start_date es posterior a end_date"}
    if (hasta - desde).days >= _MAX_DIAS_DIARIO:
        # BSS trae fee records de a página y el modelo no necesita un trimestre
        # día por día: para eso está finops_historial.
        return {"ok": False, "error": f"el rango no puede superar {_MAX_DIAS_DIARIO} días; "
                                      "para más tiempo usá finops_historial"}

    try:
        data = await asyncio.to_thread(
            obs_billing.bss_daily_breakdown, desde.isoformat(), hasta.isoformat(),
        )
    except ObsError as e:
        return {"ok": False, "error": str(e)}
    if not data.get("available"):
        return {"ok": False, "error": data.get("error") or "BSS no disponible"}

    dias_serie = [
        {"date": d["date"], "total": d["total"], "by_service": d.get("by_service", {})}
        for d in data.get("days", [])
    ]
    con_gasto = [d for d in dias_serie if d["total"]]
    pico = max(con_gasto, key=lambda d: d["total"]) if con_gasto else None
    total_dias = round(sum(d["total"] for d in dias_serie), 2)
    return {"ok": True, "result": {
        "start_date": desde.isoformat(),
        "end_date": hasta.isoformat(),
        "days": dias_serie,
        "total": total_dias,
        "days_with_spend": len(con_gasto),
        "avg_per_day": round(total_dias / len(con_gasto), 2) if con_gasto else 0.0,
        "peak_day": {"date": pico["date"], "total": pico["total"]} if pico else None,
        "by_service": [
            {"service": sv.get("label") or sv.get("service_type"), "amount": sv.get("amount")}
            for sv in data.get("by_service", [])
        ],
        "currency": "USD",
        **({"note": "sin serie diaria de BSS para este rango"} if not dias_serie else {}),
    }}


def _ciclo_o_error(valor: Any, campo: str, default: str) -> tuple[str | None, str | None]:
    """YYYY-MM validado por `obs_billing._parse_cycle`. Devuelve (ciclo, error)."""
    from .. import obs_billing

    if not valor:
        return default, None
    try:
        return obs_billing._parse_cycle(str(valor)).strftime("%Y-%m"), None
    except ValueError:
        return None, f"{campo} tiene que ser YYYY-MM"


def _ciclo_anterior(ciclo: str) -> str:
    y, m = (int(x) for x in ciclo.split("-"))
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


async def _breakdown_o_error(ciclo: str) -> tuple[dict | None, str | None]:
    """`bss_cycle_breakdown` en un thread. Devuelve (breakdown, error): un
    ObsError o BSS no disponible son error, no excepción, para que el modelo
    lo diga en vez de cortar el turno."""
    import asyncio

    from .. import obs_billing
    from ..obs_client import ObsError

    try:
        bd = await asyncio.to_thread(obs_billing.bss_cycle_breakdown, ciclo)
    except ObsError as e:
        return None, str(e)
    if not bd.get("available"):
        return None, f"BSS no tiene datos para {ciclo}"
    return bd, None


def _recursos_planos(bd: dict) -> list[dict]:
    """Los recursos de todos los servicios en una sola lista, cada uno con su
    servicio. `bss_cycle_breakdown` los agrupa por servicio porque así los
    pinta el dashboard; al modelo le sirve la lista chata."""
    out = []
    for sv in bd.get("by_service", []):
        etiqueta = sv.get("label") or sv.get("service_type")
        for r in sv.get("resources", []):
            out.append({
                "id": r.get("id"),
                "name": r.get("name") or r.get("id"),
                "service": etiqueta,
                "resource_type": r.get("resource_type"),
                "region": r.get("region"),
                "amount": r.get("amount") or 0.0,
                "hours": r.get("hours"),
                "unit_price": r.get("unit_price"),
                "deleted": r.get("deleted"),
            })
    return out


_TOP_CAMBIOS = 10


async def _ejecutar_finops_comparar(args: dict) -> dict:
    """Delta entre dos ciclos, por servicio y por recurso.

    Con `finops_historial` el modelo ve que agosto salió más caro que julio,
    pero para decir POR QUÉ tenía que pedir los dos breakdowns y restar
    recurso por recurso — y restando 200 líneas se equivoca. Acá la resta la
    hace el código: qué servicio explica el delta, qué recurso es nuevo, cuál
    desapareció, cuál cambió de monto. Ordenado por impacto y recortado: el
    modelo necesita los diez que importan, no el diff completo.
    """
    import asyncio
    import datetime as dt

    hoy = dt.datetime.now(dt.UTC).strftime("%Y-%m")
    ciclo, err = _ciclo_o_error(args.get("cycle"), "cycle", hoy)
    if err:
        return {"ok": False, "error": err}
    anterior, err = _ciclo_o_error(args.get("previous_cycle"), "previous_cycle",
                                   _ciclo_anterior(ciclo))
    if err:
        return {"ok": False, "error": err}
    if anterior == ciclo:
        return {"ok": False, "error": "previous_cycle tiene que ser distinto de cycle"}

    (bd_act, err_act), (bd_ant, err_ant) = await asyncio.gather(
        _breakdown_o_error(ciclo), _breakdown_o_error(anterior),
    )
    if err_act or err_ant:
        return {"ok": False, "error": err_act or err_ant}

    def _por_servicio(bd: dict) -> dict[str, float]:
        return {(sv.get("label") or sv.get("service_type")): sv.get("amount") or 0.0
                for sv in bd.get("by_service", [])}

    svc_act, svc_ant = _por_servicio(bd_act), _por_servicio(bd_ant)
    servicios = []
    for nombre in set(svc_act) | set(svc_ant):
        a, b = svc_act.get(nombre, 0.0), svc_ant.get(nombre, 0.0)
        servicios.append({"service": nombre, "amount": round(a, 2),
                          "previous_amount": round(b, 2), "delta": round(a - b, 2)})
    servicios.sort(key=lambda x: abs(x["delta"]), reverse=True)

    # Por recurso: la clave es el id de BSS. Un recurso sin id (pasa con
    # algunos cargos por tráfico) no se puede aparear entre ciclos y queda
    # afuera del detalle; su monto igual está en el delta por servicio.
    act = {r["id"]: r for r in _recursos_planos(bd_act) if r["id"]}
    ant = {r["id"]: r for r in _recursos_planos(bd_ant) if r["id"]}

    def _fila(r: dict) -> dict:
        return {k: r[k] for k in ("name", "service", "region", "amount")}

    nuevos = sorted((_fila(r) for i, r in act.items() if i not in ant),
                    key=lambda x: x["amount"], reverse=True)
    idos = sorted((_fila(r) for i, r in ant.items() if i not in act),
                  key=lambda x: x["amount"], reverse=True)
    cambiados = []
    for i, r in act.items():
        if i in ant:
            delta = round(r["amount"] - ant[i]["amount"], 2)
            if delta:
                cambiados.append({**_fila(r), "previous_amount": ant[i]["amount"], "delta": delta})
    cambiados.sort(key=lambda x: abs(x["delta"]), reverse=True)

    total_act, total_ant = bd_act.get("total") or 0.0, bd_ant.get("total") or 0.0
    delta = round(total_act - total_ant, 2)
    return {"ok": True, "result": {
        "cycle": ciclo,
        "previous_cycle": anterior,
        "total": total_act,
        "previous_total": total_ant,
        "delta": delta,
        "delta_pct": round(delta / total_ant * 100, 1) if total_ant else None,
        "by_service": servicios,
        "resources": {
            "new": nuevos[:_TOP_CAMBIOS],
            "gone": idos[:_TOP_CAMBIOS],
            "changed": cambiados[:_TOP_CAMBIOS],
            "new_count": len(nuevos),
            "gone_count": len(idos),
            "changed_count": len(cambiados),
        },
        "currency": "USD",
    }}


_MAX_TOP_RECURSOS = 50


async def _ejecutar_finops_top_recursos(args: dict) -> dict:
    """Ranking de recursos por monto en un ciclo.

    `bss_cycle_breakdown` ya trae los recursos, pero agrupados por servicio y
    completos: para "cuál es el ECS más caro" el modelo recibía 200 recursos
    en 12 grupos y tenía que ordenarlos él. Acá vienen chatos, ordenados,
    recortados y con su porcentaje del total ya calculado.
    """
    import datetime as dt

    hoy = dt.datetime.now(dt.UTC).strftime("%Y-%m")
    ciclo, err = _ciclo_o_error(args.get("cycle"), "cycle", hoy)
    if err:
        return {"ok": False, "error": err}
    try:
        # `or 10` convertiría un 0 explícito en el default; 0 tiene que rebotar.
        limite = int(args.get("limit") if args.get("limit") is not None else 10)
    except (TypeError, ValueError):
        return {"ok": False, "error": "limit tiene que ser un entero"}
    if limite < 1:
        return {"ok": False, "error": "limit tiene que ser al menos 1"}
    limite = min(limite, _MAX_TOP_RECURSOS)

    bd, err = await _breakdown_o_error(ciclo)
    if err:
        return {"ok": False, "error": err}

    recursos = _recursos_planos(bd)
    filtro = str(args.get("service") or "").strip().lower()
    if filtro:
        # Se acepta la etiqueta ("ECS") o el service_type de BSS
        # ("hws.service.type.ec2"): el modelo usa cualquiera de las dos.
        tipos = {(sv.get("label") or "").lower(): (sv.get("service_type") or "").lower()
                 for sv in bd.get("by_service", [])}
        recursos = [r for r in recursos
                    if (r["service"] or "").lower() == filtro
                    or tipos.get((r["service"] or "").lower()) == filtro]
        if not recursos:
            return {"ok": False, "error": f"no hay recursos de '{args.get('service')}' en {ciclo}; "
                                          f"servicios con gasto: {', '.join(sorted(tipos)) or 'ninguno'}"}

    total = bd.get("total") or 0.0
    recursos.sort(key=lambda r: r["amount"], reverse=True)
    top = recursos[:limite]
    for r in top:
        r["share_pct"] = round(r["amount"] / total * 100, 1) if total else None
    top_total = round(sum(r["amount"] for r in top), 2)
    return {"ok": True, "result": {
        "cycle": ciclo,
        "total": total,
        "resource_count": len(recursos),
        "top": top,
        "top_total": top_total,
        "top_share_pct": round(top_total / total * 100, 1) if total else None,
        "currency": "USD",
        **({"service": args.get("service")} if filtro else {}),
    }}


async def _ejecutar_ecs(args: dict, on_artifact=None) -> dict:
    import asyncio
    args = {**args, "region": _region(args)}
    try:
        flavor, notas_flavor = await asyncio.to_thread(_resolver_flavor, args)
    except FlavorError as e:
        return {"ok": False, "error": str(e)}
    try:
        req = _a_request(args, flavor)
    except QuoteError as e:
        # Un pedido mal armado es información para el modelo, no una falla: con
        # el motivo puede volver a pedir el dato que falta y reintentar.
        return {"ok": False, "error": str(e)}
    except (TypeError, ValueError) as e:
        return {"ok": False, "error": f"argumentos inválidos: {e}"}

    try:
        result = await asyncio.to_thread(quote_ecs, req, None, True)
    except QuoteError as e:
        return {"ok": False, "error": str(e)}
    if notas_flavor:
        # Lo que el resolver decidió queda en la cotización (snapshot y Excel),
        # no sólo en la respuesta al modelo.
        anotar_flavor(result, notas_flavor)
    salida = _a_dict(result)
    if notas_flavor:
        # Que el modelo pueda decir POR QUE eligio ese flavor y que descarto:
        # "el mas barato" sin mostrar contra que compitio no se puede defender.
        salida["flavor_elegido"] = notas_flavor

    nombre_cot = str(args.get("name") or "").strip() or f"ECS {req.flavor} x{req.qty}"
    _publicar(salida, nombre_cot, req.region, args, result, on_artifact)
    return {"ok": True, "result": salida}


async def _ejecutar_infra(args: dict, on_artifact=None) -> dict:
    """Cotiza el inventario completo: N servidores, un total, un Excel."""
    import asyncio
    items = args.get("items") or []
    if not isinstance(items, list):
        return {"ok": False, "error": "`items` tiene que ser una lista de servidores"}
    region = _region(args)
    try:
        flota = await asyncio.to_thread(
            quote_fleet.quote_fleet, items, region,
            args.get("billing_mode") or "on_demand", args.get("period_type"),
            int(args.get("period_num") or 1), None, True,
        )
    except (QuoteError, FlavorError) as e:
        return {"ok": False, "error": str(e)}
    except (TypeError, ValueError, KeyError) as e:
        return {"ok": False, "error": f"argumentos inválidos: {e}"}

    servidores = [{
        "nombre": it.name,
        "flavor": it.req.flavor,
        "cantidad": it.req.qty,
        "vcpu_ram": _specs_de(it),
        "subtotales_por_moneda": it.totals,
        **({"como_se_eligio_el_flavor": it.flavor_choice} if it.flavor_choice else {}),
    } for it in flota.items]
    detalle, resto = _compactar_servidores(servidores)

    salida = {
        "servidores": detalle,
        "servidores_cotizados": len(servidores),
        "totales_por_moneda": flota.result.totals,
        "modo": flota.result.billing_mode,
        "fuente": flota.result.source,
        "avisos": _compactar_avisos(flota.result.warnings),
    }
    if resto is not None:
        # El total es de TODOS los servidores, no de los que se listan. Sin
        # este bloque el modelo lee 25 servidores y un total que no cierra
        # con ellos, y sale a explicar la diferencia inventando.
        salida["resto_de_servidores"] = resto
    if flota.errores:
        # Los que no se pudieron cotizar van aparte y con el motivo: si quedaran
        # sólo en los avisos el modelo los pasa por alto y el usuario cree que
        # el total cubre su inventario entero.
        salida["no_cotizados"] = [{"nombre": n, "motivo": m} for n, m in flota.errores]

    nombre_cot = str(args.get("name") or "").strip() or "Infra quote"
    _publicar(salida, nombre_cot, region, args, flota.result, on_artifact)
    return {"ok": True, "result": salida}


async def _ejecutar_factura(args: dict, on_artifact=None) -> dict:
    """Cotiza items de un bill de cualquier nube: cotiza, arma Excel."""
    import asyncio
    raw_items = args.get("items") or []
    if not raw_items:
        return {"ok": False, "error": "items está vacío — identificá los items del bill y pasalos como lista"}
    region = _region(args)

    # Convertir los items del JSON a BillItems del cotizador.
    # Cada item se construye en try/except: un item con datos inválidos
    # (p. ej. size="abc") no debe tirar todo el cotizador — se devuelve
    # un error claro indicando qué item falló.
    items = []
    for idx, it in enumerate(raw_items):
        try:
            items.append(cloud_bill.BillItem(
                kind=str(it.get("kind") or "passthrough"),
                label=str(it.get("label") or ""),
                spec=str(it.get("spec") or ""),
                qty=int(it.get("qty") or 1),
                size=float(it["size"]) if it.get("size") is not None else None,
                source_cost=float(it.get("source_cost") or 0.0),
                os_type=str(it.get("os_type") or "linux"),
                note=str(it.get("note") or ""),
                vcpus=int(it["vcpus"]) if it.get("vcpus") is not None else None,
                ram_gb=float(it["ram_gb"]) if it.get("ram_gb") is not None else None,
                is_passthrough=(it.get("kind") == "passthrough"),
                source_ref=str(it.get("source_ref") or ""),
                arch=str(it.get("arch") or ""),
                has_system_disk=bool(it.get("has_system_disk", True)),
                engine=str(it.get("engine") or ""),
                edition=str(it.get("edition") or ""),
                ha=bool(it.get("ha", False)),
                license=str(it.get("license") or ""),
                gpu=bool(it.get("gpu", False)),
            ))
        except (TypeError, ValueError, KeyError) as e:
            return {
                "ok": False,
                "error": f"item #{idx + 1} inválido: {e}. "
                         f"Revisá kind, qty, size, source_cost, vcpus, ram_gb.",
            }

    # El resolver de flavors llama a la API de ECS (síncrono).
    # Pasa source_burstable para que el resolver sepa si el origen es burstable
    # (t3/t4g/flex) y cotice el burstable en vez de un upgrade encubierto a vCPU
    # dedicada. Sin este flag, _build_ecs llama con source_burstable=... y
    # _resolve revienta con TypeError → ECS cae a passthrough sin precio.
    def _resolve(region, vcpus, ram_gb, os_type, **kwargs):
        return flavor_resolver.resolve(
            region=region, vcpus=vcpus, ram_gb=ram_gb, os_type=os_type,
            **kwargs,
        )
    # `gpu` viaja por **kwargs igual que `source_burstable`. Queda anotado
    # porque es el segundo flag que pasa por acá y la firma no lo muestra.

    try:
        result = await asyncio.to_thread(
            cloud_bill.quote_items, items, region,
            None, True, _resolve,
        )
    except QuoteError as e:
        return {"ok": False, "error": str(e)}
    except (TypeError, ValueError, KeyError) as e:
        return {"ok": False, "error": f"argumentos inválidos: {e}"}

    summary = cloud_bill.bill_summary(items)

    # Validación: comparar el total de origen con el total cotizado.
    # Si el cotizado es mucho menor, faltan items — avisarle al agente.
    source_total = sum(i.source_cost for i in items)
    priced_total = sum(v for v in result.totals.values() if isinstance(v, (int, float)))
    if source_total > 0 and priced_total > 0:
        ratio = priced_total / source_total
        if ratio < 0.5:
            result.warnings.append(
                f"ATENCIÓN: el total cotizado ({priced_total:.2f}) es "
                f"{int((1 - ratio) * 100)}% menor que el total de origen "
                f"({source_total:.2f}). Faltan items — pasá TODOS los "
                f"items, incluyendo passthrough con source_cost."
            )

    salida = {
        **_compactar_lineas_factura(result.lines),
        "totales_por_moneda": result.totals,
        "total_cotizado_usd": round(sum(v for v in result.quoted_totals.values() if isinstance(v, (int, float))), 2),
        "total_passthrough_usd": round(sum(v for v in result.passthrough_totals.values() if isinstance(v, (int, float))), 2),
        "total_no_cubierto_usd": round(sum(v for v in result.not_covered_totals.values() if isinstance(v, (int, float))), 2),
        "total_origen_usd": round(source_total, 2),
        "coverage_pct": result.coverage_pct,
        "fuente": result.source,
        "fuentes_precio": sorted({ln.source for ln in result.lines if ln.source}),
        "avisos": result.warnings,
        "resumen_bill": summary,
    }

    source_cloud = str(args.get("source_cloud") or "").strip()
    default_name = f"Migración {source_cloud.upper()} Bill" if source_cloud else "Cloud bill quote"
    nombre_cot = str(args.get("name") or "").strip() or default_name
    _publicar(salida, nombre_cot, region, args, result, on_artifact)
    return {"ok": True, "result": salida}


# Cuántas líneas del bill van completas al modelo. Un bill real de AWS trae
# 100-200 items; a ~150 tokens por línea eso son 30k tokens que se quemaban en
# CADA turno posterior (el resultado de la tool queda en el historial). Con las
# 25 más caras el modelo tiene el 90% del importe para redactar; el detalle
# completo está en el Excel, que es lo que el usuario abre.
_TOP_LINEAS_FACTURA = 25
# Y cuántas líneas sin precio se listan con motivo (el resto va agregado).
_TOP_SIN_PRECIO = 15


def _linea_compacta(ln) -> dict:
    """Una línea sin campos vacíos: `None`/"" no le dicen nada al modelo y
    pesan igual que un dato."""
    d = {
        "servicio": ln.kind, "detalle": ln.label, "spec": ln.spec,
        "cantidad": ln.qty, "tamaño": ln.size,
        "subtotal_mensual": ln.amount, "moneda": ln.currency,
        "fuente": ln.source, "status": ln.status,
        "costo_origen": ln.source_cost, "nota": ln.note or ln.error or "",
    }
    return {k: v for k, v in d.items() if v not in (None, "", 0.0) or k == "costo_origen"}


def _compactar_lineas_factura(lines: list) -> dict:
    """Resume las líneas de una cotización de bill para el modelo.

    Devuelve las `_TOP_LINEAS_FACTURA` más pesadas (por importe cotizado o de
    origen, lo que sea mayor), el agregado de las que quedan afuera, un
    desglose por status y las líneas sin precio con su motivo. Con eso el
    modelo puede decir "cubrí X%, esto no se cotizó porque…" sin recorrer 150
    renglones.
    """
    def _peso(ln) -> float:
        return max(float(ln.amount or 0.0), float(ln.source_cost or 0.0))

    ordenadas = sorted(lines, key=_peso, reverse=True)
    top = ordenadas[:_TOP_LINEAS_FACTURA]
    resto = ordenadas[_TOP_LINEAS_FACTURA:]

    por_status: dict[str, dict] = {}
    for ln in lines:
        st = ln.status or "SIN_STATUS"
        acc = por_status.setdefault(st, {"lineas": 0, "subtotal_mensual": 0.0, "costo_origen": 0.0})
        acc["lineas"] += 1
        acc["subtotal_mensual"] = round(acc["subtotal_mensual"] + float(ln.amount or 0.0), 2)
        acc["costo_origen"] = round(acc["costo_origen"] + float(ln.source_cost or 0.0), 2)

    # Sin importe = sin precio, sea cual sea el status: una ECS que BSS no supo
    # cotizar cae a PASSTHROUGH con amount None y el usuario tiene que saberlo.
    sin_precio = [ln for ln in lines if ln.amount is None]
    out: dict = {
        "lines": [_linea_compacta(ln) for ln in top],
        "total_lineas": len(lines),
        "por_status": por_status,
    }
    if resto:
        out["lineas_omitidas"] = {
            "cantidad": len(resto),
            "subtotal_mensual": round(sum(float(ln.amount or 0.0) for ln in resto), 2),
            "costo_origen": round(sum(float(ln.source_cost or 0.0) for ln in resto), 2),
            "nota": (f"Se muestran las {len(top)} líneas más caras; las {len(resto)} "
                     "restantes están en el Excel y ya suman en los totales."),
        }
    if sin_precio:
        out["sin_precio"] = [
            {"detalle": ln.label or ln.spec, "motivo": ln.error or ln.note or ln.status}
            for ln in sin_precio[:_TOP_SIN_PRECIO]
        ]
        if len(sin_precio) > _TOP_SIN_PRECIO:
            out["sin_precio_omitidas"] = len(sin_precio) - _TOP_SIN_PRECIO
    return out


def _region(args: dict) -> str:
    """La región del pedido, o la de la cuenta conectada.

    El usuario que cotiza por chat casi nunca nombra la región —trabaja en una—
    y el modelo, obligado por el schema, inventaba una. Cotizar contra una región
    que no es la suya da otro precio y no se nota.
    """
    if args.get("region"):
        return region_validator.validar(str(args["region"]))
    from .. import credentials
    creds = credentials.resolve_creds()
    region = getattr(creds, "region", "") or ""
    if not region:
        # Sin cuenta conectada no hay región que suponer. El mensaje le dice al
        # modelo que es un dato que tiene que PEDIR, no adivinar.
        raise RegionInvalida(
            "", [], "No hay cuenta conectada de la que tomar la región: "
                    "preguntale al usuario en qué región cotizar (p. ej. "
                    "`la-south-2` para Santiago).",
        )
    return region


def _specs_de(it) -> str:
    e = (it.flavor_choice or {}).get("elegido") or {}
    return f"{e['vcpus']} vCPU, {e['ram_gb']} GB" if e else ""


# Cuántos servidores se le devuelven al modelo con detalle. Arriba de esto la
# respuesta se resume: un inventario de 220 máquinas son 220 objetos JSON que
# entran al contexto en CADA vuelta del chat, y con eso se agota el TPM del
# MaaS. El detalle completo no se pierde —va al Excel y a la cotización
# guardada—, pero el modelo no necesita tenerlo entero para responder.
_MAX_SERVIDORES_DETALLE = 25

# Cuántos avisos distintos se devuelven. Se deduplican con su conteo: en el
# inventario real eran ~370 avisos que resultaban ser 4 textos repetidos.
_MAX_AVISOS = 10


def _compactar_servidores(servidores: list[dict]) -> tuple[list[dict], dict | None]:
    """Recorta la lista de servidores si es muy larga. Devuelve (lista, resto).

    Se quedan los más caros, que son los que mueven el total y sobre los que se
    pregunta. El resto va agregado: cuántos son y cuánto suman, para que el
    total siga cerrando y el modelo no afirme que cotizó sólo 25.
    """
    if len(servidores) <= _MAX_SERVIDORES_DETALLE:
        return servidores, None

    def _costo(s: dict) -> float:
        return max((s.get("subtotales_por_moneda") or {}).values(), default=0.0)

    ordenados = sorted(servidores, key=_costo, reverse=True)
    detalle = ordenados[:_MAX_SERVIDORES_DETALLE]
    resto = ordenados[_MAX_SERVIDORES_DETALLE:]
    sumas: dict[str, float] = {}
    for s in resto:
        for moneda, monto in (s.get("subtotales_por_moneda") or {}).items():
            sumas[moneda] = round(sumas.get(moneda, 0.0) + monto, 2)
    return detalle, {
        "servidores": len(resto),
        "subtotales_por_moneda": sumas,
        "nota": ("los más caros van con detalle; estos están cotizados y "
                 "sumados en el total, y salen uno por uno en el Excel"),
    }


def _compactar_avisos(avisos: list[str]) -> list[dict | str]:
    """Deduplica los avisos y les pone el conteo. Corta en `_MAX_AVISOS`."""
    conteo: dict[str, int] = {}
    for a in avisos:
        conteo[a] = conteo.get(a, 0) + 1
    salida: list[dict | str] = []
    for texto, veces in list(conteo.items())[:_MAX_AVISOS]:
        salida.append(texto if veces == 1 else {"aviso": texto, "veces": veces})
    sobran = len(conteo) - len(salida)
    if sobran > 0:
        salida.append(f"(y {sobran} avisos más, todos en el Excel)")
    return salida


def _publicar(salida: dict, nombre: str, region: str, pedido: dict,
              result, on_artifact=None) -> None:
    """Guarda la cotización y le cuelga el link del Excel a la respuesta.

    Si no se puede guardar (sin usuario en contexto, o la DB falla) la cotización
    igual se devuelve: el número es lo que se pidió, el Excel es un extra. Lo que
    NO se hace es devolver una URL que no existe.
    """
    uid = user_ctx.get_user_id()
    if uid is None:
        return
    try:
        with SessionLocal() as db:
            qid = quote_store.guardar(db, uid, nombre, region, pedido, result,
                                      conversation_id=user_ctx.get_conversation_id())
    except Exception as e:  # noqa: BLE001 — el Excel es un extra, la cotización no
        logger.warning("no se pudo guardar la cotización del chat: %s", e)
        return
    url = quote_store.export_url(qid)
    salida["quote_id"] = qid
    salida["excel_url"] = url
    salida["excel_hint"] = (
        "Cotización guardada. Pasale este link al usuario para que baje el Excel."
    )
    if on_artifact is not None:
        try:
            # Misma forma que `quote_store.tarjeta`: el front dibuja la tarjeta
            # igual en vivo (este evento) y al recargar (MessageOut.quotes).
            on_artifact({"type": "quote_ready", "quote_id": qid, "url": url,
                         "name": nombre, "totals": result.totals,
                         "source": result.source})
        except Exception as e:  # noqa: BLE001
            logger.debug("on_artifact falló: %s", e)


def _resolver_flavor(args: dict) -> tuple[str | None, dict | None]:
    """Si vinieron vcpus/ram_gb en vez de flavor, elige el mas barato que cumpla."""
    if args.get("flavor"):
        return args["flavor"], None
    vcpus, ram = args.get("vcpus"), args.get("ram_gb")
    if not vcpus or not ram:
        raise FlavorError(
            "falta el flavor. Pasá `flavor` si el usuario nombró uno, o `vcpus` "
            "y `ram_gb` si habló de CPU y memoria."
        )
    r = flavor_resolver.resolve(
        region=args.get("region", ""), vcpus=int(vcpus), ram_gb=float(ram),
        os_type=args.get("os_type") or "linux",
    )
    if r.elegido is None or r.elegido.flavor is None:
        raise FlavorError("; ".join(r.notas) or "no se encontró un flavor que cumpla")
    # El criterio va escrito para que el modelo lo repita tal cual y no invente otro.
    return r.elegido.flavor.name, {
        **flavor_resolver.resumen(r),
        "criterio": "el más barato entre los de cómputo general que cumplen "
                    "los vCPU y la RAM pedidos",
    }


def _a_request(args: dict, flavor: str | None = None) -> EcsQuoteRequest:
    sd = args.get("system_disk") or {}
    # El tamaño tiene default y el tipo tambien: pedir "3 ECS de 4 vCPU" sin
    # hablar de disco es un pedido completo, no uno al que le falta un dato.
    return EcsQuoteRequest(
        region=args.get("region", ""),
        flavor=flavor or args.get("flavor", ""),
        system_disk=Disk(sd.get("type") or "",
                         int(sd.get("size_gb") or DEFAULT_SYSTEM_DISK_GB)),
        qty=int(args.get("qty") or 1),
        os_type=args.get("os_type") or "linux",
        data_disks=[Disk(d.get("type") or "", int(d.get("size_gb", 0)))
                    for d in (args.get("data_disks") or []) if d.get("size_gb")],
        eip_mbps=args.get("eip_mbps"),
        eip_type=args.get("eip_type") or "5_bgp",
        billing_mode=args.get("billing_mode") or "on_demand",
        period_type=args.get("period_type"),
        period_num=int(args.get("period_num") or 1),
    )


def _a_dict(result) -> dict:
    """Forma compacta para el modelo: lo que necesita para redactar la respuesta,
    sin los campos internos del dataclass."""
    return {
        "lines": [{
            "servicio": ln.kind, "detalle": ln.label, "spec": ln.spec,
            "cantidad": ln.qty, "tamaño": ln.size,
            "subtotal_mensual": ln.amount, "moneda": ln.currency,
            "fuente": ln.source, "sin_precio_porque": ln.error,
        } for ln in result.lines],
        "totales_por_moneda": result.totals,
        "modo": result.billing_mode,
        "fuente": result.source,
        "avisos": result.warnings,
    }
