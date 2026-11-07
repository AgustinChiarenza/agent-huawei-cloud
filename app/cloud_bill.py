"""Cotizador genérico de facturas de nube → Huawei Cloud.

El agente lee el bill de cualquier nube (AWS, Azure, GCP, Oracle, etc.),
identifica cada item, lo mapea a un producto de Huawei y lo pasa como
`BillItem` estructurado. Acá se cotiza: se resuelve el flavor de ECS, se
ratea en BSS, se arma el Excel.

El agente hace la interpretación —no regex hardcoded a un formato de nube—.
Si no sabe qué es algo, lo busca en internet. Lo que no tiene equivalente
directo en Huawei va como passthrough con el costo original y una nota.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .quote_pricing import (
    QuoteLine,
    QuoteResult,
    compute_totals,
    compute_totals_by_status,
    price_package,
)
from .quote_service import (
    DEFAULT_DISK_TYPE,
    DEFAULT_SYSTEM_DISK_GB,
    VOLUME_TYPES,
    Disk,
    QuoteError,
    build_lines,
    normalize_disk_type,
)

logger = logging.getLogger(__name__)


# Tipos de disco EVS. `quote_service.normalize_disk_type` ya traduce códigos,
# alias exactos ("high io") y tipos de EBS, pero lo que no reconoce lo devuelve
# en mayúsculas tal cual — y BSS no ratea "HIGH I/O (SSD)". Medido en
# producción: "40 GB high I/O" el modelo lo mandó como spec=SSD, que en Huawei
# es *Ultra-high I/O* (0.175 USD/GB/mes); el usuario quería General Purpose SSD
# (0.095) y la calculadora pública le daba 3.80, no 7.01. Acá se agrega una
# pasada por contenido ("ultra" antes que "high", porque "ultra-high" contiene
# a las dos) y el default GPSSD para lo que siga sin reconocerse.
_ALIAS_DISCO: list[tuple[str, str]] = [
    ("ultra", "SSD"),
    ("extreme", "ESSD"),
    ("general", "GPSSD"),
    ("high", "SAS"),
    ("common", "SATA"),
]


def normalizar_tipo_disco(spec: str | None) -> str:
    """Lleva lo que mandó el modelo a un código de EVS que BSS ratea.

    Código válido, alias o tipo de AWS → lo que diga quote_service. Un texto
    libre que nombre el tipo ("High I/O", "ultra-high", "general purpose ssd
    v1") → por contenido. Cualquier otra cosa → GPSSD, el criterio del usuario
    para todo lo que no se pida explícito.
    """
    codigo = normalize_disk_type(spec)
    if codigo in VOLUME_TYPES:
        return codigo
    bajo = (spec or "").lower()
    for alias, tipo in _ALIAS_DISCO:
        if alias in bajo:
            return tipo
    logger.info("evs: tipo de disco %r no reconocido — se cotiza %s", spec, DEFAULT_DISK_TYPE)
    return DEFAULT_DISK_TYPE


@dataclass
class BillItem:
    """Un item del bill identificado por el agente, listo para cotizar."""
    kind: str            # ecs, evs, nat, nat_data, eip, eip_bw, vpn, cce, obs_storage, obs_bw, rds, rds_storage, cbr, elb, elb_data, vpcep, vpcep_data, er, er_data, functiongraph, dataarts, dcs, dds, dms_kafka, dms_rabbitmq, sfs, waf, waf_dedicated, apig, modelarts, gaussdb, geminidb, css, dis, dli, lts, kms, mrs, drs, vpn_gateway, cdn, ga, workspace, eg, hss, sdrs, apm, cdm, cfw, servicestage, image_rec, cbs, ddm, vod, des, dws, dws_storage, rds_proxy, cse, nat_private, mas, ga_accelerator, dds_storage, gaussdb_storage, geminidb_storage, modelarts_storage, workspace_storage, evs_snapshot, passthrough
    label: str
    spec: str = ""
    qty: int = 1
    size: float | None = None
    source_cost: float = 0.0
    os_type: str = "linux"
    note: str = ""
    # Para ECS: vCPU y RAM para el resolver de flavors.
    vcpus: int | None = None
    ram_gb: float | None = None
    # Marca si el item ya tiene precio de origen y no hay que ratearlo en BSS.
    is_passthrough: bool = False
    # Reconciliación: referencia al renglón del bill y arquitectura de origen.
    source_ref: str = ""
    arch: str = ""
    # Bug 4: si la instancia tiene volúmenes EBS asociados en el bill, no hay
    # que agregar un system disk asumido — se estaría pagando el disco dos veces.
    has_system_disk: bool = True
    # Para RDS: motor (sqlserver/mysql/postgresql), edición de SQL Server
    # (web/standard/enterprise), primario+standby (Multi-AZ) y licencia
    # (included/byol). Con vcpus/ram_gb alcanza para elegir el flavor.
    engine: str = ""
    edition: str = ""
    ha: bool = False
    license: str = ""
    # Para ECS: la instancia de origen tiene GPU (g4dn, p3, g5, inf1…). Sin
    # esto el resolver sólo mira vCPU y RAM, así que una g4dn.xlarge (4 vCPU,
    # 16 GB, NVIDIA T4) se cotizaba como x0.4u.16g: USD 75.92/mes en lugar de
    # los USD 383.98 de la g6.xlarge.4, con la GPU desaparecida del total y sin
    # un aviso en ninguna parte.
    gpu: bool = False


# --- Conversión a QuoteLines ------------------------------------------------

def build_quote_lines(items: list[BillItem], region: str,
                      resolve_flavor=None) -> tuple[list[QuoteLine], list[QuoteLine], list[QuoteLine]]:
    """Convierte BillItems a QuoteLines.

    Devuelve (cotizables, passthrough, not_covered). Las cotizables van a BSS;
    las passthrough ya tienen el monto de origen puesto y no se ratean; las
    not_covered no tienen mapeo definido y llevan el costo de origen con status
    NOT_COVERED para que la reconciliación las cuente.

    `resolve_flavor` es opcional: la función del flavor_resolver. Si no se
    pasa o falla, el ECS cae a passthrough con el costo de origen.
    """
    cotizables: list[QuoteLine] = []
    passthrough: list[QuoteLine] = []
    not_covered: list[QuoteLine] = []

    grupos = _grupos_unicos(items)
    for item, grupo in zip(items, grupos, strict=True):
        if item.is_passthrough:
            _add_passthrough(passthrough, item, region)
            continue

        if item.kind == "ecs":
            _build_ecs(cotizables, passthrough, item, region, resolve_flavor, grupo)
        elif item.kind == "evs":
            cotizables.append(QuoteLine(
                kind="evs", spec=normalizar_tipo_disco(item.spec), region=region,
                qty=item.qty, size=int(item.size or 0),
                label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "nat":
            cotizables.append(QuoteLine(
                kind="nat",
                spec=_tier_spec(item.spec, _NAT_TIERS, "natgateway_small"),
                region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "nat_data":
            # El NAT de Huawei se cobra sólo por hora según el tamaño: el
            # urlPath `nat` de la calculadora tiene `natgateway` y `privatenat`
            # y ningún producto de tráfico. AWS sí cobra los GB procesados
            # ($0.045/GB), así que esta línea es un ahorro, no un costo: va en
            # $0 con la explicación, y antes pedía un spec `"nat"` inexistente
            # que la dejaba sin precio sin decir por qué.
            _add_sin_cargo(passthrough, item, region,
                           "Huawei NAT Gateway does not bill processed GB "
                           "(hourly fee only)")
        elif item.kind == "eip":
            cotizables.append(QuoteLine(
                kind="eip", spec="5_bgp", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "eip_bw":
            cotizables.append(QuoteLine(
                kind="eip_bw", spec="19_bgp", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "vpn":
            # VPN no tiene equivalente directo en Huawei Cloud que se ratee en
            # BSS — va como passthrough con el costo de origen. Antes se agregaba
            # una línea a `cotizables` con kind="passthrough", lo que la mandaba
            # a BSS (que no sabe ratearla) y quedaba como línea sin precio.
            passthrough.append(QuoteLine(
                kind="passthrough", spec="vpn", region=region,
                qty=item.qty, label=item.label, note=item.note or
                "VPN → Huawei Cloud VPN Gateway",
                amount=item.source_cost, currency="USD", source="cloud_bill",
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "cce":
            cotizables.append(QuoteLine(
                kind="cce",
                spec=_tier_spec(item.spec, _CCE_TIERS, "cce.s1.small",
                                _CCE_SPEC_COMPLETO),
                region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "obs_storage":
            cotizables.append(QuoteLine(
                kind="obs_storage", spec="STANDARD", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "obs_bw":
            # Egress de OBS (tráfico saliente a internet) — se cotiza por GB
            # transferido, NO por Mbps de ancho de banda. Es distinto de eip_bw
            # (que es la IP elástica con banda asignada). S3 egress → obs_bw.
            cotizables.append(QuoteLine(
                kind="obs_bw", spec="internet", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "rds":
            _build_rds(cotizables, item, region)
        elif item.kind == "rds_storage":
            # El spec defaultea a rds.storage.ssd (lo que hay en la DB). Antes
            # era "rds.storage" que no matcheaba ninguna key del catálogo y RDS
            # storage nunca se cotizaba. El volumen es por motor (MySQL/PG
            # pagan la mitad por GB que SQL Server) y con primario+standby se
            # paga doble: el catálogo lo tiene como `.ha`.
            from . import rds_resolver
            motor = item.engine or rds_resolver.motor_desde_texto(item.label)
            spec = item.spec or rds_resolver.storage_spec(motor, _es_ha(item))
            cotizables.append(QuoteLine(
                kind="rds_storage", spec=spec, region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "cbr":
            # CBR (Cloud Backup and Recovery) — precio por GB almacenado
            # (vault.backup.server.normal = $0.000069/h/GB, calculadora pública
            # 2026-09-14). Equivalente de AWS Backup.
            cotizables.append(QuoteLine(
                kind="cbr", spec=item.spec or "vault.backup.server.normal",
                region=region, size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "vpcep":
            # VPC Endpoint — BSS lo ratea (vpcep.basic = $0.014/h, verificado
            # 2026-09-14). El spec aparece con charge_mode=3 pero el rating
            # on-demand funciona.
            cotizables.append(QuoteLine(
                kind="vpcep", spec=item.spec or "vpcep.basic", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "elb":
            # ELB v2 shared load balancer — precio de la calculadora pública
            # (elbv2.basic.default = $0.053/h, 2026-09-14). BSS no lo ratea,
            # el cotizador hace fallback al catálogo local.
            cotizables.append(QuoteLine(
                kind="elb", spec=item.spec or "elbv2.basic.default", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "elb_data":
            # Tráfico/LCU del ELB — va como cotizable con tamaño (GB procesados).
            cotizables.append(QuoteLine(
                kind="elb_data", spec=item.spec or "elbv2.basic.default", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "er":
            # Enterprise Router attachment — precio de la calculadora pública
            # (er.vpc.attachment = $0.06/h, 2026-09-14).
            cotizables.append(QuoteLine(
                kind="er", spec=item.spec or "er.vpc.attachment", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "er_data":
            # Tráfico del ER — va como cotizable con tamaño (GB transferidos).
            cotizables.append(QuoteLine(
                kind="er_data", spec=item.spec or "er.vpc.attachment.traffic", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "functiongraph":
            # FunctionGraph — pricing por uso (per-invocation). El catálogo
            # local tiene hourly_price=0 porque el costo real depende de
            # invocaciones × tiempo de ejecución, no de horas de instancia.
            cotizables.append(QuoteLine(
                kind="functiongraph", spec=item.spec or "functionstage", region=region,
                qty=item.qty, label=item.label, note=item.note or
                "pricing por uso (per-invocation)",
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "dataarts":
            # DataArts Studio es un paquete gestionado con precio mensual fijo,
            # no un servicio on-demand horario. Paquetes de la calculadora
            # pública (2026-09-14): starter $428/mes, professional $786/mes,
            # enterprise $3144/mes + add-ons (scheduler, catalog, etc.).
            # Va como passthrough con nota del paquete starter.
            nota_pkg = "DataArts Studio: paquete gestionado — starter $428/mes, professional $786/mes (calculadora pública Huawei)"
            if item.note:
                item.note = f"{item.note} · {nota_pkg}"
            else:
                item.note = nota_pkg
            _add_passthrough(passthrough, item, region)
        elif item.kind == "vpcep_data":
            # VPCEP data (tráfico) — no se puede ratear, va como passthrough.
            _add_passthrough(passthrough, item, region)
        # --- Servicios adicionales de la calculadora pública (2026-09-14) ---
        # DCS Redis (ElastiCache de AWS) — instancia HA, precio horario.
        elif item.kind == "dcs":
            cotizables.append(QuoteLine(
                kind="dcs", spec=item.spec or "redis.ha.xu1.large.enthp.8",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DDS MongoDB (DocumentDB de AWS) — replica set, precio horario.
        elif item.kind == "dds":
            cotizables.append(QuoteLine(
                kind="dds", spec=item.spec or "dds.mongodb.s6.medium.4.repset",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DMS Kafka (MSK de AWS) — broker instance, precio horario.
        elif item.kind == "dms_kafka":
            cotizables.append(QuoteLine(
                kind="dms_kafka", spec=item.spec or "dms.platinum.c6.kafka",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DMS RabbitMQ (Amazon MQ de AWS) — broker instance, precio horario.
        elif item.kind == "dms_rabbitmq":
            cotizables.append(QuoteLine(
                kind="dms_rabbitmq", spec=item.spec or "dms.platinum.c6.rabbitmq",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # SFS Turbo (EFS de AWS) — precio por GB almacenado.
        elif item.kind == "sfs":
            cotizables.append(QuoteLine(
                kind="sfs", spec=item.spec or "sfs.turbo.standard",
                region=region, size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # WAF Cloud Mode professional — pricing compuesto (dominio + reglas + requests).
        # Precio efectivo: $0.2522/h (1 dominio + 1 regla + 1M requests).
        elif item.kind == "waf":
            cotizables.append(QuoteLine(
                kind="waf", spec=item.spec or "waf.cloud.professional",
                region=region, qty=item.qty, label=item.label, note=item.note or
                "Cloud Mode: dominio $182.50/mo + reglas $1.022/mo + requests $0.60/mo (1M)",
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # WAF Dedicated Instance — precio por instancia/hora ($0.790/h).
        elif item.kind == "waf_dedicated":
            cotizables.append(QuoteLine(
                kind="waf_dedicated", spec=item.spec or "waf.instance.professional",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # API Gateway — instancia professional, precio horario.
        elif item.kind == "apig":
            cotizables.append(QuoteLine(
                kind="apig", spec=item.spec or "PROFESSIONAL",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # ModelArts (SageMaker de AWS) — CPU notebook, precio horario.
        elif item.kind == "modelarts":
            cotizables.append(QuoteLine(
                kind="modelarts", spec=item.spec or "modelarts.vm.cpu.8u",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # GaussDB (Aurora de AWS) — instancia HA, precio horario.
        elif item.kind == "gaussdb":
            cotizables.append(QuoteLine(
                kind="gaussdb", spec=item.spec or "gaussdb.bs.c6.xlarge.x864.ha",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # GeminiDB (DynamoDB de AWS) — instancia, precio horario.
        elif item.kind == "geminidb":
            cotizables.append(QuoteLine(
                kind="geminidb", spec=item.spec or "geminidb.redis-geminifs.large.4",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Cloud Search (OpenSearch de AWS) — instancia, precio horario.
        elif item.kind == "css":
            cotizables.append(QuoteLine(
                kind="css", spec=item.spec or "ess.spec-4u8g.v2",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DIS (Kinesis de AWS) — partition, precio horario.
        elif item.kind == "dis":
            cotizables.append(QuoteLine(
                kind="dis", spec=item.spec or "dis.general.partition",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DLI (Athena de AWS) — precio por GB escaneado.
        elif item.kind == "dli":
            cotizables.append(QuoteLine(
                kind="dli", spec=item.spec or "uquery.scan",
                region=region, size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # LTS (CloudWatch Logs de AWS) — precio por GB ingerido.
        elif item.kind == "lts":
            cotizables.append(QuoteLine(
                kind="lts", spec=item.spec or "lts.log.storage",
                region=region, size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # KMS (Key Management Service) — key, precio horario.
        elif item.kind == "kms":
            cotizables.append(QuoteLine(
                kind="kms", spec=item.spec or "kms",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # MRS (EMR de AWS) — nodo de cluster, precio horario.
        elif item.kind == "mrs":
            cotizables.append(QuoteLine(
                kind="mrs", spec=item.spec or "c3.xlarge.4.linux.bigdata",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DRS (Database Migration Service de AWS) — instancia, precio horario.
        elif item.kind == "drs":
            cotizables.append(QuoteLine(
                kind="drs", spec=item.spec or "drs.mic.sync",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # VPN Gateway — gateway s1, precio horario.
        elif item.kind == "vpn_gateway":
            cotizables.append(QuoteLine(
                kind="vpn_gateway", spec=item.spec or "vpn.s1",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # --- Lote 2: servicios adicionales de la calculadora pública ---
        # CDN (CloudFront de AWS) — precio por GB transferido.
        elif item.kind == "cdn":
            cotizables.append(QuoteLine(
                kind="cdn", spec=item.spec or "OVERSEAS",
                region=region, size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Global Accelerator (AWS Global Accelerator) — precio por GB.
        elif item.kind == "ga":
            cotizables.append(QuoteLine(
                kind="ga", spec=item.spec or "traffic.ietomex1",
                region=region, size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Workspace (WorkSpaces de AWS) — escritorio VDI por hora.
        elif item.kind == "workspace":
            # El default era `workspace.high.p01`, que la calculadora clasifica
            # como `workspace.volume`: un spec de disco, no de escritorio, así
            # que la línea no podía cotizar. Los escritorios son
            # `workspace.x86.ultimate.*`; large2 es el más chico (2 vCPU/4 GB).
            cotizables.append(QuoteLine(
                kind="workspace", spec=item.spec or "workspace.x86.ultimate.large2",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # EventGrid (EventBridge de AWS) — precio por evento.
        elif item.kind == "eg":
            cotizables.append(QuoteLine(
                kind="eg", spec=item.spec or "eg.etl",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # HSS (Inspector de AWS) — precio por servidor/hora.
        elif item.kind == "hss":
            cotizables.append(QuoteLine(
                kind="hss", spec=item.spec or "hss.version.advanced",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # SDRS (Business Recovery) — precio por hora.
        elif item.kind == "sdrs":
            cotizables.append(QuoteLine(
                kind="sdrs", spec=item.spec or "sdrs_hdrs",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # APM (CloudWatch APM de AWS) — precio por instancia/hora.
        elif item.kind == "apm":
            cotizables.append(QuoteLine(
                kind="apm", spec=item.spec or "apm2.instance.normal",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # CDM (DMS de AWS) — precio por hora.
        elif item.kind == "cdm":
            cotizables.append(QuoteLine(
                kind="cdm", spec=item.spec or "cdm.offline",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # CFW (Cloud Firewall) — precio por hora.
        elif item.kind == "cfw":
            cotizables.append(QuoteLine(
                kind="cfw", spec=item.spec or "cfw.expack.trafficflow.professional",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # ServiceStage (Elastic Beanstalk de AWS) — precio por instancia/hora.
        elif item.kind == "servicestage":
            cotizables.append(QuoteLine(
                kind="servicestage", spec=item.spec or "servicestage.instance.basic",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Image Recognition (Rekognition de AWS) — precio por API call.
        elif item.kind == "image_rec":
            cotizables.append(QuoteLine(
                kind="image_rec", spec=item.spec or "image_recapture_detect",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # CBS (Lex de AWS) — precio por bot/hora.
        elif item.kind == "cbs":
            cotizables.append(QuoteLine(
                kind="cbs", spec=item.spec or "cbs.bot.basic",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DDM (Distributed DB Middleware) — precio por nodo/hora.
        elif item.kind == "ddm":
            cotizables.append(QuoteLine(
                kind="ddm", spec=item.spec or "ddm.kc1.2xlarge.2",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # VOD (MediaConvert de AWS) — precio por GB.
        elif item.kind == "vod":
            cotizables.append(QuoteLine(
                kind="vod", spec=item.spec or "vod.duration.original",
                region=region, size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # DES (DataSync de AWS) — precio por hora.
        elif item.kind == "des":
            cotizables.append(QuoteLine(
                kind="des", spec=item.spec or "des.disk",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # TaurusDB (Aurora MySQL de AWS) — instancia, precio horario.
        elif item.kind == "taurusdb":
            cotizables.append(QuoteLine(
                kind="taurusdb", spec=item.spec or "gaussdb.mysql.large.x86.4",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Volumen de TaurusDB — por GB. Va aparte de la instancia, igual que
        # el storage de RDS: en Aurora el almacenamiento también se factura
        # suelto y meterlo en la instancia esconde la mitad del costo.
        elif item.kind == "taurusdb_storage":
            cotizables.append(QuoteLine(
                kind="taurusdb_storage",
                spec=item.spec or "gaussdb.sr.evs.ultrahighio",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # RDS for MariaDB (RDS MariaDB de AWS) — instancia, precio horario.
        elif item.kind == "mariadb":
            cotizables.append(QuoteLine(
                kind="mariadb", spec=item.spec or "mariadb.x1.large.2.ha",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Volumen de MariaDB — por GB.
        elif item.kind == "mariadb_storage":
            cotizables.append(QuoteLine(
                kind="mariadb_storage",
                spec=item.spec or "mariadb.volume.cloudssd.ha",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Volumen de Cloud Search — por GB. El dato de un cluster de OpenSearch
        # vive en disco y no estaba cotizado: sólo salía la instancia.
        elif item.kind == "css_storage":
            cotizables.append(QuoteLine(
                kind="css_storage", spec=item.spec or "ess.volume.essd",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # --- Calculadora pública, lote 2 -------------------------------------
        # DWS (Redshift de AWS) — instancia + volumen.
        elif item.kind == "dws":
            cotizables.append(QuoteLine(
                kind="dws", spec=item.spec or "dwsx2.h.xlarge.4.c6",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "dws_storage":
            cotizables.append(QuoteLine(
                kind="dws_storage", spec=item.spec or "dws.volume.ultrahigh",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # RDS Proxy — se dimensiona por vCPU/RAM.
        elif item.kind == "rds_proxy":
            cotizables.append(QuoteLine(
                kind="rds_proxy", spec=item.spec or "rds.proxy.large.2",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # CSE (Cloud Service Engine) — por tamaño de motor.
        elif item.kind == "cse":
            cotizables.append(QuoteLine(
                kind="cse", spec=item.spec or "cse.s1.small",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # NAT privado — producto distinto del NAT público.
        elif item.kind == "nat_private":
            cotizables.append(QuoteLine(
                kind="nat_private", spec=item.spec or "privatenat_small",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # MAS (Multi-Active).
        elif item.kind == "mas":
            cotizables.append(QuoteLine(
                kind="mas", spec=item.spec or "dcg.platinum",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # La instancia del Global Accelerator. El tráfico va aparte, en `ga`.
        elif item.kind == "ga_accelerator":
            cotizables.append(QuoteLine(
                kind="ga_accelerator", spec=item.spec or "accelerator",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Volúmenes de servicios que ya cotizábamos sin su storage. Todos por
        # GB-hora, con el spec más chico de cada uno como default.
        elif item.kind == "dds_storage":
            cotizables.append(QuoteLine(
                kind="dds_storage",
                spec=item.spec or "dds.volume.ultrahigh.repset",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "gaussdb_storage":
            cotizables.append(QuoteLine(
                kind="gaussdb_storage",
                spec=item.spec or "gaussdb.volume.ultrahigh.1.co",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "geminidb_storage":
            cotizables.append(QuoteLine(
                kind="geminidb_storage",
                spec=item.spec or "geminidb.redis-geminifs.ultrahigh",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "modelarts_storage":
            cotizables.append(QuoteLine(
                kind="modelarts_storage",
                spec=item.spec or "modelarts.storage.evs.gpssd",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "workspace_storage":
            cotizables.append(QuoteLine(
                kind="workspace_storage",
                spec=item.spec or "workspace.volume.general-purpose-ssd",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Snapshot de EVS (snapshot de EBS) — por GB almacenado.
        elif item.kind == "evs_snapshot":
            cotizables.append(QuoteLine(
                kind="evs_snapshot", spec=item.spec or "standard",
                region=region, size=int(item.size or 0), label=item.label,
                note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        # Enterprise Switch — instancia, precio horario.
        elif item.kind == "esw":
            cotizables.append(QuoteLine(
                kind="esw", spec=item.spec or "l2cg.medium.ha",
                region=region, qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        else:
            # Sin mapeo definido: NOT_COVERED, no passthrough. Es distinto:
            # passthrough es "se copia el costo porque no hay equivalente
            # directo"; not_covered es "no se definió qué hacer con esto".
            _add_not_covered(not_covered, item, region)

    return cotizables, passthrough, not_covered


_NAT_TIERS = {"small": "natgateway_small", "middle": "natgateway_middle",
              "medium": "natgateway_middle", "large": "natgateway_large",
              "xlarge": "natgateway_xlarge"}

_CCE_TIERS = {"small": "cce.s1.small", "medium": "cce.s1.medium",
              "middle": "cce.s1.medium", "large": "cce.s1.large",
              "xlarge": "cce.s1.xlarge"}

# Un spec de CCE que ya viene completo se respeta tal cual. Sin esto, el match
# por substring de `_tier_spec` degrada silenciosamente la familia:
# `cce.s2.xlarge` contiene "xlarge" y salía cotizado como `cce.s1.xlarge`
# —$795.70 en vez de $2387.10, menos de un tercio del precio real. El dict de
# tiers sólo mapea la familia default (s1), porque del bill de AWS no sale la
# familia; pero si el spec la trae, manda el spec. El NAT no necesita esto: sus
# cuatro tiers son todo el catálogo y ya están en `_NAT_TIERS.values()`.
_CCE_SPEC_COMPLETO = re.compile(r"cce\.[a-z][0-9]\.[a-z0-9]+")


def _tier_spec(spec: str, tiers: dict[str, str], default: str,
               completo: re.Pattern[str] | None = None) -> str:
    """Resuelve el spec de un servicio que se vende por tamaño.

    Las dos ramas que usan esto mandaban un spec fijo —`"nat"` y `"cce"`— que
    no existe en ningún catálogo ni en BSS: la línea volvía sin precio y, en
    vivo, BSS contesta 400 "Can not find product". NAT Gateway y CCE aparecen
    en casi toda factura de AWS, así que eran dos agujeros grandes.

    Acepta lo que el agente manda de verdad: el código completo
    (`natgateway_middle`, `cce.s2.xlarge`), el tamaño suelto (`medium`), o algo
    que lo contenga ("NAT Gateway medium"). Si no reconoce nada, devuelve el
    tier más chico, que es el equivalente conservador: ni NAT Gateway ni EKS
    tienen tamaños en AWS, así que del bill de origen no sale cuál pedir.

    `completo` es el patrón del spec ya armado y se chequea **antes** del match
    por substring, que es lo único que mira el tamaño y se come la familia.

    Ojo con el NAT: el tamaño del medio se llama `middle`, no `medium`, y un
    LLM manda `medium` nueve de cada diez veces.
    """
    s = (spec or "").strip().lower()
    if s in tiers.values():
        return s
    if completo is not None and completo.fullmatch(s):
        return s
    if s in tiers:
        return tiers[s]
    # "NAT Gateway xlarge" → xlarge. Del más largo al más corto para que
    # `xlarge` no matchee como `large`.
    for nombre in sorted(tiers, key=len, reverse=True):
        if nombre in s:
            return tiers[nombre]
    return default


def _add_sin_cargo(out: list[QuoteLine], item: BillItem, region: str,
                   motivo: str) -> None:
    """Una línea que Huawei no cobra: entra en $0, no con el costo de origen.

    No es `_add_passthrough`, que copia el costo de la factura de origen: eso
    metería el cargo de AWS dentro del total de Huawei y lo haría ver más caro
    de lo que es. Tampoco es `_add_not_covered`, que se lee como un hueco de la
    cotización cuando en realidad es un ahorro. El `source_cost` se conserva
    para que la reconciliación muestre la diferencia.
    """
    out.append(QuoteLine(
        kind="passthrough", spec=item.spec or "n/a", region=region,
        qty=item.qty, size=int(item.size) if item.size is not None else None,
        label=item.label,
        amount=0.0, currency="USD", source="cloud_bill",
        note=(f"{item.note} — {motivo}" if item.note else motivo),
        source_cost=item.source_cost, source_ref=item.source_ref,
    ))


def _add_passthrough(out: list[QuoteLine], item: BillItem, region: str) -> None:
    """Una línea que no se puede ratear en BSS: lleva el costo de origen directo."""
    out.append(QuoteLine(
        kind="passthrough", spec=item.spec or "n/a", region=region,
        qty=item.qty, size=int(item.size) if item.size is not None else None,
        label=item.label,
        amount=item.source_cost, currency="USD", source="cloud_bill",
        note=item.note,
        source_cost=item.source_cost, source_ref=item.source_ref,
    ))


def _add_not_covered(out: list[QuoteLine], item: BillItem, region: str) -> None:
    """Una línea sin mapeo definido: NOT_COVERED, no passthrough.

    Sin mapeo es distinto de passthrough: passthrough es "hay equivalente pero
    no se cotiza" (VPN, CBR); not_covered es "no se definió qué hacer con esto".
    Lleva el costo de origen para que la reconciliación lo cuente.
    """
    out.append(QuoteLine(
        kind="passthrough", spec=item.spec or "n/a", region=region,
        qty=item.qty, size=int(item.size) if item.size is not None else None,
        label=item.label,
        amount=item.source_cost, currency="USD", source="cloud_bill",
        note=item.note or "no mapping defined — review manually",
        source_cost=item.source_cost, source_ref=item.source_ref,
    ))


def _es_burstable(spec: str) -> bool:
    """Clasifica si una instancia origen es burstable/flex por su family.

    t2, t3, t4g, *-flex → no dedicada. Reemplazar un t3 por vCPU dedicada no
    es equivalencia, es un upgrade encubierto que infla la cotización.
    """
    family = spec.split(".")[0].lower() if spec else ""
    if family in ("t2", "t3", "t4g", "t4", "t3a"):
        return True
    return "flex" in spec.lower()


# Familias de AWS con acelerador adosado. Se detecta por family y no por una
# lista de instancias completas: las familias se renuevan seguido y una lista de
# specs queda vieja en silencio, que es justo el modo de fallar que se está
# arreglando.
_FAMILIAS_GPU_AWS = frozenset((
    # GPU de inferencia y de entrenamiento.
    "g3", "g3s", "g4dn", "g4ad", "g5", "g5g", "g6", "g6e", "gr6",
    "p2", "p3", "p3dn", "p4d", "p4de", "p5", "p5e", "p5en",
    # Aceleradores propios de AWS. No son GPU NVIDIA, pero tampoco son cómputo
    # general: cotizarlos como x0 es el mismo error.
    "inf1", "inf2", "trn1", "trn1n", "trn2", "dl1", "dl2q", "f1", "f2", "vt1",
))

# Azure y GCP no nombran como AWS: no hay punto que separe la familia del
# tamaño. Azure usa `Standard_NC6s_v3` o `ND96asr_v4`, GCP usa `a2-highgpu-1g`.
# Partir por "." dejaba el nombre entero como "familia" y no matcheaba nada, así
# que un bill de Azure con GPU se cotizaba como cómputo general igual que antes.
_GPU_OTRAS_NUBES = re.compile(
    r'^(?:standard_)?(?:nc|nd|nv)\d'      # Azure NC / ND / NV
    r'|^(?:a2|a3|g2)-',                   # GCP a2 / a3 / g2
    re.IGNORECASE,
)


def _tiene_gpu(spec: str) -> bool:
    """Clasifica si una instancia origen trae GPU por su family.

    Una g4dn.xlarge y una m5.xlarge declaran los mismos 4 vCPU y 16 GB: sin
    mirar la family, el resolver las trata igual y la GPU se evapora del total.
    """
    if not spec:
        return False
    if spec.split(".")[0].lower() in _FAMILIAS_GPU_AWS:
        return True
    return bool(_GPU_OTRAS_NUBES.match(spec.strip()))


def _grupos_unicos(items: list[BillItem]) -> list[str]:
    """Nombre de grupo (servidor) para cada item, único aunque el label se
    repita. Dos filas del bill "EC2 t3.medium" son dos servidores: con el
    mismo `group` el Excel las fundía en un solo producto "ECS 1" con dos
    sub-líneas de ECS, y el lector veía un servidor donde hay dos."""
    repetidos = {it.label for i, it in enumerate(items)
                 if any(o.label == it.label for o in items[:i])}
    visto: dict[str, int] = {}
    out: list[str] = []
    for it in items:
        if it.label in repetidos:
            visto[it.label] = visto.get(it.label, 0) + 1
            out.append(f"{it.label} #{visto[it.label]}")
        else:
            out.append(it.label)
    return out


def _build_ecs(cotizables: list, passthrough: list, item: BillItem,
               region: str, resolve_flavor, grupo: str = "") -> None:
    """Resuelve el flavor de Huawei para un ECS y arma las líneas."""
    if resolve_flavor is None or item.vcpus is None or item.ram_gb is None:
        _add_passthrough(passthrough, item, region)
        return
    source_burstable = _es_burstable(item.spec)
    gpu = item.gpu or _tiene_gpu(item.spec)
    try:
        r = resolve_flavor(region=region, vcpus=item.vcpus,
                           ram_gb=item.ram_gb, os_type=item.os_type,
                           source_burstable=source_burstable,
                           gpu=gpu)
    except Exception as e:  # noqa: BLE001 — si el resolver falla, no tumbar todo.
        logger.warning("flavor resolver falló para %s: %s", item.spec, e)
        # Un pedido con GPU que no se pudo resolver va a passthrough con el
        # costo de origen y la nota. Antes caía acá sin distinguirse y la línea
        # quedaba como si la GPU estuviera cotizada.
        if gpu:
            item.note = (
                (item.note + " " if item.note else "")
                + f"No GPU flavor available in {region} — kept at source cost."
            ).strip()
        _add_passthrough(passthrough, item, region)
        return
    if r is None or r.elegido is None or r.elegido.flavor is None:
        _add_passthrough(passthrough, item, region)
        return

    flavor = r.elegido.flavor.name
    from .quote_service import EcsQuoteRequest
    req = EcsQuoteRequest(
        region=region, flavor=flavor,
        system_disk=Disk("", DEFAULT_SYSTEM_DISK_GB),
        qty=item.qty, os_type=item.os_type,
    )
    lns = build_lines(req)
    # Bug 4: si la instancia tiene volúmenes EBS asociados en el bill, no
    # agregamos un system disk asumido — se estaría pagando el disco dos veces.
    if not item.has_system_disk:
        lns = [ln for ln in lns if ln.kind != "evs"
               or not ln.label.startswith("System disk")]
    for ln in lns:
        ln.group = grupo or item.label
        # Solo la línea de compute lleva el source_cost del item original.
        # Las líneas auto-generadas (system disk, windows_license) no existen
        # en la factura de origen — ponerles el mismo source_cost infla
        # coverage_pct (200% en vez de 100%) y duplica la reconciliación.
        ln.source_cost = item.source_cost if ln.kind == "ecs" else 0.0
        ln.source_ref = item.source_ref
        ln.arch = getattr(r.elegido.flavor, "arch", "") or ""
    notas = []
    if r.notas:
        notas.extend(r.notas)
    if item.note:
        notas.append(item.note)
    if r.elegido.flavor.salvedad:
        notas.append(r.elegido.flavor.salvedad)
    if notas:
        ecs_ln = next((ln for ln in lns if ln.kind == "ecs"), None)
        if ecs_ln is not None:
            ecs_ln.note = " · ".join(notas)
    cotizables.extend(lns)


def _es_ha(item: BillItem) -> bool:
    """Primario+standby: el flag explícito o "Multi-AZ" en el label del bill."""
    return bool(item.ha) or "multi-az" in (item.label or "").lower()


def _build_rds(cotizables: list, item: BillItem, region: str) -> None:
    """Resuelve el flavor de RDS y arma la línea.

    Antes la línea salía con el spec que mandara el modelo (o "rds" pelado) y
    quedaba sin precio sin decir por qué. Ahora: un código de catálogo
    (`rds.…`) se respeta; si no, se elige por motor + vCPU/RAM con
    `rds_resolver`, y si no se puede la línea igual va —sin precio— con el
    motivo en la nota, que es lo que el lector del Excel necesita ver.
    """
    from . import rds_resolver

    notas = [item.note] if item.note else []
    spec = item.spec or ""
    if spec.startswith("rds."):
        cotizables.append(QuoteLine(
            kind="rds", spec=spec, region=region, qty=item.qty, label=item.label,
            note=" · ".join(notas), source_cost=item.source_cost, source_ref=item.source_ref,
        ))
        return

    motor = item.engine or rds_resolver.motor_desde_texto(f"{item.label} {spec}")
    try:
        r = rds_resolver.resolve(region, motor, item.vcpus, item.ram_gb,
                                 edition=item.edition, ha=_es_ha(item), license=item.license)
    except Exception as e:  # noqa: BLE001 — un catálogo roto no tumba el bill entero.
        logger.warning("rds resolver falló para %s: %s", item.label, e)
        r = rds_resolver.EleccionRds(None, f"no se pudo resolver el flavor de RDS: {e}")
    notas.extend(r.notas)
    if r.flavor is None:
        notas.append(r.motivo)
        # Sin spec resoluble no hay qué ratear: el spec "rds" no existe en BSS
        # ni en el catálogo, así que la línea queda sin precio a propósito.
        spec = spec or "rds"
    else:
        spec = r.flavor.name
    cotizables.append(QuoteLine(
        kind="rds", spec=spec, region=region, qty=item.qty, label=item.label,
        note=" · ".join(n for n in notas if n),
        source_cost=item.source_cost, source_ref=item.source_ref,
    ))


# --- Pipeline completo ------------------------------------------------------

def quote_items(items: list[BillItem], region: str, client=None,
                allow_bss: bool = True, resolve_flavor=None) -> QuoteResult:
    """Cotiza una lista de BillItems en Huawei Cloud.

    Las líneas cotizables (ECS, EVS, NAT, CCE, OBS, EIP, EIP bw, RDS) van a BSS.
    Las passthrough llevan el monto de origen directo y no se ratean.
    Las not_covered no tienen mapeo definido y se cuentan en la reconciliación.
    """
    if not items:
        raise QuoteError(
            "no se recibieron items para cotizar. "
            "El agente debe identificar los items del bill y pasarlos como lista."
        )

    cotizables, passthrough, not_covered = build_quote_lines(items, region, resolve_flavor)

    result = QuoteResult(lines=[], billing_mode="on_demand")
    if cotizables:
        parcial = price_package(
            cotizables, region=region, billing_mode="on_demand",
            client=client, allow_bss=allow_bss,
        )
        result.lines.extend(parcial.lines)
        result.warnings.extend(parcial.warnings)
        result.source = parcial.source
    else:
        result.source = "cloud_bill"

    result.lines.extend(passthrough)
    result.lines.extend(not_covered)

    # Windows license: si BSS no la rateó (amount=None), la licencia va
    # incluida en el precio del ECS en Huawei Cloud — sacar la línea suelta
    # para que no aparezca como passthrough sin precio en el Excel.
    win_unpriced = [
        ln for ln in result.lines
        if ln.kind == "windows_license" and ln.amount is None
    ]
    if win_unpriced:
        result.lines = [ln for ln in result.lines if ln not in win_unpriced]
        for ln in win_unpriced:
            ecs = next(
                (e for e in result.lines
                 if e.kind == "ecs" and e.group == ln.group),
                None,
            )
            if ecs is not None:
                ecs.note = (ecs.note + " · " if ecs.note else "") + (
                    "Windows license included in instance price"
                )

    # --- Fallback a source_cost para cotizables sin precio -------------------
    # Si una línea cotizable (ELB, VPCEP, ER, etc.) no consiguió precio en
    # BSS ni en el catálogo, pero tiene source_cost de origen, usar ese costo
    # como monto de passthrough. Sin esto, la línea queda "pendiente" sin
    # precio y el usuario no ve cuánto era en la nube de origen.
    for ln in result.lines:
        if ln.amount is None and ln.source_cost and ln.source_cost > 0:
            ln.amount = ln.source_cost
            ln.currency = "USD"
            ln.source = "cloud_bill"
            ln.note = (ln.note + " · " if ln.note else "") + (
                "sin precio en catálogo — se usa el costo de origen"
            )

    # --- Reconciliación: clasificar cada línea con status -------------------
    # Las cotizables que obtuvieron precio → QUOTED; las que no → PASSTHROUGH
    # (BSS no respondió, cae al catálogo o queda sin precio).
    for ln in result.lines:
        if ln.status:
            continue  # ya clasificada (passthrough/not_covered la traen)
        if ln.amount is not None and ln.source != "cloud_bill":
            ln.status = "QUOTED"
        elif ln.amount is not None and ln.source == "cloud_bill":
            ln.status = "PASSTHROUGH"
        else:
            ln.status = "PASSTHROUGH"

    # Las líneas de passthrough y not_covered ya tienen status seteado abajo.
    for ln in passthrough:
        ln.status = "PASSTHROUGH"
    for ln in not_covered:
        ln.status = "NOT_COVERED"

    # Totales separados por status.
    result.quoted_totals, result.passthrough_totals, result.not_covered_totals = (
        compute_totals_by_status(result.lines)
    )
    result.totals = compute_totals(result.lines)

    # Coverage: % de la factura efectivamente cotizado contra Huawei.
    total_source = sum(i.source_cost for i in items)
    quoted_source = sum(
        ln.source_cost for ln in result.lines if ln.status == "QUOTED"
    )
    if total_source > 0:
        result.coverage_pct = round(quoted_source / total_source * 100, 1)

    # Assert de reconciliación: la suma de los source_cost de todos los items
    # tiene que aparecer en alguna de las tres categorías. Si no cierra, warning.
    pt_total = sum(ln.amount for ln in passthrough if ln.amount is not None)
    nc_total = sum(ln.amount for ln in not_covered if ln.amount is not None)
    if pt_total > 0:
        result.warnings.append(
            f"Items marked as passthrough ({pt_total:.2f} USD) are priced at "
            "the source cloud cost — no direct Huawei Cloud equivalent was found. "
            "See the note on each line for the recommended Huawei service."
        )
    if nc_total > 0:
        result.warnings.append(
            f"Items not covered ({nc_total:.2f} USD) have no mapping defined — "
            "they are included for reconciliation but not quoted."
        )

    # Reconciliación: si el total de origen no aparece en ninguna categoría,
    # faltan items — avisarle al agente para que los pase.
    # Sumar solo USD — total_source siempre está en USD. Mezclar USD+CNY
    # da un número sin sentido y dispara warnings espurios.
    priced_total = result.totals.get("USD", 0.0)
    if total_source > 0 and priced_total > 0:
        ratio = priced_total / total_source
        if ratio < 0.5:
            result.warnings.append(
                f"ATENCIÓN: el total cotizado ({priced_total:.2f}) es "
                f"{int((1 - ratio) * 100)}% menor que el total de origen "
                f"({total_source:.2f}). Faltan items — pasá TODOS los "
                f"items, incluyendo passthrough con source_cost."
            )

    for ln in result.lines:
        if ln.amount is None and ln.error:
            result.warnings.append(f"{ln.label or ln.spec}: {ln.error}")

    # Deduplicar warnings — el mismo motivo puede aparecer varias veces
    # (una por línea sin precio) y satura el bloque Notes del Excel.
    if result.warnings:
        seen: set[str] = set()
        deduped: list[str] = []
        for w in result.warnings:
            if w not in seen:
                seen.add(w)
                deduped.append(w)
        result.warnings = deduped

    return result


def bill_summary(items: list[BillItem]) -> dict:
    """Resumen para el modelo: cuántos items de cada kind, total origen."""
    by_kind: dict[str, list[BillItem]] = {}
    for item in items:
        by_kind.setdefault(item.kind, []).append(item)
    return {
        "kinds": {k: len(v) for k, v in sorted(by_kind.items())},
        "total_source_usd": round(sum(i.source_cost for i in items), 2),
        "total_items": len(items),
    }
