"""Scraper del catálogo de BSS Intl + ECS: arma una base SQLite local con todos
los specs, precios y flavors por región.

El cotizador lee de esta base — no necesita credenciales ni APIs en vivo en cada
cotización. Se scrapea una vez con `python -m app.scrape_bss --region la-south-2`
y se actualiza cuando haga falta.

Flujo del scrape:
  list_service_types → todos los servicios
  list_resource_types → resource types por servicio
  list_resource_specs → specs (flavors, disk types, etc.) por service+resource+region
  list_on_demand_resource_ratings → precio horario de cada spec
  ECS list_flavors → vCPU/RAM/perf_type/arch de cada flavor
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "bss_catalog" / "bss_catalog.db"

# Medidas de BSS (constantadas en quote_pricing — acá las replicamos para no
# importar el módulo entero y crear un ciclo).
MEASURE_HOUR = 4
MEASURE_GB = 17
MEASURE_MBPS = 15
MEASURE_UNIT = 14

# Specs non-ECS que list_resource_specs NO devuelve pero sí se pueden ratear.
# Verificado contra la cuenta real en la-south-2 (2026-09-11). NAT, ELB y RDS
# no tienen specs rateables en esta región — el cotizador hace fallback a
# BSS en vivo para esos servicios.
_KNOWN_SPECS: list[dict] = [
    # EIP son dos productos: la IP fija + el ancho de banda.
    {"service_type_code": "hws.service.type.vpc",
     "resource_type_code": "hws.resource.type.ip",
     "resource_spec": "5_bgp", "size_measure_id": None},
    {"service_type_code": "hws.service.type.vpc",
     "resource_type_code": "hws.resource.type.bandwidth",
     "resource_spec": "19_bgp", "size_measure_id": MEASURE_MBPS},
    # Tipos de disco de EVS — el precio escala por GB.
    {"service_type_code": "hws.service.type.ebs",
     "resource_type_code": "hws.resource.type.volume",
     "resource_spec": "GPSSD", "size_measure_id": MEASURE_GB},
    {"service_type_code": "hws.service.type.ebs",
     "resource_type_code": "hws.resource.type.volume",
     "resource_spec": "GPSSD2.storage", "size_measure_id": MEASURE_GB},
    {"service_type_code": "hws.service.type.ebs",
     "resource_type_code": "hws.resource.type.volume",
     "resource_spec": "SATA", "size_measure_id": MEASURE_GB},
    {"service_type_code": "hws.service.type.ebs",
     "resource_type_code": "hws.resource.type.volume",
     "resource_spec": "SAS", "size_measure_id": MEASURE_GB},
    {"service_type_code": "hws.service.type.ebs",
     "resource_type_code": "hws.resource.type.volume",
     "resource_spec": "SSD", "size_measure_id": MEASURE_GB},
    {"service_type_code": "hws.service.type.ebs",
     "resource_type_code": "hws.resource.type.volume",
     "resource_spec": "ESSD", "size_measure_id": MEASURE_GB},
    # OBS (Object Storage) — BSS no devuelve specs rateables para OBS en
    # la-south-2. Los precios se cargan directo desde _KNOWN_PRICES.
    {"service_type_code": "hws.service.type.obs",
     "resource_type_code": "hws.resource.type.bucket",
     "resource_spec": "STANDARD", "size_measure_id": MEASURE_GB},
    {"service_type_code": "hws.service.type.obs",
     "resource_type_code": "hws.resource.type.bandwidth",
     "resource_spec": "internet", "size_measure_id": MEASURE_GB},
    # VPC Endpoint — BSS lo ratea con charge_mode=3 pero no aparece en
    # list_resource_specs con charge_mode=1. Spec verificado 2026-09-14.
    {"service_type_code": "hws.service.type.vpc",
     "resource_type_code": "hws.resource.type.vpcep",
     "resource_spec": "vpcep.basic", "size_measure_id": MEASURE_UNIT},
    # Specs de la calculadora pública de Huawei (2026-09-14). BSS Intl no
    # devuelve specs ni precios para estos servicios — se cargan acá y el
    # cotizador hace fallback a _KNOWN_PRICES cuando BSS no ratea.
    # ELB v2 shared load balancer (equivalente de ALB de AWS).
    {"service_type_code": "hws.service.type.elb",
     "resource_type_code": "hws.resource.type.elbv2",
     "resource_spec": "elbv2.basic.default", "size_measure_id": MEASURE_UNIT},
    # NAT Gateway (equivalente de NAT Gateway de AWS). Cuatro tamaños por
    # cantidad de conexiones; ojo que el mediano se llama `middle`, no `medium`.
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_small", "size_measure_id": MEASURE_UNIT},
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_middle", "size_measure_id": MEASURE_UNIT},
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_large", "size_measure_id": MEASURE_UNIT},
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_xlarge", "size_measure_id": MEASURE_UNIT},
    # Enterprise Router attachment (equivalente de Transit Gateway).
    {"service_type_code": "hws.service.type.er",
     "resource_type_code": "hws.resource.type.er.attachment",
     "resource_spec": "er.vpc.attachment", "size_measure_id": MEASURE_UNIT},
    # FunctionGraph (equivalente de Lambda — pricing por uso).
    {"service_type_code": "hws.service.type.functionstage",
     "resource_type_code": "hws.resource.type.functionstage",
     "resource_spec": "functionstage", "size_measure_id": MEASURE_UNIT},
    # DataArts Studio starter (equivalente de Athena/Glue).
    {"service_type_code": "hws.service.type.dlg",
     "resource_type_code": "hws.resource.type.dayu",
     "resource_spec": "dayu.starter", "size_measure_id": MEASURE_UNIT},
    # Servicios adicionales de la calculadora pública (2026-09-14).
    # DCS Redis HA 8GB (ElastiCache).
    {"service_type_code": "hws.service.type.dcs",
     "resource_type_code": "hws.resource.type.dcs3",
     "resource_spec": "redis.ha.xu1.large.enthp.8", "size_measure_id": MEASURE_UNIT},
    # DDS MongoDB 4GB replica set (DocumentDB).
    {"service_type_code": "hws.service.type.dds",
     "resource_type_code": "hws.resource.type.dds.vm",
     "resource_spec": "dds.mongodb.s6.medium.4.repset", "size_measure_id": MEASURE_UNIT},
    # DMS Kafka C6 (MSK).
    {"service_type_code": "hws.service.type.dms",
     "resource_type_code": "hws.resource.type.dms.platinum",
     "resource_spec": "dms.platinum.c6.kafka", "size_measure_id": MEASURE_UNIT},
    # DMS RabbitMQ C6 (Amazon MQ).
    {"service_type_code": "hws.service.type.dms",
     "resource_type_code": "hws.resource.type.dms.platinum",
     "resource_spec": "dms.platinum.c6.rabbitmq", "size_measure_id": MEASURE_UNIT},
    # SFS Turbo standard (EFS) — precio por GB/h.
    {"service_type_code": "hws.service.type.sfsturbo",
     "resource_type_code": "hws.resource.type.sfsturbo",
     "resource_spec": "sfs.turbo.standard", "size_measure_id": MEASURE_GB},
    # WAF Cloud Mode professional — pricing compuesto: dominio + reglas + requests.
    # Dominio: $182.50/mes, Reglas: $1.022/mes, Requests: $0.60/mes por 1M.
    # Precio efectivo (1 dominio + 1 regla + 1M requests): $0.2522/h.
    {"service_type_code": "hws.service.type.waf",
     "resource_type_code": "hws.resource.type.waf",
     "resource_spec": "waf.cloud.professional", "size_measure_id": MEASURE_UNIT},
    # WAF Dedicated Instance professional — precio por instancia/hora.
    {"service_type_code": "hws.service.type.waf",
     "resource_type_code": "hws.resource.type.waf",
     "resource_spec": "waf.instance.professional", "size_measure_id": MEASURE_UNIT},
    # API Gateway professional.
    {"service_type_code": "hws.service.type.apig",
     "resource_type_code": "hws.resource.type.apig",
     "resource_spec": "PROFESSIONAL", "size_measure_id": MEASURE_UNIT},
    # ModelArts CPU 8u (SageMaker).
    {"service_type_code": "hws.service.type.modelarts",
     "resource_type_code": "hws.resource.type.modelarts",
     "resource_spec": "modelarts.vm.cpu.8u", "size_measure_id": MEASURE_UNIT},
    # GaussDB 4 vCPU HA (Aurora).
    {"service_type_code": "hws.service.type.gaussdb",
     "resource_type_code": "hws.resource.type.gaussdb.vm",
     "resource_spec": "gaussdb.bs.c6.xlarge.x864.ha", "size_measure_id": MEASURE_UNIT},
    # GeminiDB Redis 8GB (DynamoDB).
    {"service_type_code": "hws.service.type.nosql",
     "resource_type_code": "hws.resource.type.nosql.vm",
     "resource_spec": "geminidb.redis-geminifs.large.4", "size_measure_id": MEASURE_UNIT},
    # Cloud Search 4 vCPU (OpenSearch).
    {"service_type_code": "hws.service.type.ess",
     "resource_type_code": "hws.resource.type.ess.vm",
     "resource_spec": "ess.spec-4u8g.v2", "size_measure_id": MEASURE_UNIT},
    # DIS general partition (Kinesis).
    {"service_type_code": "hws.service.type.dis",
     "resource_type_code": "hws.resource.type.dis",
     "resource_spec": "dis.general.partition", "size_measure_id": MEASURE_UNIT},
    # DLI scan (Athena) — precio por GB escaneado.
    {"service_type_code": "hws.service.type.uquery",
     "resource_type_code": "hws.resource.type.uquery.scan",
     "resource_spec": "uquery.scan", "size_measure_id": MEASURE_GB},
    # LTS log storage (CloudWatch Logs) — precio por GB.
    {"service_type_code": "hws.service.type.lts",
     "resource_type_code": "hws.resource.type.lts.logstorage",
     "resource_spec": "lts.log.storage", "size_measure_id": MEASURE_GB},
    # KMS (Key Management Service).
    {"service_type_code": "hws.service.type.kms",
     "resource_type_code": "hws.resource.type.kms",
     "resource_spec": "kms", "size_measure_id": MEASURE_UNIT},
    # MRS 4 vCPU (EMR).
    {"service_type_code": "hws.service.type.bigdata",
     "resource_type_code": "hws.resource.type.bigdata",
     "resource_spec": "c3.xlarge.4.linux.bigdata", "size_measure_id": MEASURE_UNIT},
    # DRS micro sync (DMS).
    {"service_type_code": "hws.service.type.drs",
     "resource_type_code": "hws.resource.type.drs.vm",
     "resource_spec": "drs.mic.sync", "size_measure_id": MEASURE_UNIT},
    # VPN Gateway s1.
    {"service_type_code": "hws.service.type.vpn",
     "resource_type_code": "hws.resource.type.vpnconnection",
     "resource_spec": "vpn.s1", "size_measure_id": MEASURE_UNIT},
    # CBR server backup (AWS Backup) — precio por GB.
    {"service_type_code": "hws.service.type.cbr",
     "resource_type_code": "hws.resource.type.cbr.vault",
     "resource_spec": "vault.backup.server.normal", "size_measure_id": MEASURE_GB},
    # --- Lote 2: servicios adicionales de la calculadora pública (2026-09-14) ---
    # CDN (CloudFront) — precio por GB transferido.
    {"service_type_code": "hws.service.type.cdn",
     "resource_type_code": "hws.resource.type.cdn",
     "resource_spec": "OVERSEAS", "size_measure_id": MEASURE_GB},
    # Global Accelerator — precio por GB transferido.
    {"service_type_code": "hws.service.type.ga",
     "resource_type_code": "hws.resource.type.traffic",
     "resource_spec": "traffic.ietomex1", "size_measure_id": MEASURE_GB},
    # Workspace (WorkSpaces) — escritorio VDI.
    {"service_type_code": "hws.service.type.vdi",
     "resource_type_code": "hws.resource.type.workspace.desktop",
     "resource_spec": "workspace.high.p01", "size_measure_id": MEASURE_UNIT},
    # EventGrid (EventBridge) — precio por evento.
    {"service_type_code": "hws.service.type.eg",
     "resource_type_code": "hws.resource.type.eventgrid",
     "resource_spec": "eg.etl", "size_measure_id": MEASURE_UNIT},
    # HSS (Inspector) — precio por servidor/hora.
    {"service_type_code": "hws.service.type.hss",
     "resource_type_code": "hws.resource.type.hss",
     "resource_spec": "hss.version.advanced", "size_measure_id": MEASURE_UNIT},
    # SDRS (Business Recovery) — precio por hora.
    {"service_type_code": "hws.service.type.sdrs",
     "resource_type_code": "hws.resource.type.hdrsinst",
     "resource_spec": "sdrs_hdrs", "size_measure_id": MEASURE_UNIT},
    # APM (CloudWatch APM) — precio por instancia/hora.
    {"service_type_code": "hws.service.type.apm",
     "resource_type_code": "hws.resource.type.apm2.instance",
     "resource_spec": "apm2.instance.normal", "size_measure_id": MEASURE_UNIT},
    # CDM (DMS) — precio por hora.
    {"service_type_code": "hws.service.type.cdm",
     "resource_type_code": "hws.resource.type.cdm.vm",
     "resource_spec": "cdm.offline", "size_measure_id": MEASURE_UNIT},
    # CFW (Cloud Firewall) — precio por hora.
    {"service_type_code": "hws.service.type.cfw",
     "resource_type_code": "hws.resource.type.cfw",
     "resource_spec": "cfw.expack.trafficflow.professional", "size_measure_id": MEASURE_UNIT},
    # ServiceStage (Elastic Beanstalk) — precio por instancia/hora.
    {"service_type_code": "hws.service.type.servicestage",
     "resource_type_code": "hws.resource.type.servicestage",
     "resource_spec": "servicestage.instance.basic", "size_measure_id": MEASURE_UNIT},
    # Image Recognition (Rekognition) — precio por API call.
    {"service_type_code": "hws.service.type.irs",
     "resource_type_code": "hws.resource.type.irs.api",
     "resource_spec": "image_recapture_detect", "size_measure_id": MEASURE_UNIT},
    # CBS (Lex) — precio por bot/hora.
    {"service_type_code": "hws.service.type.cbs",
     "resource_type_code": "hws.resource.type.cbs.bot",
     "resource_spec": "cbs.bot.basic", "size_measure_id": MEASURE_UNIT},
    # DDM (Distributed DB Middleware) — precio por nodo/hora.
    {"service_type_code": "hws.service.type.ddm",
     "resource_type_code": "hws.resource.type.ddm",
     "resource_spec": "ddm.kc1.2xlarge.2", "size_measure_id": MEASURE_UNIT},
    # VOD (MediaConvert) — precio por GB.
    {"service_type_code": "hws.service.type.vod",
     "resource_type_code": "hws.resource.type.vod.cdn.bandwidth",
     "resource_spec": "vod.duration.original", "size_measure_id": MEASURE_GB},
    # DES (DataSync) — precio por hora.
    {"service_type_code": "hws.service.type.des",
     "resource_type_code": "hws.resource.type.des",
     "resource_spec": "des.disk", "size_measure_id": MEASURE_UNIT},
]

# Precios que BSS no puede ratear pero sí conocemos (OBS). Se insertan directo
# en el catálogo durante el scrape, sin pasar por list_on_demand_resource_ratings.
# Fuentes: huaweicloud.com OBS pricing (la-south-2, 2026-09-11).
#   storage  $0.02/GB/mes  — tarifa confirmada por el usuario (2026-09-14).
#   egress   $0.05/GB       — tráfico saliente a internet (estimate LATAM).
# Precios de la calculadora pública de Huawei (portal-intl, 2026-09-14):
#   ELB v2 shared     $0.053/h       — load balancer básico (equivalente ALB).
#   NAT Gateway small $2.438/día     — NAT pequeño (÷24 para horario).
#   ER attachment     $0.06/h        — por VPC attachment en Enterprise Router.
#   FunctionGraph     $0/h           — pricing por uso (per-invocation), negligible.
#   DataArts starter  $0.892/h       — instancia starter de DataArts Studio.
_KNOWN_PRICES: list[dict] = [
    {"service_type_code": "hws.service.type.obs",
     "resource_type_code": "hws.resource.type.bucket",
     "resource_spec": "STANDARD",
     "hourly_price": 0.02 / 730, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.obs",
     "resource_type_code": "hws.resource.type.bandwidth",
     "resource_spec": "internet",
     "hourly_price": 0.05 / 730, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.elb",
     "resource_type_code": "hws.resource.type.elbv2",
     "resource_spec": "elbv2.basic.default",
     "hourly_price": 0.053, "currency": "USD",
     "billing_mode": "on_demand"},
    # El NAT público es el único servicio donde la calculadora manda el precio
    # por DÍA con factor `duration`. La división por 24 no es una estimación:
    # 2.438/24 = 0.10158333…, que es exactamente lo que BSS ratea para
    # `natgateway_small`. Los otros tres tiers salen de la misma respuesta
    # (middle 4.572, large 8.991, xlarge 15.849) y se convierten igual.
    # Por eso el NAT público no está en `scrape_calculator.SERVICIOS`: su guard
    # `_horario_coherente` lo rechazaría, y con razón.
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_small",
     "hourly_price": 2.438 / 24, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_middle",
     "hourly_price": 4.572 / 24, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_large",
     "hourly_price": 8.991 / 24, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.natgateway",
     "resource_type_code": "hws.resource.type.natgateway",
     "resource_spec": "natgateway_xlarge",
     "hourly_price": 15.849 / 24, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.er",
     "resource_type_code": "hws.resource.type.er.attachment",
     "resource_spec": "er.vpc.attachment",
     "hourly_price": 0.06, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.functionstage",
     "resource_type_code": "hws.resource.type.functionstage",
     "resource_spec": "functionstage",
     "hourly_price": 0.0, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.dlg",
     "resource_type_code": "hws.resource.type.dayu",
     "resource_spec": "dayu.starter",
     "hourly_price": 0.892, "currency": "USD",
     "billing_mode": "on_demand"},
    # Precios de la calculadora pública (2026-09-14). BSS no ratea estos
    # servicios con token de IAM — la calculadora es la única fuente.
    {"service_type_code": "hws.service.type.dcs",
     "resource_type_code": "hws.resource.type.dcs3",
     "resource_spec": "redis.ha.xu1.large.enthp.8",
     "hourly_price": 0.730, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.dds",
     "resource_type_code": "hws.resource.type.dds.vm",
     "resource_spec": "dds.mongodb.s6.medium.4.repset",
     "hourly_price": 0.195, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.dms",
     "resource_type_code": "hws.resource.type.dms.platinum",
     "resource_spec": "dms.platinum.c6.kafka",
     "hourly_price": 0.041, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.dms",
     "resource_type_code": "hws.resource.type.dms.platinum",
     "resource_spec": "dms.platinum.c6.rabbitmq",
     "hourly_price": 0.040, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.sfsturbo",
     "resource_type_code": "hws.resource.type.sfsturbo",
     "resource_spec": "sfs.turbo.standard",
     "hourly_price": 0.000128, "currency": "USD",
     "billing_mode": "on_demand"},
    # WAF Cloud Mode professional — pricing compuesto por dominio + reglas + requests.
    # Dominio $182.50/mo + Reglas $1.022/mo + Requests $0.60/mo (1M) = $184.12/mo.
    # Precio efectivo: $0.2522/h (1 dominio + 1 regla + 1M requests).
    {"service_type_code": "hws.service.type.waf",
     "resource_type_code": "hws.resource.type.waf",
     "resource_spec": "waf.cloud.professional",
     "hourly_price": 0.2522, "currency": "USD",
     "billing_mode": "on_demand"},
    # WAF Dedicated Instance professional — precio por instancia/hora.
    {"service_type_code": "hws.service.type.waf",
     "resource_type_code": "hws.resource.type.waf",
     "resource_spec": "waf.instance.professional",
     "hourly_price": 0.790, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.apig",
     "resource_type_code": "hws.resource.type.apig",
     "resource_spec": "PROFESSIONAL",
     "hourly_price": 3.460, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.modelarts",
     "resource_type_code": "hws.resource.type.modelarts",
     "resource_spec": "modelarts.vm.cpu.8u",
     "hourly_price": 0.571, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.gaussdb",
     "resource_type_code": "hws.resource.type.gaussdb.vm",
     "resource_spec": "gaussdb.bs.c6.xlarge.x864.ha",
     "hourly_price": 0.344, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.nosql",
     "resource_type_code": "hws.resource.type.nosql.vm",
     "resource_spec": "geminidb.redis-geminifs.large.4",
     "hourly_price": 0.274, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.ess",
     "resource_type_code": "hws.resource.type.ess.vm",
     "resource_spec": "ess.spec-4u8g.v2",
     "hourly_price": 0.231, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.dis",
     "resource_type_code": "hws.resource.type.dis",
     "resource_spec": "dis.general.partition",
     "hourly_price": 0.0117, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.uquery",
     "resource_type_code": "hws.resource.type.uquery.scan",
     "resource_spec": "uquery.scan",
     "hourly_price": 0.0055, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.lts",
     "resource_type_code": "hws.resource.type.lts.logstorage",
     "resource_spec": "lts.log.storage",
     "hourly_price": 0.000125, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.kms",
     "resource_type_code": "hws.resource.type.kms",
     "resource_spec": "kms",
     "hourly_price": 0.001388, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.bigdata",
     "resource_type_code": "hws.resource.type.bigdata",
     "resource_spec": "c3.xlarge.4.linux.bigdata",
     "hourly_price": 0.044, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.drs",
     "resource_type_code": "hws.resource.type.drs.vm",
     "resource_spec": "drs.mic.sync",
     "hourly_price": 0.140, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.vpn",
     "resource_type_code": "hws.resource.type.vpnconnection",
     "resource_spec": "vpn.s1",
     "hourly_price": 0.0082, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.cbr",
     "resource_type_code": "hws.resource.type.cbr.vault",
     "resource_spec": "vault.backup.server.normal",
     "hourly_price": 0.000069, "currency": "USD",
     "billing_mode": "on_demand"},
    # --- Lote 2: precios de la calculadora pública (2026-09-14) ---
    {"service_type_code": "hws.service.type.cdn",
     "resource_type_code": "hws.resource.type.cdn",
     "resource_spec": "OVERSEAS",
     "hourly_price": 0.023, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.ga",
     "resource_type_code": "hws.resource.type.traffic",
     "resource_spec": "traffic.ietomex1",
     "hourly_price": 0.105, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.vdi",
     "resource_type_code": "hws.resource.type.workspace.desktop",
     "resource_spec": "workspace.high.p01",
     "hourly_price": 0.0001, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.eg",
     "resource_type_code": "hws.resource.type.eventgrid",
     "resource_spec": "eg.etl",
     "hourly_price": 0.500, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.hss",
     "resource_type_code": "hws.resource.type.hss",
     "resource_spec": "hss.version.advanced",
     "hourly_price": 0.010, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.sdrs",
     "resource_type_code": "hws.resource.type.hdrsinst",
     "resource_spec": "sdrs_hdrs",
     "hourly_price": 0.0266, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.apm",
     "resource_type_code": "hws.resource.type.apm2.instance",
     "resource_spec": "apm2.instance.normal",
     "hourly_price": 0.040, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.cdm",
     "resource_type_code": "hws.resource.type.cdm.vm",
     "resource_spec": "cdm.offline",
     "hourly_price": 0.010, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.cfw",
     "resource_type_code": "hws.resource.type.cfw",
     "resource_spec": "cfw.expack.trafficflow.professional",
     "hourly_price": 0.060, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.servicestage",
     "resource_type_code": "hws.resource.type.servicestage",
     "resource_spec": "servicestage.instance.basic",
     "hourly_price": 0.030, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.irs",
     "resource_type_code": "hws.resource.type.irs.api",
     "resource_spec": "image_recapture_detect",
     "hourly_price": 0.0087, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.cbs",
     "resource_type_code": "hws.resource.type.cbs.bot",
     "resource_spec": "cbs.bot.basic",
     "hourly_price": 0.220, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.ddm",
     "resource_type_code": "hws.resource.type.ddm",
     "resource_spec": "ddm.kc1.2xlarge.2",
     "hourly_price": 0.360, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.vod",
     "resource_type_code": "hws.resource.type.vod.cdn.bandwidth",
     "resource_spec": "vod.duration.original",
     "hourly_price": 0.0021, "currency": "USD",
     "billing_mode": "on_demand"},
    {"service_type_code": "hws.service.type.des",
     "resource_type_code": "hws.resource.type.des",
     "resource_spec": "des.disk",
     "hourly_price": 0.040, "currency": "USD",
     "billing_mode": "on_demand"},
]

# Resource types que list_resource_types no devuelve (tiene limit=500 y quedan
# fuera). Los agregamos manualmente para que sus specs se scrapeen.
_EXTRA_RESOURCE_TYPES: list[dict] = [
    {"service_type_code": "hws.service.type.ebs",
     "resource_type_code": "hws.resource.type.volume",
     "resource_type_name": "云硬盘"},
]


# --- Scrapeo ----------------------------------------------------------------

def scrape_region(region: str, bss_client: Any = None,
                  ecs_client: Any = None) -> dict:
    """Scrapea el catálogo de BSS + ECS para una región.

    Devuelve un dict con: services, resource_types, specs, prices, flavors.
    `bss_client` y `ecs_client` son opcionales — si no se pasan, se crean con
    las credenciales del contexto.

    Sólo scrapea los servicios que usa el cotizador (PRODUCTS en quote_pricing):
    no tiene sentido scrapear 200 servicios si cotizamos 10.
    """
    from . import obs_client
    from .quote_pricing import PRODUCTS

    bss = bss_client or obs_client.bss_client()

    # Los service_type_codes que realmente usamos.
    svc_codes = {p.cloud_service_type for p in PRODUCTS.values()}

    # list_service_types no devuelve todos los códigos que usamos (ec2, vpc,
    # ebs, etc. no aparecen ahí pero sí funcionan en el rating). Por eso no
    # filtramos por lo que devuelve — usamos directamente nuestros códigos.
    services = _scrape_service_types(bss)
    svc_names = {s["service_type_code"]: s["service_type_name"] for s in services}
    services = [{"service_type_code": c, "service_type_name": svc_names.get(c, c)}
                for c in sorted(svc_codes)]
    logger.info("BSS: %d servicios (de los que usa el cotizador)", len(services))

    resource_types = _scrape_resource_types(bss, services)
    # Agregar resource types que list_resource_types no devuelve (limit=500).
    rt_keys = {(rt["service_type_code"], rt["resource_type_code"])
               for rt in resource_types}
    for extra in _EXTRA_RESOURCE_TYPES:
        key = (extra["service_type_code"], extra["resource_type_code"])
        if key not in rt_keys:
            resource_types.append(extra)
    resource_types = [rt for rt in resource_types
                      if rt.get("service_type_code") in svc_codes]
    logger.info("BSS: %d resource types", len(resource_types))

    specs = _scrape_specs(bss, services, resource_types, region)
    # Agregar specs conocidos (EIP, EVS) que list_resource_specs no devuelve.
    spec_keys = {(s["service_type_code"], s["resource_spec"]) for s in specs}
    for ks in _KNOWN_SPECS:
        key = (ks["service_type_code"], ks["resource_spec"])
        if key not in spec_keys:
            specs.append({
                "service_type_code": ks["service_type_code"],
                "resource_type_code": ks["resource_type_code"],
                "resource_spec": ks["resource_spec"],
                "resource_spec_name": "",
                "region": region,
                "charge_mode": "1",
            })
            spec_keys.add(key)
    logger.info("BSS: %d specs en %s", len(specs), region)

    flavors = _scrape_flavors(region, ecs_client)
    logger.info("ECS: %d flavors en %s", len(flavors), region)

    # Precios: sólo ratear los specs que vamos a usar. No tiene sentido ratear
    # 9600 specs si cotizamos ~500 flavors + un puñado de disk types.
    prices = _scrape_prices(bss, specs, flavors, region)
    # Agregar precios conocidos que BSS no puede ratear (OBS). Se insertan
    # directo — no pasan por list_on_demand_resource_ratings.
    existing_specs = {p["resource_spec"] for p in prices}
    for kp in _KNOWN_PRICES:
        if kp["resource_spec"] not in existing_specs:
            prices.append({**kp, "region": region})
            existing_specs.add(kp["resource_spec"])
    logger.info("BSS: %d precios on-demand", len(prices))

    return {
        "region": region,
        "scraped_at": datetime.now(UTC).isoformat(),
        "services": services,
        "resource_types": resource_types,
        "specs": specs,
        "prices": prices,
        "flavors": flavors,
    }


def _scrape_service_types(bss: Any) -> list[dict]:
    from huaweicloudsdkbssintl.v2 import ListServiceTypesRequest

    resp = bss.list_service_types(ListServiceTypesRequest(limit=200))
    out = []
    for st in getattr(resp, "service_types", []) or []:
        out.append({
            "service_type_code": st.service_type_code,
            "service_type_name": st.service_type_name,
        })
    return out


def _scrape_resource_types(bss: Any, services: list[dict]) -> list[dict]:
    from huaweicloudsdkbssintl.v2 import ListResourceTypesRequest

    # list_resource_types no filtra por servicio — devuelve todos.
    resp = bss.list_resource_types(ListResourceTypesRequest(limit=500))
    out = []
    for rt in getattr(resp, "resource_types", []) or []:
        out.append({
            "service_type_code": getattr(rt, "service_type_code", ""),
            "resource_type_code": getattr(rt, "resource_type_code", ""),
            "resource_type_name": getattr(rt, "resource_type_name", ""),
        })
    return out


def _scrape_specs(bss: Any, services: list[dict],
                  resource_types: list[dict], region: str) -> list[dict]:
    """Scrapea los specs (flavors, disk types, etc.) por service+resource+region.

    charge_mode='1' es on-demand (pay-per-use). El API lo exige y no acepta
    'onDemand'. Pagina con marker/limit=100 (máximo del API).
    """
    from huaweicloudsdkbssintl.v2 import (
        ListResourceSpecsRequest,
        ResourceSpecsQueryReq,
    )

    out = []
    # Agrupar resource_types por servicio para no repetir llamadas.
    by_service: dict[str, list[dict]] = {}
    for rt in resource_types:
        svc = rt.get("service_type_code", "")
        if svc:
            by_service.setdefault(svc, []).append(rt)

    for svc_code, rts in by_service.items():
        for rt in rts:
            rt_code = rt["resource_type_code"]
            marker = None
            while True:
                try:
                    resp = bss.list_resource_specs(ListResourceSpecsRequest(
                        body=ResourceSpecsQueryReq(
                            cloud_service_type=svc_code,
                            resource_type=rt_code,
                            region_code=region,
                            charge_mode="1",
                            limit=100,
                            marker=marker,
                        ),
                    ))
                except Exception as e:  # noqa: BLE001 — un resource type que falla no frena el resto
                    logger.debug("specs(%s/%s): %s", svc_code, rt_code, e)
                    break
                basics = getattr(resp, "cloud_service_basics", []) or []
                for spec in basics:
                    out.append({
                        "service_type_code": svc_code,
                        "resource_type_code": rt_code,
                        "resource_spec": getattr(spec, "resource_spec", ""),
                        "resource_spec_name": getattr(spec, "resource_spec_name", ""),
                        "region": region,
                        "charge_mode": getattr(spec, "charge_mode", ""),
                    })
                # Paginación: next_marker indica si hay más.
                pi = getattr(resp, "page_info", None)
                next_marker = getattr(pi, "next_marker", None) if pi else None
                if not next_marker:
                    break
                marker = next_marker
    return out


def _scrape_prices(bss: Any, specs: list[dict], flavors: list[dict],
                   region: str) -> list[dict]:
    """Ratea los specs que vamos a usar: flavors de ECS + specs de otros servicios.

    No ratea los 9600 specs del catálogo — sólo los ~500 flavors (con sufijo
    .linux) y los specs de EVS/EIP/NAT/OBS/RDS/CSE que cotizamos. BSS ratea en
    lote de 50; si un lote falla, ratea spec por spec.
    """
    from huaweicloudsdkbssintl.v2 import (
        DemandProductInfo,
        ListOnDemandResourceRatingsRequest,
        RateOnDemandReq,
    )

    from . import obs_client
    from .quote_pricing import PRODUCTS

    project_id = obs_client.project_id(region)

    # Armar la lista de specs a ratear.
    to_rate: list[dict] = []

    # ECS flavors: uno por flavor con sufijo .linux.
    ecs_codes = PRODUCTS["ecs"]
    for f in flavors:
        to_rate.append({
            "service_type_code": ecs_codes.cloud_service_type,
            "resource_type_code": ecs_codes.resource_type,
            "resource_spec": f"{f['flavor_name']}.linux",
        })

    # Non-ECS specs: los del catálogo que no son flavors de ECS.
    ecs_rt = ecs_codes.resource_type
    for spec in specs:
        rt = spec.get("resource_type_code", "")
        if rt == ecs_rt or not spec.get("resource_spec"):
            continue
        to_rate.append({
            "service_type_code": spec["service_type_code"],
            "resource_type_code": rt,
            "resource_spec": spec["resource_spec"],
            "size_measure_id": _size_measure_for(rt),
        })

    # Specs conocidos que list_resource_specs no devuelve (EIP, EVS).
    seen_specs = {(s["service_type_code"], s["resource_spec"]) for s in to_rate}
    for ks in _KNOWN_SPECS:
        key = (ks["service_type_code"], ks["resource_spec"])
        if key not in seen_specs:
            to_rate.append({
                "service_type_code": ks["service_type_code"],
                "resource_type_code": ks["resource_type_code"],
                "resource_spec": ks["resource_spec"],
                "size_measure_id": ks.get("size_measure_id"),
            })
            seen_specs.add(key)

    logger.info("Rateando %d specs (%d flavors + %d otros)...",
                len(to_rate), len(flavors), len(to_rate) - len(flavors))

    out = []

    def _infos_for(batch):
        infos = []
        for j, spec in enumerate(batch):
            rt = spec["resource_type_code"]
            size_measure = spec.get("size_measure_id", _size_measure_for(rt))
            infos.append(DemandProductInfo(
                id=str(j),
                cloud_service_type=spec["service_type_code"],
                resource_type=rt,
                resource_spec=spec["resource_spec"],
                region=region,
                resource_size=1 if size_measure else None,
                size_measure_id=size_measure,
                usage_factor="Duration",
                usage_value=1,
                usage_measure_id=MEASURE_HOUR,
                subscription_num=1,
            ))
        return infos

    def _rate_batch(batch):
        try:
            resp = bss.list_on_demand_resource_ratings(
                ListOnDemandResourceRatingsRequest(
                    body=RateOnDemandReq(project_id=project_id,
                                         product_infos=_infos_for(batch)),
                ),
            )
        except Exception:  # noqa: BLE001
            return None
        currency = getattr(resp, "currency", None)
        results = getattr(resp, "product_rating_results", []) or []
        priced = []
        for r in results:
            amount = _as_float(getattr(r, "amount", None))
            if amount is None:
                continue
            spec_idx = int(getattr(r, "id", -1))
            if 0 <= spec_idx < len(batch):
                priced.append((spec_idx, amount, currency or "USD"))
        return priced

    BATCH = 50
    for i in range(0, len(to_rate), BATCH):
        batch = to_rate[i:i + BATCH]
        priced = _rate_batch(batch)
        if priced is None and len(batch) > 1:
            # Lote falló — ratear spec por spec.
            for spec in batch:
                priced_one = _rate_batch([spec])
                if priced_one:
                    _, amount, currency = priced_one[0]
                    out.append({
                        "resource_spec": spec["resource_spec"],
                        "service_type_code": spec["service_type_code"],
                        "resource_type_code": spec["resource_type_code"],
                        "region": region,
                        "hourly_price": amount,
                        "currency": currency,
                        "billing_mode": "on_demand",
                    })
            continue
        if priced is None:
            continue
        for idx, amount, currency in priced:
            out.append({
                "resource_spec": batch[idx]["resource_spec"],
                "service_type_code": batch[idx]["service_type_code"],
                "resource_type_code": batch[idx]["resource_type_code"],
                "region": region,
                "hourly_price": amount,
                "currency": currency,
                "billing_mode": "on_demand",
            })
        if i % 500 == 0 and i > 0:
            logger.info("  %d/%d rateados", i, len(to_rate))
    return out


def _scrape_flavors(region: str, ecs_client: Any = None) -> list[dict]:
    """Scrapea los flavors de ECS con vCPU/RAM/perf_type/arch."""
    from .flavor_resolver import _arch, _perf_type

    c = ecs_client
    if c is None:
        from .flavor_resolver import _ecs_client
        c = _ecs_client(region)

    from huaweicloudsdkecs.v2 import ListFlavorsRequest

    resp = c.list_flavors(ListFlavorsRequest())
    out = []
    for f in getattr(resp, "flavors", []) or []:
        try:
            out.append({
                "flavor_name": f.name,
                "region": region,
                "vcpus": int(f.vcpus),
                "ram_gb": int(f.ram) / 1024.0,
                "perf_type": _perf_type(f) or "",
                "arch": _arch(f),
            })
        except (TypeError, ValueError):
            continue
    return out


def _size_measure_for(resource_type: str) -> int | None:
    """Devuelve el size_measure_id según el resource_type, o None si no lleva tamaño."""
    if "volume" in resource_type or "bucket" in resource_type or "storage" in resource_type:
        return MEASURE_GB
    if "bandwidth" in resource_type:
        return MEASURE_MBPS
    if "natdata" in resource_type or "data" in resource_type:
        return MEASURE_GB
    return None


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# --- Persistencia en SQLite --------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS services (
    service_type_code TEXT PRIMARY KEY,
    service_type_name TEXT
);

CREATE TABLE IF NOT EXISTS resource_types (
    service_type_code TEXT,
    resource_type_code TEXT,
    resource_type_name TEXT,
    PRIMARY KEY (service_type_code, resource_type_code)
);

CREATE TABLE IF NOT EXISTS specs (
    service_type_code TEXT,
    resource_type_code TEXT,
    resource_spec TEXT,
    resource_spec_name TEXT,
    region TEXT,
    charge_mode TEXT,
    PRIMARY KEY (resource_spec, region)
);

CREATE TABLE IF NOT EXISTS prices (
    resource_spec TEXT,
    region TEXT,
    hourly_price REAL,
    currency TEXT,
    billing_mode TEXT,
    service_type_code TEXT,
    resource_type_code TEXT,
    scraped_at TEXT,
    PRIMARY KEY (resource_spec, region, billing_mode)
);

CREATE TABLE IF NOT EXISTS flavors (
    flavor_name TEXT,
    region TEXT,
    vcpus INTEGER,
    ram_gb REAL,
    perf_type TEXT,
    arch TEXT,
    PRIMARY KEY (flavor_name, region)
);
"""


def save_catalog(catalog: dict, db_path: str | Path | None = None) -> Path:
    """Guarda el catálogo scrapeado en SQLite. Devuelve la ruta del archivo."""
    path = Path(db_path) if db_path else _DEFAULT_DB
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_SCHEMA)
        scraped_at = catalog.get("scraped_at", datetime.now(UTC).isoformat())

        # Services
        for s in catalog.get("services", []):
            conn.execute(
                "INSERT OR REPLACE INTO services VALUES (?, ?)",
                (s["service_type_code"], s["service_type_name"]),
            )

        # Resource types
        for rt in catalog.get("resource_types", []):
            conn.execute(
                "INSERT OR REPLACE INTO resource_types VALUES (?, ?, ?)",
                (rt["service_type_code"], rt["resource_type_code"],
                 rt["resource_type_name"]),
            )

        # Specs
        for spec in catalog.get("specs", []):
            conn.execute(
                "INSERT OR REPLACE INTO specs VALUES (?, ?, ?, ?, ?, ?)",
                (spec["service_type_code"], spec["resource_type_code"],
                 spec["resource_spec"], spec["resource_spec_name"],
                 spec["region"], spec["charge_mode"]),
            )

        # Prices
        for p in catalog.get("prices", []):
            conn.execute(
                "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (p["resource_spec"], p["region"], p["hourly_price"],
                 p["currency"], p["billing_mode"],
                 p.get("service_type_code", ""),
                 p.get("resource_type_code", ""),
                 scraped_at),
            )

        # Flavors
        for f in catalog.get("flavors", []):
            conn.execute(
                "INSERT OR REPLACE INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
                (f["flavor_name"], f["region"], f["vcpus"],
                 f["ram_gb"], f["perf_type"], f["arch"]),
            )

        conn.commit()
    finally:
        conn.close()

    logger.info("Catálogo guardado en %s", path)
    return path


# --- Lectura desde SQLite ----------------------------------------------------

def load_prices(db_path: str | Path | None = None,
                region: str = "") -> dict[str, tuple[float, str]]:
    """Devuelve {resource_spec: (hourly_price, currency)} para una región.

    Lee de la DB local y merguea _KNOWN_PRICES (specs que BSS no ratea
    pero sí tienen precio de la calculadora pública — WAF, ELB, NAT, etc.).
    Sin este merge, el cotizador offline no encuentra esos specs y reporta
    "sin precio en catálogo".
    """
    path = Path(db_path) if db_path else _DEFAULT_DB
    prices: dict[str, tuple[float, str]] = {}
    if path.exists():
        conn = sqlite3.connect(str(path))
        try:
            # Filtrar por billing_mode='on_demand': la tabla prices tiene
            # múltiples modos por spec/region y sin este filter se devuelve
            # el último que aparece (podría ser reserved en vez de on-demand).
            rows = conn.execute(
                "SELECT resource_spec, hourly_price, currency FROM prices "
                "WHERE region = ? AND billing_mode = 'on_demand'",
                (region,),
            ).fetchall()
        finally:
            conn.close()
        prices = {spec: (price, cur) for spec, price, cur in rows if price is not None}
    # Merge de _KNOWN_PRICES — specs que no están en la DB pero sí tienen
    # precio de la calculadora pública (WAF Cloud, ELB, NAT, ER, etc.).
    for kp in _KNOWN_PRICES:
        spec = kp["resource_spec"]
        if spec not in prices:
            prices[spec] = (kp["hourly_price"], kp.get("currency", "USD"))
    return prices


def load_resource_types(db_path: str | Path | None = None,
                        region: str = "") -> dict[str, str]:
    """Devuelve {resource_spec: resource_type_code} para una región.

    Existe porque el `resource_type` de `PRODUCTS` es por **familia** y BSS lo
    pide por **spec**, y en varios servicios no coinciden. El caso que lo
    destapó es RDS: `PRODUCTS["rds"]` declaraba `hws.resource.type.rds`, que no
    existe — los reales son `.rds.vm` (instancias MySQL/PG/mssql) y
    `.rds.instance` (specs de licencia de SQL Server). Offline no se notaba
    porque el catálogo machea sólo por spec; contra BSS en vivo un resource_type
    inexistente devuelve 400 "Can not find product", esa línea se queda sin
    precio y, de paso, el lote entero se re-ratea línea por línea (N requests en
    vez de 1 — ver `rate_on_demand`).

    La tabla `prices` guarda el par que el scrape vio en la API de BSS, así que
    es la fuente correcta: lo que BSS efectivamente contestó, no lo que
    supusimos.
    """
    path = Path(db_path) if db_path else _DEFAULT_DB
    tipos: dict[str, str] = {}
    if path.exists():
        conn = sqlite3.connect(str(path))
        try:
            # Scopeado por región a propósito: 58 specs de mssql BYOL tienen
            # resource_type distinto según la región (`.rds.vm` en una,
            # `.rds.instance` en otra). Dentro de una región no hay ninguno
            # ambiguo, así que la clave (región, spec) sí determina el tipo.
            rows = conn.execute(
                "SELECT resource_spec, resource_type_code FROM prices "
                "WHERE region = ? AND resource_type_code IS NOT NULL",
                (region,),
            ).fetchall()
        except sqlite3.Error as e:
            # Una DB vieja sin la columna no puede romper la cotización: sin
            # mapa, el caller se queda con el resource_type de PRODUCTS, que es
            # exactamente el comportamiento que había antes.
            logger.warning("no se pudo leer resource_type_code del catálogo: %s", e)
            rows = []
        finally:
            conn.close()
        tipos = {spec: rt for spec, rt in rows if rt}
    # Mismo merge que load_prices: los specs que sólo viven en _KNOWN_PRICES
    # también necesitan su resource_type para poder ratearse en vivo.
    for kp in _KNOWN_PRICES:
        tipos.setdefault(kp["resource_spec"], kp["resource_type_code"])
    return tipos


def load_flavors(db_path: str | Path | None = None,
                 region: str = "") -> list:
    """Devuelve flavors con vCPU/RAM/perf_type/arch para una región.

    Los devuelve como FlavorSpec del flavor_resolver para que el caller no tenga
    que adaptarlos.
    """
    path = Path(db_path) if db_path else _DEFAULT_DB
    if not path.exists():
        return []
    from .flavor_resolver import FlavorSpec

    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            "SELECT flavor_name, vcpus, ram_gb, perf_type, arch "
            "FROM flavors WHERE region = ? AND perf_type != 'rds'",
            (region,),
        ).fetchall()
    finally:
        conn.close()
    return [
        FlavorSpec(name=name, vcpus=vcpus, ram_gb=ram_gb,
                   perf_type=perf or None, arch=_arch_guardado(name, arch))
        for name, vcpus, ram_gb, perf, arch in rows
    ]


def load_rds_flavors(db_path: str | Path | None = None,
                     region: str = "") -> list[tuple[str, int, float, float | None]]:
    """Flavors de RDS de una región con su precio on-demand:
    [(flavor_name, vcpus, ram_gb, hourly_price|None)].

    `load_flavors` los excluye a propósito (perf_type='rds'): el resolver de
    ECS no tiene que ver una base de datos como candidata a servidor. Éste es
    el camino para el resolver de RDS, que además necesita el precio para
    elegir el más barato.
    """
    path = Path(db_path) if db_path else _DEFAULT_DB
    if not path.exists():
        return []
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            "SELECT f.flavor_name, f.vcpus, f.ram_gb, p.hourly_price "
            "FROM flavors f LEFT JOIN prices p "
            "  ON p.resource_spec = f.flavor_name AND p.region = f.region "
            "  AND p.billing_mode = 'on_demand' "
            "WHERE f.region = ? AND f.perf_type = 'rds'",
            (region,),
        ).fetchall()
    finally:
        conn.close()
    return [(name, int(vcpus), float(ram_gb), hourly) for name, vcpus, ram_gb, hourly in rows]


def _arch_guardado(name: str, arch: str | None) -> str:
    """Arquitectura de un flavor leído del catálogo.

    Los catálogos scrapeados antes del fix de `flavor_resolver._arch` guardaron
    `ac7`/`ac8` (AMD, x86) como aarch64. Hasta que se re-scrapee, se corrige al
    leer: la familia `ac` nunca fue Kunpeng.
    """
    family = (name or "").split(".")[0].lower()
    if arch == "aarch64" and family.startswith("ac"):
        return "x86_64"
    return arch or "x86_64"


def catalog_available(db_path: str | Path | None = None,
                      region: str = "") -> bool:
    """True si hay flavors Y precios para la región en la DB."""
    path = Path(db_path) if db_path else _DEFAULT_DB
    if not path.exists():
        return False
    conn = sqlite3.connect(str(path))
    try:
        n_flavors = conn.execute(
            "SELECT COUNT(*) FROM flavors WHERE region = ?", (region,),
        ).fetchone()[0]
        n_prices = conn.execute(
            "SELECT COUNT(*) FROM prices WHERE region = ?", (region,),
        ).fetchone()[0]
    finally:
        conn.close()
    return n_flavors > 0 and n_prices > 0


def catalog_stats(db_path: str | Path | None = None) -> dict:
    """Estadísticas del catálogo para mostrar al usuario."""
    path = Path(db_path) if db_path else _DEFAULT_DB
    if not path.exists():
        return {"exists": False}
    conn = sqlite3.connect(str(path))
    try:
        stats = {"exists": True}
        for table in ("services", "resource_types", "specs", "prices", "flavors"):
            stats[table] = conn.execute(
                f"SELECT COUNT(*) FROM {table}",  # noqa: S608 — tabla hardcoded
            ).fetchone()[0]
        # Regiones cubiertas.
        stats["regions"] = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT region FROM prices ORDER BY region",
            ).fetchall()
        ]
    finally:
        conn.close()
    return stats
