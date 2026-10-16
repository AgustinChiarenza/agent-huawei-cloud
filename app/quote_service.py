"""Arma el paquete de una ECS y lo cotiza.

Una cotización de ECS no es un flavor con un precio: es lo mismo que arma la
calculadora pública de Huawei — compute + disco de sistema + discos de datos +
(opcionalmente) una IP elástica con su ancho de banda.

Dos reglas del dominio que este módulo hace explícitas porque son las que se
prestan a error:

1. **La EIP es opcional de verdad.** Una ECS sin IP pública es un caso normal
   —backend detrás de un balanceador, worker en subred privada—, no un olvido.
   `eip_mbps=None` significa que la línea NO existe. No hay default: agregarle
   una EIP a quien no la pidió infla la cotización.

2. **El disco de sistema tiene tipos y cada uno cuesta distinto.** El mismo
   tamaño en GB vale distinto en SATA, SAS, GPSSD o SSD. Por eso
   `system_disk_type` no tiene default: si el que cotiza no eligió, se le
   pregunta en vez de asumir el más barato (que subcotiza) o el más caro (que
   espanta).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .quote_pricing import (
    PERIOD_MONTH,
    PERIOD_YEAR,
    VOLUME_TYPES,
    QuoteLine,
    QuoteResult,
    price_package,
)

logger = logging.getLogger(__name__)

# Sufijo de imagen del resource_spec de ECS en BSS.
OS_SUFFIX = {"linux": ".linux", "windows": ".windows", "byol": ".byol"}

# Tipos de EIP. La clave es el resource_spec de la IP; el ancho de banda tiene
# su propio spec, que no es el mismo (ver EIP_BANDWIDTH_SPEC).
#
# No todas las regiones ofrecen los dos: en la-south-2 el rating de BSS conoce
# `5_bgp` y no conoce `5_sbgp` ("Can not find product"). La opcion se deja igual
# —otras regiones si la tienen— porque desde que el rateo cae linea por linea un
# spec que la region no vende ya no arruina el resto de la cotizacion: queda esa
# linea sin precio y con el motivo que dio BSS.
EIP_TYPES = {
    "5_bgp": "Dynamic BGP",
    "5_sbgp": "Static BGP",
}

# Spec del ancho de banda que corresponde a cada tipo de IP.
EIP_BANDWIDTH_SPEC = {
    "5_bgp": "19_bgp",
    "5_sbgp": "19_sbgp",
}

# Como se dice cada tipo de disco cuando no se dice el codigo. Quien cotiza
# pide "disco general purpose" o "un SSD comun", no "GPSSD".
DISK_ALIASES = {
    "general purpose": "GPSSD", "general purpose ssd": "GPSSD",
    "generalpurpose": "GPSSD", "general": "GPSSD", "gp": "GPSSD",
    "general purpose ssd v2": "GPSSD2", "gpssd v2": "GPSSD2",
    "ultra high io": "SSD", "ultra-high i/o": "SSD", "ultra": "SSD",
    "high io": "SAS", "high i/o": "SAS", "sas": "SAS",
    "common io": "SATA", "common i/o": "SATA", "sata": "SATA",
    "extreme ssd": "ESSD", "extreme": "ESSD",
    "extreme ssd v2": "ESSD2",
    # Tipos de disco de AWS: el inventario de un cliente viene en su nomenclatura.
    # Mapearlos al tipo de EVS más cercano, no pedirle al usuario que traduzca.
    "gp2": "GPSSD", "gp3": "GPSSD",
    "io1": "SSD", "io2": "SSD",
    "st1": "SATA", "sc1": "SATA", "standard": "SATA",
}

# El tipo por defecto cuando no se pide ninguno. La regla es del usuario: el
# criterio de cotizacion es disco de proposito general.
#
# Ojo con la regla vieja: antes esto NO tenia default y el agente preguntaba,
# porque el tipo cambia el precio por GB. Sigue cambiandolo —y si se pide otro
# tipo se cotiza ese— pero ya no se pregunta por lo mas comun: se asume GPSSD y
# se deja dicho en la cotizacion cual se uso.
DEFAULT_DISK_TYPE = "GPSSD"

DEFAULT_SYSTEM_DISK_GB = 40


def normalize_disk_type(value: str | None) -> str:
    """Acepta el codigo, o como se dice hablando. Vacio -> el tipo por defecto.

    "general purpose", "General Purpose SSD", "gp" y "GPSSD" son lo mismo para
    quien cotiza; que la API distinga entre ellos es un detalle de Huawei.
    """
    if value is None or not str(value).strip():
        return DEFAULT_DISK_TYPE
    crudo = str(value).strip()
    if crudo.upper() in VOLUME_TYPES:
        return crudo.upper()
    plano = " ".join(crudo.lower().replace("_", " ").replace("-", " ").split())
    if plano in DISK_ALIASES:
        return DISK_ALIASES[plano]
    # "General Purpose SSD" es el label que muestra la UI; tambien vale.
    for code, label in VOLUME_TYPES.items():
        if plano == label.lower():
            return code
    return crudo.upper()


class QuoteError(ValueError):
    """Pedido de cotización inválido — se responde 400, no 500."""


@dataclass
class Disk:
    """Un disco. `type_` es la clave de VOLUME_TYPES (o un alias en castellano/
    ingles coloquial, ver DISK_ALIASES); si viene vacio se usa DEFAULT_DISK_TYPE."""
    type_: str
    size_gb: int
    # True si el tipo venía vacío y se asumió el default. Lo setea __post_init__
    # para que build_lines pueda avisar en el Excel que se asumió GPSSD.
    defaulted: bool = False

    def __post_init__(self) -> None:
        if not str(self.type_ or "").strip():
            self.defaulted = True
        self.type_ = normalize_disk_type(self.type_)

    def validate(self, what: str) -> None:
        if self.type_ not in VOLUME_TYPES:
            raise QuoteError(
                f"{what}: unknown disk type '{self.type_}'. "
                f"Options: {', '.join(sorted(VOLUME_TYPES))}"
            )
        if self.size_gb <= 0:
            raise QuoteError(f"{what}: size in GB must be greater than 0")


@dataclass
class EcsQuoteRequest:
    """Lo que se quiere cotizar."""
    region: str
    flavor: str
    system_disk: Disk
    qty: int = 1
    os_type: str = "linux"
    data_disks: list[Disk] = field(default_factory=list)
    # None = sin IP pública. Es el caso por defecto, y es deliberado.
    eip_mbps: int | None = None
    eip_type: str = "5_bgp"
    billing_mode: str = "on_demand"   # on_demand | prepaid | reserved | spot
    period_type: int | None = None     # PERIOD_MONTH | PERIOD_YEAR si prepaid
    period_num: int = 1
    availability_zone: str | None = None

    def validate(self) -> None:
        if not self.region:
            raise QuoteError("region is required")
        if not self.flavor:
            raise QuoteError("ECS flavor is required")
        if self.qty <= 0:
            raise QuoteError("instance count must be greater than 0")
        if self.os_type not in OS_SUFFIX:
            raise QuoteError(
                f"unknown image type '{self.os_type}'. "
                f"Options: {', '.join(OS_SUFFIX)}"
            )
        self.system_disk.validate("System disk")
        for i, d in enumerate(self.data_disks, 1):
            d.validate(f"Data disk {i}")
        if self.eip_mbps is not None:
            if self.eip_mbps <= 0:
                raise QuoteError(
                    "EIP bandwidth must be greater than 0. If the instance does "
                    "not need a public IP, leave it off entirely."
                )
            if self.eip_type not in EIP_TYPES:
                raise QuoteError(
                    f"unknown EIP type '{self.eip_type}'. "
                    f"Options: {', '.join(EIP_TYPES)}"
                )
        if self.billing_mode == "prepaid" and self.period_type not in (PERIOD_MONTH, PERIOD_YEAR):
            raise QuoteError("prepaid requires a monthly or yearly period")

    @property
    def resource_spec(self) -> str:
        return f"{self.flavor}{OS_SUFFIX[self.os_type]}"

    @property
    def compute_spec(self) -> str:
        """Spec de BSS para el compute solo, sin licencia de OS.

        El ECS se cobra siempre como compute (.linux): la licencia de Windows,
        cuando aplica, va como línea separada (ver build_lines). Así el Excel
        desglosa compute y licencia, igual que la EIP desglosa IP y ancho de
        banda.
        """
        return f"{self.flavor}.linux"


def build_lines(req: EcsQuoteRequest) -> list[QuoteLine]:
    """Descompone el pedido en las líneas del paquete.

    Los discos se multiplican por la cantidad de ECS: N máquinas llevan N discos
    de sistema. La EIP también, cuando se pidió.
    """
    az = req.availability_zone
    lines: list[QuoteLine] = [
        QuoteLine(kind="ecs", spec=req.compute_spec, region=req.region,
                  qty=req.qty, label=f"ECS {req.flavor} ({req.os_type})",
                  availability_zone=az),
    ]
    # Disco de sistema: el tipo puede haberse asumido (GPSSD por defecto). Si
    # fue así, queda dicho en la nota de la línea — no es un error, pero el que
    # cotiza tiene que poder ver qué se asumió.
    sys_line = QuoteLine(
        kind="evs", spec=req.system_disk.type_, region=req.region,
        qty=req.qty, size=req.system_disk.size_gb,
        label=f"System disk — {VOLUME_TYPES[req.system_disk.type_]} "
              f"{req.system_disk.size_gb} GB",
        availability_zone=az,
    )
    if req.system_disk.defaulted:
        sys_line.note = f"disk type not specified — defaulted to {DEFAULT_DISK_TYPE}"
    lines.append(sys_line)
    # Windows: la licencia es un producto de BSS separado del compute. BYOL no
    # la agrega: el cliente lleva la suya. Linux no tiene licencia.
    if req.os_type == "windows":
        lines.append(QuoteLine(
            kind="windows_license", spec=req.flavor, region=req.region,
            qty=req.qty, label=f"Windows license — {req.flavor}",
            availability_zone=az,
        ))
    for i, d in enumerate(req.data_disks, 1):
        d_line = QuoteLine(
            kind="evs", spec=d.type_, region=req.region, qty=req.qty, size=d.size_gb,
            label=f"Data disk {i} — {VOLUME_TYPES[d.type_]} {d.size_gb} GB",
            availability_zone=az,
        )
        if d.defaulted:
            d_line.note = f"disk type not specified — defaulted to {DEFAULT_DISK_TYPE}"
        lines.append(d_line)
    # Sin EIP no se agrega la línea. No es un 0: es una línea que no existe.
    #
    # Con EIP se agregan DOS: Huawei factura la IP publica y su ancho de banda
    # como productos separados, y asi los muestra tambien su calculadora. La IP
    # tiene precio fijo por unidad; el ancho de banda escala con los Mbps.
    # Verificado contra el rating de BSS, no deducido del SDK.
    if req.eip_mbps is not None:
        tipo = EIP_TYPES[req.eip_type]
        lines.append(QuoteLine(
            kind="eip", spec=req.eip_type, region=req.region, qty=req.qty,
            size=None,
            label=f"Public IP — {tipo}",
            availability_zone=az,
        ))
        lines.append(QuoteLine(
            kind="eip_bw", spec=EIP_BANDWIDTH_SPEC[req.eip_type],
            region=req.region, qty=req.qty, size=req.eip_mbps,
            label=f"EIP bandwidth — {tipo} {req.eip_mbps} Mbps",
            availability_zone=az,
        ))
    return lines


def anotar_flavor(result: QuoteResult, eleccion: dict) -> None:
    """Deja en la cotización cómo se eligió el flavor cuando vino por vCPU/RAM.

    `eleccion` es lo que devuelve `flavor_resolver.resumen`. El resolver explica
    en `notas` por qué eligió ese y no otro ("No exact match…", "asked 2 vCPU /
    3 GB — quoted 2 vCPU / 4 GB", "t7 is cheaper but burstable"). Eso llegaba a
    la respuesta JSON y nada más: el snapshot que se guarda y el Excel que se
    manda al cliente salían mudos —cotizaban 4 GB cuando se pidieron 3 y no lo
    decían. Va como warning (bloque Notes del pie) y, lo que describe al flavor
    en sí, como nota de la fila de ECS.
    """
    notas = eleccion.get("notas") or []
    salvedad = (eleccion.get("elegido") or {}).get("salvedad")
    result.warnings.extend(notas)
    partes = [salvedad] if salvedad else []
    partes.extend(n for n in notas if n.startswith("asked "))
    if not partes:
        return
    ecs = next((ln for ln in result.lines if ln.kind == "ecs"), None)
    if ecs is None:
        return
    # Sin pisar lo que el rating ya anotó ("currency inferred…").
    ecs.note = " · ".join(partes + ([ecs.note] if ecs.note else []))


def quote_ecs(req: EcsQuoteRequest, client=None, allow_bss: bool = True) -> QuoteResult:
    """Valida, arma y cotiza. Lanza QuoteError si el pedido está mal."""
    req.validate()
    lines = build_lines(req)
    return price_package(
        lines, region=req.region, billing_mode=req.billing_mode,
        period_type=req.period_type, period_num=req.period_num,
        client=client, allow_bss=allow_bss,
    )


# --- OBS (Object Storage) ---------------------------------------------------

# Clases de almacenamiento de OBS. La clave es el resource_spec de BSS; cada una
# tiene distinto precio por GB.
OBS_STORAGE_CLASSES = {
    "STANDARD": "Standard",
    "INFREQUENT": "Infrequent Access (WARM)",
    "ARCHIVE": "Archive (COLD)",
}


def build_obs_lines(region: str, storage_gb: int, egress_gb: int | None = None,
                    storage_class: str = "STANDARD", label: str = "",
                    qty: int = 1) -> list[QuoteLine]:
    """Líneas de OBS: almacenamiento + egress opcional.

    El almacenamiento se factura por GB/mes; el egress (tráfico saliente a
    internet) por GB transferidos. Son dos productos de BSS separados, igual
    que la EIP son dos (IP + ancho de banda).
    """
    cls = storage_class.upper() if storage_class else "STANDARD"
    if cls not in OBS_STORAGE_CLASSES:
        raise QuoteError(
            f"unknown OBS storage class '{storage_class}'. "
            f"Options: {', '.join(sorted(OBS_STORAGE_CLASSES))}"
        )
    lines = [QuoteLine(
        kind="obs_storage", spec=cls, region=region, qty=qty, size=storage_gb,
        label=label or f"OBS {OBS_STORAGE_CLASSES[cls]} — {storage_gb} GB",
    )]
    if egress_gb is not None and egress_gb > 0:
        lines.append(QuoteLine(
            kind="obs_bw", spec="internet", region=region, qty=qty, size=egress_gb,
            label=f"OBS egress to internet — {egress_gb} GB/month",
        ))
    return lines


# --- Productos de red (NAT, VPCEP, ER) --------------------------------------
# Cada uno es instancia + datos procesados: mismo patrón dual-product que la
# EIP. Aparecen en toda migración de AWS (NAT Gateway, VPC Endpoint, Transit
# Gateway -> Enterprise Router).


def build_network_lines(region: str, nat: bool = False, nat_data_gb: int | None = None,
                        vpcep: int = 0, vpcep_data_gb: int | None = None,
                        er: bool = False, er_data_gb: int | None = None,
                        qty: int = 1) -> list[QuoteLine]:
    """Líneas de productos de red: NAT, VPCEP, ER.

    Cada producto genera una línea de instancia (por hora) y, si hay datos
    procesados, una línea de datos (por GB). Sin datos no se agrega la línea
    de datos: no es un 0, es una línea que no existe.
    """
    lines: list[QuoteLine] = []
    if nat:
        lines.append(QuoteLine(
            kind="nat", spec="nat", region=region, qty=qty,
            label="NAT gateway",
        ))
        if nat_data_gb is not None and nat_data_gb > 0:
            lines.append(QuoteLine(
                kind="nat_data", spec="nat", region=region, qty=qty, size=nat_data_gb,
                label=f"NAT data processed — {nat_data_gb} GB/month",
            ))
    if vpcep > 0:
        lines.append(QuoteLine(
            kind="vpcep", spec="vpcep", region=region, qty=vpcep,
            label=f"VPC endpoint ×{vpcep}",
        ))
        if vpcep_data_gb is not None and vpcep_data_gb > 0:
            lines.append(QuoteLine(
                kind="vpcep_data", spec="vpcep", region=region, qty=vpcep,
                size=vpcep_data_gb,
                label=f"VPC endpoint data — {vpcep_data_gb} GB/month",
            ))
    if er:
        lines.append(QuoteLine(
            kind="er", spec="er", region=region, qty=qty,
            label="Enterprise router",
        ))
        if er_data_gb is not None and er_data_gb > 0:
            lines.append(QuoteLine(
                kind="er_data", spec="er", region=region, qty=qty, size=er_data_gb,
                label=f"Enterprise router data — {er_data_gb} GB/month",
            ))
    return lines


# --- Servicios gestionados (RDS, ELB, CCE) ----------------------------------
# RDS = instancia + almacenamiento (como ECS + EVS). ELB = instancia + datos
# (como NAT). CCE = gestión del cluster; los nodos son ECS y se cotizan aparte.


def build_managed_lines(region: str, rds_flavor: str = "", rds_storage_gb: int | None = None,
                        rds_engine: str = "mysql", rds_qty: int = 0,
                        elb: bool = False, elb_data_gb: int | None = None,
                        cce: bool = False, qty: int = 1) -> list[QuoteLine]:
    """Líneas de servicios gestionados: RDS, ELB, CCE.

    RDS: una línea de instancia (por hora) + una de almacenamiento (por GB).
    ELB: una línea de instancia (por hora) + una de datos (por GB).
    CCE: una línea de gestión del cluster (por hora). Los nodos son ECS y se
    cotizan aparte con build_lines.
    """
    lines: list[QuoteLine] = []
    if rds_qty > 0 and rds_flavor:
        spec = f"{rds_engine}.{rds_flavor}"
        lines.append(QuoteLine(
            kind="rds", spec=spec, region=region, qty=rds_qty,
            label=f"RDS {rds_engine} — {rds_flavor} ×{rds_qty}",
        ))
        if rds_storage_gb is not None and rds_storage_gb > 0:
            lines.append(QuoteLine(
                kind="rds_storage", spec="high", region=region, qty=rds_qty,
                size=rds_storage_gb,
                label=f"RDS storage — {rds_storage_gb} GB ×{rds_qty}",
            ))
    if elb:
        lines.append(QuoteLine(
            kind="elb", spec="elb", region=region, qty=qty,
            label="Elastic Load Balancer",
        ))
        if elb_data_gb is not None and elb_data_gb > 0:
            lines.append(QuoteLine(
                kind="elb_data", spec="elb", region=region, qty=qty, size=elb_data_gb,
                label=f"ELB data processed — {elb_data_gb} GB/month",
            ))
    if cce:
        lines.append(QuoteLine(
            kind="cce", spec="cce", region=region, qty=qty,
            label="CCE cluster management",
        ))
    return lines



