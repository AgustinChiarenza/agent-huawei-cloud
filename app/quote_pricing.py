"""Precio de una línea de cotización: rating de BSS Intl, con fallback al catálogo.

Por qué BSS y no el catálogo estático: `data/ecsExport.json` sólo tiene precios
de **flavors de ECS**. No tiene discos (EVS) ni ancho de banda (EIP), que son
parte del paquete que cotiza la calculadora pública de Huawei. El rating de BSS
—`ListOnDemandResourceRatings` y `ListRateOnPeriodDetail`— es el mismo backend
que usa esa calculadora: cotiza cualquier servicio, devuelve la moneda oficial y
refleja el descuento de contrato de la cuenta. El catálogo queda como fallback
para cuando no hay credenciales conectadas, y sólo puede resolver el compute.

Cada línea cotizada declara con qué fuente se resolvió (`source`), igual que
`obs_billing` distingue BSS de CES. Una línea que no se pudo cotizar vuelve con
`amount=None` y un `error`: nunca vale 0 en silencio, porque un 0 se suma al
total y miente.

Los códigos de abajo (measure ids, period types, usage factors) NO son
adivinados: salen de los docstrings del propio SDK (`DemandProductInfo`,
`PeriodProductInfo`).
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from . import ecs_pricing

logger = logging.getLogger(__name__)

# --- Unidades de medida (SDK: DemandProductInfo.size_measure_id) ------------
MEASURE_MBPS = 15
MEASURE_GB = 17
MEASURE_UNIT = 14
MEASURE_HOUR = 4

# --- Tipo de período (SDK: PeriodProductInfo.period_type) -------------------
PERIOD_DAY = 0
PERIOD_MONTH = 2
PERIOD_YEAR = 3
PERIOD_HOUR = 4

# Horas/mes estándar de cloud (365*24/12). Mismo valor que usa cost_estimate.
HOURS_PER_MONTH = 730

# --- Spot -------------------------------------------------------------------
# El spot de Huawei NO tiene precio publicado: la calculadora marca cada flavor
# como "Dynamic Price Spot" (precio de mercado, como el spot de AWS), no expone
# un plan SPOT en su planList, el catálogo local no trae precio de spot y ni el
# SDK de ECS ni el rating de BSS tienen producto de spot. Verificado el
# 2026-10-16 contra la calculadora de la-south-2 (1.908 flavors).
#
# O sea: no hay nada que ratear. Cotizar spot es cotizar el on-demand y
# aplicarle el descuento acordado, que es un dato comercial y no técnico. Por
# eso vive en una constante configurable y queda escrito en cada línea: el que
# lee la planilla tiene que saber que ese número es una estimación con un
# factor, no un precio que devolvió Huawei.
SPOT_DISCOUNT = float(os.getenv("SPOT_DISCOUNT", "0.095"))

# --- Tipos de disco de sistema/datos (EVS) ---------------------------------
# El tipo de disco es una DIMENSIÓN DEL PRECIO, no un detalle: el mismo tamaño
# en GB cuesta distinto según el tipo. Por eso no hay default: si el que cotiza
# no elige, se le pregunta.
VOLUME_TYPES: dict[str, str] = {
    "SATA": "Common I/O (SATA)",
    "SAS": "High I/O (SAS)",
    "GPSSD": "General Purpose SSD",
    "GPSSD2": "General Purpose SSD V2",
    "SSD": "Ultra-high I/O (SSD)",
    "ESSD": "Extreme SSD",
    "ESSD2": "Extreme SSD V2",
}

# --- Mapa servicio → códigos de producto de BSS ----------------------------
# cloud_service_type sale de la tabla que ya usa obs_billing para nombrar los
# servicios en el breakdown de facturación.


@dataclass(frozen=True)
class ProductCodes:
    cloud_service_type: str
    resource_type: str
    usage_factor: str = "Duration"
    size_measure_id: int | None = None


# Una EIP son DOS productos facturables, no uno. Verificado contra el rating de
# BSS en la-south-2 (2026-09-09):
#
#   ip        hws.resource.type.ip        5_bgp    0.005/h  fija, no escala con
#                                                           el tamano: es por IP
#   bandwidth hws.resource.type.bandwidth 19_bgp   0.0167/Mbps/h, lineal
#                                                  (1/5/10/100 Mbps -> 0.0167/
#                                                   0.0835/0.167/1.67)
#
# Antes habia una sola entrada que cruzaba los dos: el resource_type del ancho
# de banda con el resource_spec de la IP. BSS devolvia "Can not find product
# 5_bgp" y —peor— el 400 tiraba abajo la cotizacion ENTERA, porque las lineas
# se ratean todas juntas en un request.
# Los resource_type de abajo se verificaron spec por spec contra el productInfo
# de la calculadora pública (2026-10-23, la-south-2): se buscó NUESTRO spec en
# la respuesta y se leyó el par (cloudServiceType, resourceType) que la propia
# calculadora le asigna. Diez estaban mal — ninguno existía en BSS — y ninguno
# se notaba offline, porque el catálogo machea sólo por resource_spec.
PRODUCTS: dict[str, ProductCodes] = {
    "ecs": ProductCodes("hws.service.type.ec2", "hws.resource.type.vm"),
    "evs": ProductCodes("hws.service.type.ebs", "hws.resource.type.volume",
                        size_measure_id=MEASURE_GB),
    "eip": ProductCodes("hws.service.type.vpc", "hws.resource.type.ip",
                        size_measure_id=MEASURE_UNIT),
    "eip_bw": ProductCodes("hws.service.type.vpc", "hws.resource.type.bandwidth",
                           size_measure_id=MEASURE_MBPS),
    # La licencia de Windows es un producto facturable separado del compute,
    # igual que la EIP son dos (IP + ancho de banda). El ECS va con sufijo
    # .linux (sólo compute) y la licencia va como línea propia. Así el Excel
    # muestra el desglose: compute por un lado, licencia por otro. Cuando el
    # OS es BYOL no se agrega: el cliente lleva su propia licencia.
    #
    # `hws.resource.type.windowslicense` no existe: no está en el menú de la
    # calculadora, ni en los resource_types que declaró BSS, ni en ninguna fila
    # con precio. Queda el único tipo de imagen que la calculadora declara para
    # ec2. Aun así la línea NO va a cotizar en la-south-2: ahí la calculadora
    # sólo ofrece flavors `.linux` y `.byol` —ningún `.windows`— y el catálogo de
    # BSS no tiene un solo spec `.windows` en las 13 regiones scrapeadas
    # (verificado 2026-10-23). `cloud_bill` ya cuenta con eso y la pliega sobre
    # la línea de ECS cuando vuelve sin precio.
    "windows_license": ProductCodes("hws.service.type.ec2",
                                    "hws.resource.type.vm.image"),
    # OBS (Object Storage) es como S3: el almacenamiento y el egress se facturan
    # por separado. El almacenamiento escala con GB/mes; el egress (tráfico
    # saliente a internet) escala con GB transferidos.
    "obs_storage": ProductCodes("hws.service.type.obs", "hws.resource.type.bucket",
                                size_measure_id=MEASURE_GB),
    "obs_bw": ProductCodes("hws.service.type.obs", "hws.resource.type.bandwidth",
                           size_measure_id=MEASURE_GB),
    # Productos de red: cada uno es instancia + datos procesados (dual-product,
    # mismo patrón que EIP). NAT, VPCEP y ER aparecen en toda migración de AWS.
    # Codes verificados contra la calculadora pública de Huawei (2026-09-14):
    # portal-intl.huaweicloud.com/api/calculator/.../productInfo
    "nat": ProductCodes("hws.service.type.natgateway", "hws.resource.type.natgateway",
                        size_measure_id=MEASURE_UNIT),
    "nat_data": ProductCodes("hws.service.type.natgateway", "hws.resource.type.natgateway",
                             size_measure_id=MEASURE_GB),
    "vpcep": ProductCodes("hws.service.type.vpc", "hws.resource.type.vpcep",
                          size_measure_id=MEASURE_UNIT),
    # El tráfico del endpoint no es un resource_type aparte: la calculadora
    # cobra ambos sobre `hws.resource.type.vpcep` y distingue por unidad de uso.
    "vpcep_data": ProductCodes("hws.service.type.vpc", "hws.resource.type.vpcep",
                               size_measure_id=MEASURE_GB),
    "er": ProductCodes("hws.service.type.er", "hws.resource.type.er.attachment",
                       size_measure_id=MEASURE_UNIT),
    "er_data": ProductCodes("hws.service.type.er", "hws.resource.type.er.traffic",
                            size_measure_id=MEASURE_GB),
    # Servicios gestionados: RDS (como RDS de AWS), ELB (como ELB), CCE (como EKS).
    # RDS es instancia + almacenamiento; ELB es instancia + datos; CCE es gestión
    # del cluster (los nodos son ECS y se cotizan aparte).
    # El resource_type de RDS depende del spec, no de la familia: `rds.mysql.*`
    # y `rds.pg.*` van por `.rds.vm` y `rds.mssql.spec.*` por `.rds.instance`.
    # Por eso `_resource_types()` lo resuelve desde el catálogo y lo de acá es
    # sólo el default. `hws.resource.type.rds` a secas NO existe en BSS.
    "rds": ProductCodes("hws.service.type.rds", "hws.resource.type.rds.vm"),
    "rds_storage": ProductCodes("hws.service.type.rds", "hws.resource.type.rdsstorage",
                                size_measure_id=MEASURE_GB),
    "elb": ProductCodes("hws.service.type.elb", "hws.resource.type.elbv2"),
    "elb_data": ProductCodes("hws.service.type.elb", "hws.resource.type.elbv2",
                             size_measure_id=MEASURE_GB),
    "cce": ProductCodes("hws.service.type.cce", "hws.resource.type.cce.cluster"),
    # FunctionGraph (equivalente de Lambda) y DataArts Studio (equivalente de
    # Athena/Glue). Precios de la calculadora pública (2026-09-14). BSS no los
    # ratea — el cotizador hace fallback a _KNOWN_PRICES del catálogo local.
    "functiongraph": ProductCodes("hws.service.type.functionstage",
                                  "hws.resource.type.functionstage"),
    "dataarts": ProductCodes("hws.service.type.dlg", "hws.resource.type.dayu"),
    # Servicios adicionales scrapeados de la calculadora pública (2026-09-14).
    # BSS no los ratea — el cotizador hace fallback a _KNOWN_PRICES.
    # DCS Redis (ElastiCache de AWS).
    "dcs": ProductCodes("hws.service.type.dcs", "hws.resource.type.dcs3"),
    # DDS MongoDB (DocumentDB de AWS).
    "dds": ProductCodes("hws.service.type.dds", "hws.resource.type.dds.vm"),
    # DMS Kafka (MSK de AWS).
    "dms_kafka": ProductCodes("hws.service.type.dms", "hws.resource.type.dms.platinum"),
    # DMS RabbitMQ (Amazon MQ de AWS).
    # Kafka y RabbitMQ comparten resource_type: el motor lo define el spec
    # (`dms.platinum.c6.kafka` vs `…c6.rabbitmq`), no el tipo de recurso.
    "dms_rabbitmq": ProductCodes("hws.service.type.dms",
                                 "hws.resource.type.dms.platinum"),
    # SFS Turbo (EFS de AWS) — precio por GB.
    "sfs": ProductCodes("hws.service.type.sfsturbo", "hws.resource.type.sfsturbo",
                        size_measure_id=MEASURE_GB),
    # WAF Cloud Mode (pricing compuesto: dominio + reglas + requests).
    "waf": ProductCodes("hws.service.type.waf", "hws.resource.type.waf"),
    # WAF Dedicated Instance (precio por instancia/hora, no Cloud Mode).
    # El resource_type era `.waf`, el mismo que cloud mode: la calculadora le
    # asigna `.waf.instance` a `waf.instance.professional` ($0.79/h). Como el
    # spec no tenía ninguna fila rateada por BSS, el mapeo nunca se probó.
    "waf_dedicated": ProductCodes("hws.service.type.waf",
                                  "hws.resource.type.waf.instance"),
    # API Gateway dedicado. Era `.apig`, que no existe: los specs son los tiers
    # (BASIC/PROFESSIONAL/ENTERPRISE/PLATINUM) y van por `.apig.instance`.
    "apig": ProductCodes("hws.service.type.apig",
                         "hws.resource.type.apig.instance"),
    # ModelArts (SageMaker de AWS).
    "modelarts": ProductCodes("hws.service.type.modelarts", "hws.resource.type.modelarts"),
    # GaussDB (Aurora de AWS).
    "gaussdb": ProductCodes("hws.service.type.gaussdb", "hws.resource.type.gaussdb.vm"),
    # GeminiDB (DynamoDB de AWS).
    "geminidb": ProductCodes("hws.service.type.nosql", "hws.resource.type.nosql.vm"),
    # Cloud Search (OpenSearch de AWS). El servicio es `ess`, no `cloudsearch`:
    # ese nombre no existe en la calculadora ni en BSS.
    "css": ProductCodes("hws.service.type.ess", "hws.resource.type.ess.vm"),
    "css_storage": ProductCodes("hws.service.type.ess", "hws.resource.type.ess.volume",
                                size_measure_id=MEASURE_GB),
    # DIS (Kinesis de AWS) — precio por partición/h.
    "dis": ProductCodes("hws.service.type.dis", "hws.resource.type.dis"),
    # DLI (Athena de AWS) — precio por GB escaneado.
    "dli": ProductCodes("hws.service.type.uquery", "hws.resource.type.uquery.scan",
                        size_measure_id=MEASURE_GB),
    # LTS (CloudWatch Logs de AWS) — precio por GB.
    "lts": ProductCodes("hws.service.type.lts", "hws.resource.type.lts.logstorage",
                        size_measure_id=MEASURE_GB),
    # KMS (Key Management Service).
    "kms": ProductCodes("hws.service.type.kms", "hws.resource.type.kms"),
    # MRS (EMR de AWS). El servicio se llama `bigdata`: los nodos son flavors
    # con sufijo `.bigdata` y se ratean contra ese servicio, no contra `mrs`.
    "mrs": ProductCodes("hws.service.type.bigdata", "hws.resource.type.bigdata"),
    # DRS (Database Migration Service de AWS).
    "drs": ProductCodes("hws.service.type.drs", "hws.resource.type.drs.vm"),
    # VPN Gateway.
    "vpn_gateway": ProductCodes("hws.service.type.vpn",
                                "hws.resource.type.vpnconnection"),
    # CBR (Cloud Backup and Recovery — AWS Backup). Precio por GB almacenado.
    "cbr": ProductCodes("hws.service.type.cbr", "hws.resource.type.cbr.vault",
                        size_measure_id=MEASURE_GB),
    # --- Servicios adicionales de la calculadora pública (2026-09-14, lote 2) ---
    # CDN (CloudFront de AWS) — precio por GB transferido.
    "cdn": ProductCodes("hws.service.type.cdn", "hws.resource.type.cdn",
                        size_measure_id=MEASURE_GB),
    # Global Accelerator (AWS Global Accelerator) — precio por GB transferido.
    # El spec que cotizamos (`traffic.ietomex1`) es tráfico, no la instancia del
    # acelerador: su resource_type es `traffic`. `accelerator` existe, pero es
    # otro producto y con ese par el spec no se encuentra.
    "ga": ProductCodes("hws.service.type.ga", "hws.resource.type.traffic",
                       size_measure_id=MEASURE_GB),
    # Workspace (WorkSpaces de AWS) — escritorio VDI por hora.
    "workspace": ProductCodes("hws.service.type.vdi", "hws.resource.type.workspace.desktop"),
    # EventGrid (EventBridge de AWS) — precio por evento.
    "eg": ProductCodes("hws.service.type.eg", "hws.resource.type.eventgrid"),
    # HSS (Host Security Service — Inspector de AWS) — precio por servidor/hora.
    "hss": ProductCodes("hws.service.type.hss", "hws.resource.type.hss"),
    # SDRS (Business Recovery Service — AWS DR) — precio por hora.
    "sdrs": ProductCodes("hws.service.type.sdrs", "hws.resource.type.hdrsinst"),
    # APM (Application Performance Management — CloudWatch APM de AWS).
    "apm": ProductCodes("hws.service.type.apm", "hws.resource.type.apm2.instance"),
    # CDM (Cloud Data Migration — AWS DMS) — precio por hora.
    "cdm": ProductCodes("hws.service.type.cdm", "hws.resource.type.cdm.vm"),
    # CFW (Cloud Firewall — AWS Network Firewall) — precio por hora.
    "cfw": ProductCodes("hws.service.type.cfw", "hws.resource.type.cfw"),
    # ServiceStage (Elastic Beanstalk de AWS) — precio por instancia/hora.
    "servicestage": ProductCodes("hws.service.type.servicestage", "hws.resource.type.servicestage"),
    # Image Recognition (Rekognition de AWS) — precio por API call.
    "image_rec": ProductCodes("hws.service.type.irs", "hws.resource.type.irs.api"),
    # CBS (Conversational Bot Service — Lex de AWS) — precio por bot/hora.
    "cbs": ProductCodes("hws.service.type.cbs", "hws.resource.type.cbs.bot"),
    # DDM (Distributed Database Middleware — AWS DDB) — precio por nodo/hora.
    "ddm": ProductCodes("hws.service.type.ddm", "hws.resource.type.ddm"),
    # VOD (Video on Demand — Elemental MediaConvert de AWS) — precio por GB.
    "vod": ProductCodes("hws.service.type.vod", "hws.resource.type.vod.cdn.bandwidth",
                        size_measure_id=MEASURE_GB),
    # DES (Data Express Service — DataSync de AWS) — precio por hora.
    "des": ProductCodes("hws.service.type.des", "hws.resource.type.des"),
    # --- Servicios de la calculadora pública (2026-10-23, lote 3) -------------
    # Los carga `scrape_calculator.py` al catálogo local, con precio y —cuando
    # el servicio se dimensiona por vCPU/RAM— flavors para el resolver. Los
    # cinco facturan por duración, así que `unit_price` es por hora y el mensual
    # sale de HOURS_PER_MONTH como en el resto.
    #
    # TaurusDB (Aurora MySQL de AWS): instancia + volumen, igual que RDS.
    "taurusdb": ProductCodes("hws.service.type.taurus",
                             "hws.resource.type.taurus.vm"),
    "taurusdb_storage": ProductCodes("hws.service.type.taurus",
                                     "hws.resource.type.taurus.volume",
                                     size_measure_id=MEASURE_GB),
    # RDS for MariaDB (RDS MariaDB de AWS).
    "mariadb": ProductCodes("hws.service.type.rdsformariadb",
                            "hws.resource.type.rdsformariadb.vm"),
    "mariadb_storage": ProductCodes("hws.service.type.rdsformariadb",
                                    "hws.resource.type.rdsformariadb.volume",
                                    size_measure_id=MEASURE_GB),
    # Enterprise Switch: se dimensiona por ancho de banda y pps, no por vCPU,
    # así que no entra en `flavors` — sólo tiene precio por instancia/hora.
    "esw": ProductCodes("hws.service.type.esw",
                        "hws.resource.type.esw.instance"),

    # --- Calculadora pública, lote 2 (2026-10-23) ----------------------------
    # Del censo completo del menú (105 urlPaths, 50 con ONDEMAND por duración)
    # salieron 39 pares sin cubrir; estos 13 son los que facturan por hora con
    # una unidad determinable. Los otros 26 están en el docstring de
    # `scrape_calculator` con el motivo de cada uno.
    # DWS (Redshift de AWS) — 30 specs con vCPU/RAM.
    "dws": ProductCodes("hws.service.type.dws", "hws.resource.type.dws.vm"),
    "dws_storage": ProductCodes("hws.service.type.dws",
                                "hws.resource.type.dws.volume",
                                size_measure_id=MEASURE_GB),
    # RDS Proxy (RDS Proxy de AWS).
    "rds_proxy": ProductCodes("hws.service.type.rds",
                              "hws.resource.type.rds.proxy"),
    # CSE (Cloud Service Engine) — registro de microservicios, ~Cloud Map.
    "cse": ProductCodes("hws.service.type.cse", "hws.resource.type.cse.engine"),
    # NAT privado: producto distinto del NAT público, mismo cloudServiceType.
    "nat_private": ProductCodes("hws.service.type.natgateway",
                                "hws.resource.type.privatenat"),
    # MAS (Multi-Active), por conexión.
    "mas": ProductCodes("hws.service.type.mas", "hws.resource.type.mas.dcg"),
    # La instancia del Global Accelerator. `ga` es el tráfico: son los dos
    # productos de GA, igual que la EIP es IP + ancho de banda.
    "ga_accelerator": ProductCodes("hws.service.type.ga",
                                   "hws.resource.type.accelerator"),
    # Volúmenes de servicios que ya cotizábamos sin su storage.
    "dds_storage": ProductCodes("hws.service.type.dds",
                                "hws.resource.type.dds.volume",
                                size_measure_id=MEASURE_GB),
    "gaussdb_storage": ProductCodes("hws.service.type.gaussdb",
                                    "hws.resource.type.gaussdb.volume",
                                    size_measure_id=MEASURE_GB),
    "geminidb_storage": ProductCodes("hws.service.type.nosql",
                                     "hws.resource.type.nosql.volume",
                                     size_measure_id=MEASURE_GB),
    "modelarts_storage": ProductCodes("hws.service.type.modelarts",
                                      "hws.resource.type.modelarts.volume",
                                      size_measure_id=MEASURE_GB),
    "workspace_storage": ProductCodes("hws.service.type.vdi",
                                      "hws.resource.type.workspace.volume",
                                      size_measure_id=MEASURE_GB),
    # Snapshot de EVS (snapshot de EBS). Es por GB: $6.51e-05/GB-h son
    # $0.0475/GB-mes, que es el precio de lista del snapshot standard.
    "evs_snapshot": ProductCodes("hws.service.type.ebs",
                                 "hws.resource.type.snapshot",
                                 size_measure_id=MEASURE_GB),
}


@dataclass
class QuoteLine:
    """Una línea del paquete a cotizar.

    `kind` es la clave de PRODUCTS. `spec` es el resource_spec de BSS: el flavor
    para ECS (`s6.large.2.linux`), el tipo de disco para EVS (`GPSSD`), el tipo
    de ancho de banda para EIP (`19_bgp`). `size` es el tamaño lineal — GB para
    disco, Mbps para banda — y va en None para el compute, que no es lineal.

    `status` clasifica la línea para la reconciliación: QUOTED (precio Huawei
    obtenido), PASSTHROUGH (sin cotizar, se copia el costo de origen) o
    NOT_COVERED (sin mapeo definido — es distinto de passthrough: acá no hay
    equivalente siquiera). `source_cost` es lo que esa misma línea costaba en
    la factura de origen, para poder calcular delta y coverage. `arch` es la
    arquitectura del flavor (x86_64 / aarch64) para detectar mismatch.
    """
    kind: str
    spec: str
    region: str
    qty: int = 1
    size: int | None = None
    label: str = ""
    availability_zone: str | None = None
    # A qué servidor del inventario pertenece la línea. Vacío cuando se cotiza
    # un paquete suelto; con nombre cuando la cotización es de una infra entera
    # y hay que poder decir cuánto sale CADA máquina, no sólo el total.
    group: str = ""

    # Resultado del rating (lo llena el pricer).
    unit_price: float | None = None
    amount: float | None = None
    official_amount: float | None = None
    currency: str | None = None
    source: str | None = None
    error: str | None = None
    # Nota informativa (no es un error): p. ej. "asked 16 vCPU — quoted 32" o
    # la salvedad del flavor. El export muestra error y note; el total no se ve
    # afectado. Separado de error para no mezclar "no se pudo precioar" con
    # "se cotizó pero sobredimensiona".
    note: str = ""
    # Referencia al renglón del inventario de origen (p. ej. "row 3"). Vacío
    # cuando se cotiza un paquete suelto sin inventario.
    source_ref: str = ""
    # Reconciliación: clasifica la línea para el Excel de 3 hojas.
    status: str = ""           # "" | "QUOTED" | "PASSTHROUGH" | "NOT_COVERED"
    source_cost: float = 0.0   # Costo original de esta línea en la factura de origen.
    arch: str = ""             # Arquitectura del flavor: "x86_64" | "aarch64"
    # Con qué modo se rateó ESTA línea (lo pone `price_package`). Un inventario
    # puede mezclar servidores prepagos y por demanda: la cotización entera
    # queda "mixed" y sin esto el Excel no puede decir cuál es cuál, ni si
    # el importe de la fila es de 730 horas o de un año. "" = el de la
    # cotización (snapshots viejos).
    billing_mode: str = ""
    period_type: int | None = None
    period_num: int | None = None

    @property
    def line_id(self) -> str:
        # Incluye qty: dos líneas con mismo kind/spec/size pero distinta qty
        # son líneas distintas y sin qty colisionan en dedup.
        return f"{self.kind}-{self.spec}-{self.size or 0}-x{self.qty}"


@dataclass
class QuoteResult:
    """Paquete cotizado. Los totales van POR MONEDA y POR STATUS: sumar USD con
    CNY da un número que no significa nada, y mezclar cotizado con passthrough
    hace que el total del Excel se lea como "lo que costaría en Huawei" cuando
    gran parte es literalmente el precio de AWS.

    `totals` es el total por moneda de TODAS las líneas (compat hacia atrás).
    Los tres separados los llena `cloud_bill.quote_items` después de clasificar
    cada línea con `status`."""
    lines: list[QuoteLine] = field(default_factory=list)
    totals: dict[str, float] = field(default_factory=dict)
    billing_mode: str = "on_demand"
    period_type: int | None = None
    period_num: int | None = None
    source: str = "bss"
    warnings: list[str] = field(default_factory=list)
    # Totales separados por status — el Excel los muestra en tres filas distintas.
    quoted_totals: dict[str, float] = field(default_factory=dict)
    passthrough_totals: dict[str, float] = field(default_factory=dict)
    not_covered_totals: dict[str, float] = field(default_factory=dict)
    # % de la factura efectivamente cotizado contra Huawei.
    coverage_pct: float = 0.0

    @property
    def priced(self) -> list[QuoteLine]:
        return [ln for ln in self.lines if ln.amount is not None]

    @property
    def unpriced(self) -> list[QuoteLine]:
        return [ln for ln in self.lines if ln.amount is None]


def period_label(billing_mode: str, period_type: int | None = None,
                 period_num: int = 1) -> str:
    """Como se llama el importe de una linea/total en ESTE modo.

    El `amount` de una cotizacion prepaga es el total DEL PERIODO contratado,
    no un mensual: en prepago anual BSS devuelve el precio del año. Rotularlo
    "Monthly" —como se hacia— es un numero bien con una etiqueta que miente, y
    en un documento que se le manda a un cliente eso es peor que no ponerlo.
    """
    if billing_mode != "prepaid" or period_type is None:
        return "Monthly"
    unidad = "year" if period_type == PERIOD_YEAR else "month"
    if period_num == 1:
        return f"Per {unidad}"
    return f"Per {period_num} {unidad}s"


def compute_totals(lines: list[QuoteLine]) -> dict[str, float]:
    """Total por moneda. Una línea sin precio no entra: no vale 0."""
    # Acumular sin redondear y redondear al final: round en cada suma
    # acumula error de redondeo (0.01 por línea, ~0.30 en 30 líneas).
    out: dict[str, float] = {}
    for ln in lines:
        if ln.amount is None:
            continue
        cur = ln.currency or "?"
        out[cur] = out.get(cur, 0.0) + ln.amount
    return {cur: round(v, 2) for cur, v in out.items()}


def compute_totals_by_status(lines: list[QuoteLine]) -> tuple[
    dict[str, float], dict[str, float], dict[str, float]
]:
    """Totales separados por status: (quoted, passthrough, not_covered).

    El Excel muestra tres totales distintos, nunca uno solo que mezcle cotizado
    con passthrough — eso hacía que el total se leyera como "lo que costaría en
    Huawei" cuando el 66% era literalmente el precio de AWS.
    """
    # Acumular sin redondear y redondear al final (mismo motivo que compute_totals).
    quoted: dict[str, float] = {}
    passthrough: dict[str, float] = {}
    not_covered: dict[str, float] = {}
    for ln in lines:
        if ln.amount is None:
            continue
        cur = ln.currency or "?"
        if ln.status == "QUOTED":
            quoted[cur] = quoted.get(cur, 0.0) + ln.amount
        elif ln.status == "PASSTHROUGH":
            passthrough[cur] = passthrough.get(cur, 0.0) + ln.amount
        elif ln.status == "NOT_COVERED":
            not_covered[cur] = not_covered.get(cur, 0.0) + ln.amount
        else:
            # Sin status (cotización vieja o sin reconciliación): va a quoted.
            quoted[cur] = quoted.get(cur, 0.0) + ln.amount
    return (
        {c: round(v, 2) for c, v in quoted.items()},
        {c: round(v, 2) for c, v in passthrough.items()},
        {c: round(v, 2) for c, v in not_covered.items()},
    )


# ---------------------------------------------------------------------------
# Rating vía BSS Intl — el backend de la calculadora pública.
# Las llamadas del SDK son SÍNCRONAS: quien las use desde una ruta async las
# despacha con `deps.run_sync`, igual que el resto de la capa de observabilidad.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Caché de ratings de BSS
# ---------------------------------------------------------------------------
#
# El rating de BSS es lento (~1-2 s por request) y tiene rate limit por cuenta.
# Cotizar dos veces la misma infra —o cotizar 20 máquinas que comparten flavor,
# disco y EIP— repetía exactamente los mismos productos contra BSS. Acá se
# guarda el precio por producto rateado con éxito, así la segunda vez ni se
# arma el request. Mismo patrón que el caché de flavors de `flavor_resolver`:
# dict de módulo + Lock + TTL.
#
# La key lleva la huella de la cuenta: `amount` incluye descuentos comerciales
# del tenant, así que el precio de una cuenta no sirve para otra (sólo
# `official_website_amount` sería compartible, y no vale la pena la
# distinción). Un rating fallido NO se cachea: el error puede ser transitorio.
_RATING_TTL_SEGUNDOS = float(os.getenv("BSS_RATING_CACHE_TTL", str(6 * 3600)))
_rating_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}
_rating_lock = Lock()
# Los campos que llena el pricer y que hay que restaurar desde el caché.
_CAMPOS_RATING = ("unit_price", "amount", "official_amount", "currency", "source")


def _rating_key(ln: QuoteLine, modo: str, period_type: int | None = None,
                period_num: int | None = None) -> tuple | None:
    """Key del caché para una línea. None si no se puede identificar la cuenta:
    sin huella el caché mezclaría precios de tenants distintos, mejor no cachear."""
    try:
        from . import obs_client

        huella = obs_client.account_fingerprint()
    except Exception:  # noqa: BLE001 — sin cuenta no hay caché, no es un error
        return None
    return (huella, modo, period_type, period_num, ln.kind, ln.spec, ln.region,
            ln.availability_zone, ln.size, ln.qty)


def _rating_desde_cache(key: tuple | None) -> dict[str, Any] | None:
    if key is None:
        return None
    with _rating_lock:
        hit = _rating_cache.get(key)
        if hit is None:
            return None
        ts, valores = hit
        if time.monotonic() - ts >= _RATING_TTL_SEGUNDOS:
            _rating_cache.pop(key, None)
            return None
        return valores


def _rating_guardar(key: tuple | None, ln: QuoteLine) -> None:
    """Guarda el rating de una línea. Sólo si BSS devolvió un importe."""
    if key is None or ln.amount is None or ln.error:
        return
    with _rating_lock:
        _rating_cache[key] = (time.monotonic(), {c: getattr(ln, c) for c in _CAMPOS_RATING})


def _aplicar_rating(ln: QuoteLine, valores: dict[str, Any]) -> None:
    for c, v in valores.items():
        setattr(ln, c, v)


def clear_rating_cache() -> None:
    """Para tests y para forzar un re-rating (p. ej. tras un cambio de cuenta)."""
    with _rating_lock:
        _rating_cache.clear()


def _separar_cacheadas(lines: list[QuoteLine], modo: str, period_type: int | None = None,
                       period_num: int | None = None) -> tuple[list[QuoteLine], list[tuple | None]]:
    """Llena desde el caché las líneas que ya tienen precio y devuelve las que
    hay que ratear en vivo, junto con su key (para guardarlas después)."""
    a_ratear: list[QuoteLine] = []
    keys: list[tuple | None] = []
    for ln in lines:
        key = _rating_key(ln, modo, period_type, period_num)
        valores = _rating_desde_cache(key)
        if valores is not None:
            _aplicar_rating(ln, valores)
            continue
        a_ratear.append(ln)
        keys.append(key)
    if len(a_ratear) < len(lines):
        logger.info("quote: %d líneas rateadas desde el caché de BSS", len(lines) - len(a_ratear))
    return a_ratear, keys


def _resource_types(lines: list[QuoteLine]) -> dict[tuple[str, str], str]:
    """Mapa (región, spec) -> resource_type según lo que BSS contestó.

    `PRODUCTS` declara un resource_type por **familia**, pero BSS lo resuelve
    por **spec**, y en RDS no coinciden: `rds.mysql.*` va por
    `hws.resource.type.rds.vm` y `rds.mssql.spec.*` por
    `hws.resource.type.rds.instance`. Un solo ProductCodes no puede expresar
    las dos, así que el tipo se resuelve acá y PRODUCTS queda como default
    para los specs que el catálogo no conoce.

    Un resource_type inexistente devuelve 400 "Can not find product": esa línea
    queda sin precio —o cae al catálogo, que fuera del compute no la tiene— y el
    lote entero se re-ratea línea por línea, así que una sola línea mal mapeada
    cuesta N requests a BSS en vez de 1.
    """
    from .bss_catalog import load_resource_types

    out: dict[tuple[str, str], str] = {}
    for region in {ln.region for ln in lines if ln.region}:
        for spec, rt in load_resource_types(region=region).items():
            out[(region, spec)] = rt
    return out


def _demand_product_infos(lines: list[QuoteLine]) -> list[Any]:
    """Arma los DemandProductInfo. El `id` es la clave de correlación: la
    respuesta devuelve un rating por producto y se machea por ese id."""
    from huaweicloudsdkbssintl.v2 import DemandProductInfo

    tipos = _resource_types(lines)
    out = []
    for i, ln in enumerate(lines):
        codes = PRODUCTS.get(ln.kind)
        if not codes:
            ln.error = f"unknown service: {ln.kind}"
            continue
        out.append(DemandProductInfo(
            id=str(i),
            cloud_service_type=codes.cloud_service_type,
            resource_type=tipos.get((ln.region, ln.spec)) or codes.resource_type,
            resource_spec=ln.spec,
            region=ln.region,
            available_zone=ln.availability_zone,
            resource_size=ln.size,
            size_measure_id=codes.size_measure_id if ln.size is not None else None,
            usage_factor=codes.usage_factor,
            usage_value=1,           # 1 hora: el precio unitario horario
            usage_measure_id=MEASURE_HOUR,
            subscription_num=ln.qty,
        ))
    return out


def _period_product_infos(lines: list[QuoteLine], period_type: int, period_num: int) -> list[Any]:
    """Idem para prepago (mensual/anual)."""
    from huaweicloudsdkbssintl.v2 import PeriodProductInfo

    tipos = _resource_types(lines)
    out = []
    for i, ln in enumerate(lines):
        codes = PRODUCTS.get(ln.kind)
        if not codes:
            ln.error = f"unknown service: {ln.kind}"
            continue
        out.append(PeriodProductInfo(
            id=str(i),
            cloud_service_type=codes.cloud_service_type,
            resource_type=tipos.get((ln.region, ln.spec)) or codes.resource_type,
            resource_spec=ln.spec,
            region=ln.region,
            available_zone=ln.availability_zone,
            resource_size=ln.size,
            size_measure_id=codes.size_measure_id if ln.size is not None else None,
            period_type=period_type,
            period_num=period_num,
            subscription_num=ln.qty,
        ))
    return out


def _bss_error(e: Exception) -> str:
    """Saca el motivo legible de un ClientRequestException de BSS.

    El `str(e)` trae el JSON crudo con request_id y la URL interna del servicio.
    Lo que le sirve a quien cotiza es "Can not find product 5_bgp", no eso.
    """
    m = re.search(r'"error_msg":"([^"]+)"', str(e))
    if m:
        return m.group(1)
    m = re.search(r"error_msg:([^,}]+)", str(e))
    msg = (m.group(1).strip() if m else f"{type(e).__name__}: {e}")
    return msg[:200] + ("…" if len(msg) > 200 else "")


def _rate_demand_batch(c: Any, region: str, lines: list[QuoteLine]) -> tuple[bool, str]:
    """Ratea estas líneas en UN request. (ok, motivo del fallo)."""
    from huaweicloudsdkbssintl.v2 import (
        ListOnDemandResourceRatingsRequest,
        RateOnDemandReq,
    )

    from . import obs_client

    # Lo que ya está en caché no viaja a BSS. Si no queda nada, no hay request.
    lines, keys = _separar_cacheadas(lines, "on_demand")
    if not lines:
        return True, ""
    infos = _demand_product_infos(lines)
    if not infos:
        return False, "no rateable items"
    try:
        resp = c.list_on_demand_resource_ratings(ListOnDemandResourceRatingsRequest(
            body=RateOnDemandReq(project_id=obs_client.project_id(region),
                                 product_infos=infos)))
    except Exception as e:  # noqa: BLE001 — el motivo se propaga al llamador
        return False, _bss_error(e)

    currency = getattr(resp, "currency", None)
    results = getattr(resp, "product_rating_results", None) or []
    by_id = {str(getattr(r, "id", "")): r for r in results}

    for i, ln in enumerate(lines):
        r = by_id.get(str(i))
        if r is None:
            ln.error = ln.error or "BSS returned no price for this item"
            continue
        hourly = _as_float(getattr(r, "amount", None))
        ln.unit_price = hourly
        ln.amount = round(hourly * HOURS_PER_MONTH, 2) if hourly is not None else None
        official = _as_float(getattr(r, "official_website_amount", None))
        ln.official_amount = round(official * HOURS_PER_MONTH, 2) if official is not None else None
        ln.currency = currency
        ln.source = "bss"
        if ln.amount is None:
            ln.error = "BSS returned an empty price"
        _rating_guardar(keys[i], ln)
    return True, ""


def _rate_from_catalog_db(lines: list[QuoteLine], region: str,
                          billing_mode: str = "on_demand") -> list[QuoteLine]:
    """Ratea líneas desde el catálogo local (SQLite). Devuelve las que no encontró.

    Las líneas que encuentra se llenan in-place con unit_price, amount, currency.
    Las que no encuentran se devuelven para fallback a BSS en vivo.

    Sólo ratea on-demand: el catálogo DB tiene precios horarios on-demand. Para
    reserved/prepaid, devolver todo sin ratear — `rate_from_catalog` (que sí
    conoce el modo) se encarga después.
    """
    if billing_mode != "on_demand":
        return list(lines)
    try:
        from . import bss_catalog
        if not bss_catalog.catalog_available(region=region):
            return list(lines)
        prices = bss_catalog.load_prices(region=region)
    except Exception as e:  # noqa: BLE001 — si la DB falla, fallback a BSS
        logger.debug("catalog DB no disponible para rating: %s", e)
        return list(lines)

    if not prices:
        return list(lines)

    restantes: list[QuoteLine] = []
    rated = 0
    for ln in lines:
        # El spec de la línea es el resource_spec de BSS (ej: s6.large.2.linux, GPSSD).
        # Para ECS, el spec puede tener sufijo de OS (.linux, .windows) — probar
        # primero el spec completo y luego sin sufijo.
        entry = prices.get(ln.spec)
        if entry is None and "." in ln.spec:
            # s6.large.2.linux → s6.large.2 (el flavor sin OS)
            base = ln.spec.rsplit(".", 1)[0]
            entry = prices.get(base)
            if entry is None:
                # El precio del compute es el mismo independientemente del OS —
                # la licencia de Windows va como línea separada. Si la DB sólo
                # tiene .linux (lo normal), usar ese precio para .windows también.
                entry = prices.get(f"{base}.linux")
        if entry is None:
            restantes.append(ln)
            continue
        hourly_unit, currency = entry
        # El precio de la DB es por 1 unidad (1 instancia, 1 GB, 1 Mbps).
        # El total horario incluye qty y size.
        # size=0 es válido (p. ej. un disco de 0 GB). `0 or 1` da 1 y cotiza
        # como si tuviera size=1 — infla el precio. Distinguir None de 0.
        multiplier = ln.qty * (ln.size if ln.size is not None else 1)
        ln.unit_price = hourly_unit * multiplier
        ln.amount = round(ln.unit_price * HOURS_PER_MONTH, 2)
        ln.currency = currency
        ln.source = "catalog_db"
        rated += 1
    if rated:
        logger.info("Rateadas %d líneas desde DB local", rated)
    return restantes


def rate_on_demand(lines: list[QuoteLine], region: str, client: Any = None,
                   billing_mode: str = "on_demand") -> bool:
    """Cotiza pay-per-use. Llena las líneas in-place. True si BSS respondió.

    El `amount` que devuelve BSS es por la unidad de uso pedida (1 hora), así
    que la línea guarda el precio horario y el mensual se deriva con
    HOURS_PER_MONTH — el mismo criterio que ya usa `cost_estimate`.

    BSS ratea todas las líneas en un request, y si UNA trae un producto que no
    conoce responde 400 y no cotiza ninguna. Eso convertia un spec equivocado en
    una cotización entera mal: contra la cuenta real, un `5_bgp` invalido hacia
    que ECS y los discos —que BSS SI sabia cotizar— cayeran al catalogo offline,
    que solo tiene precios de computo. Por eso, si el lote falla, se ratea linea
    por linea: la mala queda marcada con el motivo de BSS y las demas conservan
    su precio real. Son N requests en vez de 1, pero solo en el camino de error.

    Si hay catálogo local (data/bss_catalog.db), ratea de ahí — sin llamar a BSS.
    Las líneas que no estén en la DB caen a BSS en vivo (fallback individual).
    """
    # Intentar ratear del catálogo local primero.
    restantes = _rate_from_catalog_db(lines, region, billing_mode=billing_mode)
    if not restantes:
        return any(ln.amount is not None for ln in lines)
    # Las que no se pudieron ratear de la DB van a BSS en vivo.
    lines = restantes

    try:
        from . import obs_client

        c = client or obs_client.bss_client()
    except Exception as e:  # noqa: BLE001 — sin cliente no hay BSS
        logger.warning("quote: no se pudo crear el cliente de BSS: %s", e)
        return False

    ok, motivo = _rate_demand_batch(c, region, lines)
    if ok:
        return True
    if len(lines) <= 1:
        logger.warning("quote: rating on-demand de BSS falló: %s", motivo)
        if lines:
            lines[0].error = motivo
            lines[0].source = "bss"
        return False

    logger.warning("quote: el lote de BSS falló (%s); se ratea línea por línea", motivo)
    alguna = False
    for ln in lines:
        ok_ln, motivo_ln = _rate_demand_batch(c, region, [ln])
        if ok_ln:
            alguna = True
        else:
            ln.error = motivo_ln
            ln.source = "bss"
    return alguna


def _rate_period_batch(c: Any, region: str, lines: list[QuoteLine],
                       period_type: int, period_num: int) -> tuple[bool, str]:
    """Ratea estas líneas en UN request de prepago. (ok, motivo del fallo)."""
    from huaweicloudsdkbssintl.v2 import (
        ListRateOnPeriodDetailRequest,
        RateOnPeriodReq,
    )

    from . import obs_client

    lines, keys = _separar_cacheadas(lines, "period", period_type, period_num)
    if not lines:
        return True, ""
    infos = _period_product_infos(lines, period_type, period_num)
    if not infos:
        return False, "no rateable items"
    try:
        resp = c.list_rate_on_period_detail(ListRateOnPeriodDetailRequest(
            body=RateOnPeriodReq(project_id=obs_client.project_id(region),
                                 product_infos=infos)))
    except Exception as e:  # noqa: BLE001 — el motivo se propaga al llamador
        return False, _bss_error(e)

    currency = getattr(resp, "currency", None)
    official = getattr(resp, "official_website_rating_result", None)
    results = getattr(official, "product_rating_results", None) or []
    by_id = {str(getattr(r, "id", "")): r for r in results}

    for i, ln in enumerate(lines):
        r = by_id.get(str(i))
        if r is None:
            ln.error = ln.error or "BSS returned no price for this item"
            continue
        amount = _as_float(getattr(r, "amount", None))
        if amount is None:
            amount = _as_float(getattr(r, "official_website_amount", None))
        ln.amount = amount
        ln.official_amount = _as_float(getattr(r, "official_website_amount", None))
        ln.currency = currency
        ln.source = "bss"
        if ln.amount is None:
            ln.error = "BSS returned an empty price"
        _rating_guardar(keys[i], ln)
    return True, ""


def rate_on_period(lines: list[QuoteLine], region: str, period_type: int,
                   period_num: int, client: Any = None) -> bool:
    """Cotiza prepago (mensual/anual). Llena las líneas in-place.

    Mismo aislamiento que en on-demand: el rating por período también ratea todo
    junto y también responde 400 entero si un producto no existe en la región.
    """
    try:
        from . import obs_client

        c = client or obs_client.bss_client()
    except Exception as e:  # noqa: BLE001
        logger.warning("quote: no se pudo crear el cliente de BSS: %s", e)
        return False

    ok, motivo = _rate_period_batch(c, region, lines, period_type, period_num)
    if ok:
        return True
    if len(lines) <= 1:
        logger.warning("quote: rating por período de BSS falló: %s", motivo)
        if lines:
            lines[0].error = motivo
            lines[0].source = "bss"
        return False

    logger.warning("quote: el lote de prepago falló (%s); se ratea línea por línea", motivo)
    alguna = False
    for ln in lines:
        ok_ln, motivo_ln = _rate_period_batch(c, region, [ln], period_type, period_num)
        if ok_ln:
            alguna = True
        else:
            ln.error = motivo_ln
            ln.source = "bss"
    return alguna


def _as_float(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    # Negativos son válidos: créditos, ajustes, refunds. Antes se descartaban
    # silenciosamente (f >= 0) y se perdían líneas de la factura.
    return f


# ---------------------------------------------------------------------------
# Fallback offline: catálogo estático.
# Sólo resuelve COMPUTE. El export no tiene precios de disco ni de banda, así
# que esas líneas vuelven sin precio y con el motivo escrito — no en 0, que se
# sumaría al total y daría una cotización barata y falsa.
# ---------------------------------------------------------------------------

_CATALOG_ONLY_COMPUTE = (
    "The offline catalog has no prices for this service (ECS flavors only) — "
    "connect Huawei credentials to price it with BSS rating."
)


def _flavor_pelado(spec: str) -> str:
    """El flavor sin el sufijo de imagen. El catálogo indexa por flavor pelado;
    el resource_spec de BSS trae `.linux`/`.windows`/`.byol` pegado."""
    for suf in (".linux", ".windows", ".byol"):
        if spec.lower().endswith(suf):
            return spec[: -len(suf)]
    return spec


def rate_from_catalog(lines: list[QuoteLine], billing_mode: str = "on_demand",
                      period_type: int | None = None, period_num: int = 1) -> None:
    """Cotiza con `ecs_pricing`. Llena in-place. Nunca falla: marca lo que no puede."""
    for ln in lines:
        # Si catalog_db o BSS ya priceó esta línea, no pisar el precio.
        if ln.amount is not None:
            continue
        if ln.kind != "ecs":
            ln.error = _CATALOG_ONLY_COMPUTE
            ln.source = "catalog"
            continue
        flavor = _flavor_pelado(ln.spec)
        price = ecs_pricing.lookup_price(ln.region, flavor)
        if not price:
            ln.error = f"flavor {flavor} has no price in the catalog for {ln.region}"
            ln.source = "catalog"
            continue

        # No hay rama "reserved" acá: una reserva se cotiza rateando on-demand
        # y pisando el compute con el precio del RI (ver `aplicar_ri`), porque
        # la reserva cubre el cómputo y no el disco. Dos lugares que calculen el
        # precio de un RI es un lugar de más para que se desincronicen.
        if billing_mode == "prepaid":
            # El importe de una linea prepaga es el total DEL PERIODO, igual que
            # lo devuelve BSS. Antes el catalogo prorrateaba el anual a mes
            # (yearly/12): el mismo campo significaba una cosa via BSS y otra
            # via catalogo, y con el rotulo de periodo eso quedaba como "Per
            # year total: 23.65" para una maquina que al año sale ~284.
            hourly = None
            if period_type == PERIOD_YEAR:
                base = price.get("yearly")
            else:
                base = price.get("monthly")
            monthly = base * period_num if base else None
        else:
            # Pay-per-use se factura por hora: el mes es ONDEMAND x 730 y nada
            # mas. `monthly` en el catalogo es MONTHLY_1, que es el precio del
            # PREPAGO — usarlo aca cotizaba on-demand con el descuento de la
            # suscripcion (183.96 -> 132.45 en s6.large.2 x3, un 28% de menos)
            # y ademas dejaba la fila sin poder reconciliarse: 0.084/h al lado
            # de un subtotal que no era 0.084 x 730 x 3.
            hourly = price.get("ondemand_hourly")
            monthly = round(hourly * HOURS_PER_MONTH, 2) if hourly else None

        ln.unit_price = hourly
        ln.amount = round(monthly * ln.qty, 2) if monthly is not None else None
        ln.official_amount = ln.amount
        # El export no trae campo de moneda. Los valores son consistentes con
        # USD en todas las regiones, pero es inferencia, no dato: se marca con
        # "USD" y se deja nota en la línea para que el Excel lo aclare.
        ln.currency = "USD"
        if not ln.note:
            ln.note = "currency inferred (catalog has no currency field)"
        ln.source = "catalog"
        if ln.amount is None:
            ln.error = f"{flavor} has no price for billing mode {billing_mode}"


# Conceptos a los que el descuento de spot NO se aplica. Una instancia spot
# paga el disco y la licencia de Windows igual que una on-demand: el spot es un
# precio de la capacidad de cómputo, no de todo el paquete. Descontar el disco
# daría una cotización barata y falsa, y el disco suele ser la mitad del total.
_SPOT_SOLO = {"ecs"}


def aplicar_spot(lines: list[QuoteLine], discount: float | None = None) -> float:
    """Aplica el descuento de spot al compute ya rateado. Devuelve el factor.

    Se corre DESPUÉS del rateo on-demand porque no hay precio de spot que pedir
    (ver SPOT_DISCOUNT). Toca sólo las líneas de `_SPOT_SOLO`, y deja en la nota
    de cada una el descuento usado: sin eso la planilla muestra un precio que
    no es ni el de lista ni uno que Huawei haya cotizado, sin decir por qué.
    """
    d = SPOT_DISCOUNT if discount is None else discount
    if not 0.0 <= d < 1.0:
        # ValueError y no QuoteError: QuoteError vive en quote_service, que
        # importa este módulo, y hereda de ValueError — así el llamador de
        # arriba lo sigue atrapando igual sin un import circular.
        raise ValueError(
            f"the spot discount must be between 0 and 1 (got {d}). "
            "It is a fraction: 0.095 means 9.5% off."
        )
    factor = 1.0 - d
    for ln in lines:
        if ln.kind not in _SPOT_SOLO or ln.amount is None:
            continue
        ln.official_amount = ln.amount
        ln.amount = round(ln.amount * factor, 2)
        if ln.unit_price is not None:
            ln.unit_price = ln.unit_price * factor
        nota = f"spot estimate: on-demand price less {d:.1%} (no published spot price)"
        ln.note = f"{ln.note}; {nota}" if ln.note else nota
    return factor


# Conceptos que cubre una reserva. Un RI de Huawei reserva capacidad de
# CÓMPUTO: el disco y la licencia de Windows se siguen facturando aparte, al
# precio que corresponda. Por eso la reserva se aplica sólo al compute, igual
# que el spot — y por eso una cotización reservada no puede saltearse BSS: si
# fuera toda al catálogo, el disco quedaría sin precio y el disco es la mitad
# del total.
_RI_SOLO = {"ecs"}

_SIN_PRECIO_RI = (
    "no 1-year RI price in the catalog for this flavor: the pay-per-use price "
    "is kept, so this line is quoted above a real reservation"
)


def aplicar_ri(lines: list[QuoteLine]) -> int:
    """Aplica el descuento de la reserva al compute ya rateado. Devuelve cuántas
    líneas se quedaron sin precio de reserva.

    Corre DESPUÉS del rateo porque BSS no tiene producto de rateo de reserva: a
    un pedido con `billing_mode="reserved"` la API de rating le contesta el
    precio on-demand sin avisar que eso no es una reserva. Así, en la cotización
    de 220 VMs las 158 máquinas reservadas salían al precio de pay-per-use con
    el rótulo "Reserved Instance": el número más caro con el rótulo más barato.

    El descuento se aplica como FACTOR (`ri_hourly` / `ondemand_hourly` del
    catálogo) y no pisando el importe con `ri_hourly` x 730 x qty, por dos
    razones:

    - si el rateo lo hizo BSS, el importe es el precio DE LA CUENTA; pisarlo con
      el precio de lista del RI tiraría el descuento del contrato (ECS factura
      al 96% de lista, y en otros servicios la diferencia es mucho mayor);
    - `unit_price` no significa lo mismo en los dos rateos: `_rate_from_catalog_db`
      lo guarda con qty adentro y `rate_from_catalog` sin qty. Escalar los dos
      campos respeta la convención con la que vino la línea; recalcularlos
      dejaba la mitad de las líneas sin poder reconciliarse contra su subtotal.

    La línea sin precio de RI en el catálogo se queda con el importe on-demand y
    una nota. Bajar el total en silencio sería peor que cotizar de más: el que
    lee la planilla puede negociar un precio que ve, no uno que se borró.
    """
    sin_precio = 0
    for ln in lines:
        if ln.kind not in _RI_SOLO or ln.amount is None:
            continue
        price = ecs_pricing.lookup_price(ln.region, _flavor_pelado(ln.spec)) or {}
        ri, od = price.get("ri_hourly"), price.get("ondemand_hourly")
        if not ri or not od:
            sin_precio += 1
            ln.note = f"{ln.note}; {_SIN_PRECIO_RI}" if ln.note else _SIN_PRECIO_RI
            continue
        factor = ri / od
        # El on-demand que había queda como precio de lista: en el Excel la
        # diferencia sale en "Discount Amount", que es justo el ahorro de
        # reservar. Sin esto la planilla muestra el precio del RI sin contra
        # qué compararlo.
        ln.official_amount = ln.amount
        ln.amount = round(ln.amount * factor, 2)
        if ln.unit_price is not None:
            ln.unit_price = ln.unit_price * factor
        nota = (f"reserved: pay-per-use price less {1 - factor:.1%}, the 1-year "
                f"RI discount with no upfront")
        ln.note = f"{ln.note}; {nota}" if ln.note else nota
    return sin_precio


# ---------------------------------------------------------------------------
# Orquestador
# ---------------------------------------------------------------------------


def _hay_credenciales() -> bool:
    """Si hay cuenta en el contexto. Se usa sólo para explicar un fallo, nunca
    para decidir si se cotiza: eso lo decide si BSS responde o no."""
    try:
        from . import credentials

        return credentials.resolve_creds() is not None
    except Exception:  # noqa: BLE001
        return False


def price_package(lines: list[QuoteLine], region: str, billing_mode: str = "on_demand",
                  period_type: int | None = None, period_num: int = 1,
                  client: Any = None, allow_bss: bool = True) -> QuoteResult:
    """Cotiza el paquete completo. BSS primero, catálogo si BSS no está.

    `billing_mode`: "on_demand" | "prepaid" | "reserved" | "spot".
    Para "prepaid", `period_type` es PERIOD_MONTH o PERIOD_YEAR.
    Para "spot" se ratea on-demand y se aplica SPOT_DISCOUNT al compute.
    Para "reserved" se ratea on-demand y se pisa el compute con el precio del
    RI: la reserva cubre el cómputo, el resto del paquete se factura aparte.
    """
    result = QuoteResult(lines=lines, billing_mode=billing_mode,
                         period_type=period_type, period_num=period_num)
    for ln in lines:
        ln.billing_mode = billing_mode
        ln.period_type = period_type
        ln.period_num = period_num

    # Spot y reserved se ratean como on-demand y después se les pisa el precio
    # del compute (`aplicar_spot` / `aplicar_ri`). Ninguno de los dos tiene
    # producto propio en el rateo de BSS: al spot no hay qué pedirle, y a la
    # reserva BSS le contesta el precio on-demand como si fuera una reserva. Lo
    # que se gana rateando igual es el resto del paquete —disco, licencia, red—,
    # que se factura aparte de la reserva y al precio de la cuenta.
    modo_rating = "on_demand" if billing_mode in ("spot", "reserved") else billing_mode

    ok = False
    if allow_bss:
        if billing_mode == "prepaid" and period_type is not None:
            ok = rate_on_period(lines, region, period_type, period_num, client=client)
        else:
            ok = rate_on_demand(lines, region, client=client,
                                billing_mode=modo_rating)

    if not ok:
        result.source = "catalog"
        # El aviso tiene que decir POR QUE se cayo al catalogo. Decia siempre
        # "sin credenciales", y contra la cuenta real eso era falso: habia
        # credenciales y BSS respondia 400 por un producto desconocido. Un aviso
        # que culpa a la causa equivocada manda a revisar donde no es.
        if _hay_credenciales():
            result.warnings.append(
                "Priced with the offline catalog: the BSS rating did not answer "
                "for this request. Compute uses list price; disk and network are "
                "left unpriced. See the note on each line for the reason."
            )
        else:
            result.warnings.append(
                "Priced with the offline catalog: without Huawei credentials the "
                "BSS rating cannot be queried. Compute uses list price; disk and "
                "network are left unpriced."
            )
        rate_from_catalog(lines, billing_mode=modo_rating, period_type=period_type,
                          period_num=period_num)

    if billing_mode == "reserved":
        sin_ri = aplicar_ri(lines)
        result.warnings.append(
            "Reserved lines use the 1-year RI effective hourly rate with no "
            "upfront, from the price catalog. A reservation covers compute only: "
            "disk, Windows licences and network are billed separately and are "
            "quoted at their own price."
        )
        if sin_ri:
            result.warnings.append(
                f"{sin_ri} compute line(s) have no 1-year RI price in the "
                "catalog and keep their pay-per-use price, so the total is "
                "above what a real reservation would cost."
            )

    # El descuento va DESPUÉS del rateo, sobre el precio on-demand que quedó.
    if billing_mode == "spot":
        aplicar_spot(lines)
        result.warnings.append(
            f"Spot lines are an estimate: Huawei publishes no spot price "
            f"(\"Dynamic Price Spot\"), so compute is the on-demand price less "
            f"{SPOT_DISCOUNT:.1%}. Disk and Windows licences are not discounted."
        )

    # La fuente se declara desde las líneas, no desde "BSS respondió": el
    # catálogo local (`catalog_db`) ratea sin llamar a BSS y devolvía ok=True,
    # así que la cotización salía rotulada "BSS rating (account price)" en el
    # Excel y en la UI cuando ninguna línea había pasado por BSS. En la DB viva,
    # 3 de 9 cotizaciones decían "bss" con todas sus líneas en catalog_db.
    fuentes = {ln.source for ln in lines if ln.amount is not None and ln.source}
    if len(fuentes) == 1:
        result.source = fuentes.pop()
    elif fuentes:
        result.source = "mixed"

    result.totals = compute_totals(lines)
    # Totales separados por status: en una cotización directa (no cloud_bill)
    # todas las líneas con precio son QUOTED.
    result.quoted_totals, result.passthrough_totals, result.not_covered_totals = (
        compute_totals_by_status(lines)
    )
    if len(result.totals) > 1:
        result.warnings.append(
            "Items come in different currencies: totals are reported per currency "
            "and never summed across them."
        )
    for ln in result.unpriced:
        result.warnings.append(f"{ln.label or ln.spec}: {ln.error or 'not priced'}")
    return result
