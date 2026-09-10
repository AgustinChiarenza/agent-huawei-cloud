"""Parse de facturas de AWS y migración a cotización de Huawei Cloud.

El caso real: el usuario sube un PDF de su factura de AWS y quiere saber cuánto
le saldría esa misma infra en Huawei Cloud. El agente extrae el texto del PDF
con file_extractor y acá se parsea a items cotizables.

Se cotiza TODO lo que es infra y servicios: ECS, EVS, NAT, EIP, VPN, CCE, OBS,
data transfer. Lo que no tiene equivalente directo (CloudWatch, CloudFront,
Config, KMS) va como passthrough con el costo de AWS y una nota explicando el
equivalente de Huawei. Savings Plans y Marketplace se saltan: no son infra.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .quote_pricing import (
    QuoteLine,
    QuoteResult,
    compute_totals,
    price_package,
)
from .quote_service import (
    DEFAULT_DISK_TYPE,
    DEFAULT_SYSTEM_DISK_GB,
    Disk,
    QuoteError,
    build_lines,
)

logger = logging.getLogger(__name__)

# Horas/mes que usa AWS para prorratear (30 días × 24h). El cotizador usa 730.
_AWS_HOURS_PER_MONTH = 720.0


def _hours_to_qty(hours: float) -> int:
    """Convierte horas totales del bill a cantidad de instancias.

    El bill muestra horas agregadas (p. ej. 5,760 Hrs = 8 instancias × 720 h).
    El cotizador cotiza por instancia al precio mensual estándar (730 h).
    """
    return max(1, round(hours / _AWS_HOURS_PER_MONTH))


def _amt(s: str) -> float:
    """Parsea un monto en USD del texto del PDF. Arregla artefactos como '13,61 1.86'."""
    s = re.sub(r"(\d)\s+(\d)", r"\1\2", s.strip())
    return float(s.replace(",", ""))


# --- AWS instance type → (vCPU, RAM GB) -------------------------------------
# Fuente: docs de AWS. Las familias t/t3a son burstable en AWS pero en Huawei
# se mapean a cómputo general (el resolver descarta burstable solo de Huawei).
AWS_SPECS: dict[str, tuple[int, float]] = {
    # General purpose
    "t3.nano": (2, 0.5), "t3.micro": (2, 1), "t3.small": (2, 2),
    "t3.medium": (2, 4), "t3.large": (2, 8), "t3.xlarge": (4, 16),
    "t3.2xlarge": (8, 32),
    "t2.nano": (1, 0.5), "t2.micro": (1, 1), "t2.small": (1, 2),
    "t2.medium": (2, 4), "t2.large": (2, 8), "t2.xlarge": (4, 16),
    "t2.2xlarge": (8, 32),
    "t3a.nano": (2, 0.5), "t3a.micro": (2, 1), "t3a.small": (2, 2),
    "t3a.medium": (2, 4), "t3a.large": (2, 8), "t3a.xlarge": (4, 16),
    "t3a.2xlarge": (8, 32),
    "m5.large": (2, 8), "m5.xlarge": (4, 16), "m5.2xlarge": (8, 32),
    "m5.4xlarge": (16, 64), "m5.8xlarge": (32, 128), "m5.12xlarge": (48, 192),
    "m6i.large": (2, 8), "m6i.xlarge": (4, 16), "m6i.2xlarge": (8, 32),
    "m6i.4xlarge": (16, 64), "m6i.8xlarge": (32, 128),
    # Compute optimized
    "c6a.xlarge": (4, 8), "c6a.2xlarge": (8, 16), "c6a.4xlarge": (16, 32),
    "c6a.8xlarge": (32, 64), "c6a.12xlarge": (48, 96),
    "c6i.xlarge": (4, 8), "c6i.2xlarge": (8, 16), "c6i.4xlarge": (16, 32),
    "c5.large": (2, 4), "c5.xlarge": (4, 8), "c5.2xlarge": (8, 16),
    "c5.4xlarge": (16, 32), "c5.9xlarge": (36, 72), "c5.18xlarge": (72, 144),
    # Memory optimized
    "r5.large": (2, 16), "r5.xlarge": (4, 32), "r5.2xlarge": (8, 64),
    "r5.4xlarge": (16, 128), "r5.8xlarge": (32, 256), "r5.12xlarge": (48, 384),
    "r5b.large": (2, 16), "r5b.xlarge": (4, 32), "r5b.2xlarge": (8, 64),
    "r5b.4xlarge": (16, 128), "r5b.8xlarge": (32, 256), "r5b.12xlarge": (48, 384),
    "r5d.large": (2, 16), "r5d.xlarge": (4, 32), "r5d.2xlarge": (8, 64),
    "r5d.4xlarge": (16, 128), "r5d.8xlarge": (32, 256),
    # Storage optimized
    "i3.xlarge": (2, 15.25), "i3.2xlarge": (4, 30.5), "i3.4xlarge": (8, 61),
    "i3.8xlarge": (16, 122), "i3.16xlarge": (32, 244),
    # GPU
    "g4dn.xlarge": (4, 16), "g4dn.2xlarge": (8, 32), "g4dn.4xlarge": (16, 64),
    "g4dn.8xlarge": (32, 128), "g4dn.12xlarge": (48, 192),
    # SageMaker (las instancias ML son ECS comunes; se les quita el prefijo ml.)
    "ml.m5.large": (2, 8), "ml.m5.2xlarge": (4, 16), "ml.m5.4xlarge": (16, 64),
    "ml.m5.8xlarge": (32, 128), "ml.m5.12xlarge": (48, 192),
    "ml.r5.8xlarge": (32, 256), "ml.c5.18xlarge": (72, 144),
}

# Tipo de disco de AWS → tipo de EVS. Igual que DISK_ALIASES de quote_service.
AWS_DISK_MAP = {
    "gp2": "GPSSD", "gp3": "GPSSD", "io1": "SSD", "io2": "SSD",
    "st1": "SATA", "sc1": "SATA", "standard": "SATA",
    "magnetic": "SATA", "snapshot": "GPSSD",
}


@dataclass
class BillItem:
    """Un renglón del bill parseado, listo para convertir a QuoteLine."""
    kind: str            # ecs, evs, nat, nat_data, eip, eip_bw, vpn, cce, obs_storage, passthrough
    label: str
    spec: str = ""
    qty: int = 1
    size: float | None = None
    aws_cost: float = 0.0
    os_type: str = "linux"
    note: str = ""
    # Para ECS: los vCPU/RAM originales de AWS (para el resolver).
    vcpus: int | None = None
    ram_gb: float | None = None
    # Marca si el item ya tiene precio de AWS y no hay que ratearlo en BSS.
    is_passthrough: bool = False


# --- Parser -----------------------------------------------------------------

# EC2 On-Demand/Dedicated: $0.0168 per On Demand Linux t3.micro Instance Hour 720 Hrs USD 12.10
_RE_EC2 = re.compile(
    r"\$([\d.]+)\s+per\s+(On Demand|Dedicated)\s+(Linux|Windows)\s+"
    r"(\S+)\s+Instance Hour\s+([\d,]+\.?\d*)\s+Hrs\s+USD\s+([\d,.\s]+)"
)
# EC2 Spot: i3.xlarge Linux/UNIX Spot Instance-hour in ... 326.078 Hrs USD 35.39
_RE_EC2_SPOT = re.compile(
    r"(\S+)\s+Linux/UNIX\s+Spot Instance-hour\s+in\s+.+?"
    r"([\d,]+\.?\d*)\s+Hrs\s+USD\s+([\d,.\s]+)"
)
# NAT Gateway horas: $0.093 per NAT Gateway Hour 12,240 Hrs USD 1,138.32
_RE_NAT_HRS = re.compile(
    r"\$([\d.]+)\s+per\s+NAT Gateway Hour\s+([\d,]+)\s+Hrs\s+USD\s+([\d,.\s]+)"
)
# NAT Gateway datos: $0.093 per GB Data Processed by NAT Gateways 2,395.27 GB USD 222.76
_RE_NAT_DATA = re.compile(
    r"\$([\d.]+)\s+per\s+GB Data Processed by NAT Gateways\s+"
    r"([\d,]+\.?\d*)\s+GB\s+USD\s+([\d,.\s]+)"
)
# EBS storage: $0.152 per GB-month of General Purpose (gp3) provisioned storage - ... 22,476.195 GB-Mo USD 3,416.38
_RE_EBS = re.compile(
    r"\$([\d.]+)\s+per\s+GB-?[Mm]onth\s+of\s+(.+?)\s+(?:provisioned\s+)?storage\s+-\s+"
    r".+?([\d,]+\.?\d*)\s+GB-?Mo\s+USD\s+([\d,.\s]+)"
)
# EBS snapshots: $0.068 per GB-Month of snapshot data stored - ... 12,556.598 GB-Mo USD 853.85
_RE_EBS_SNAP = re.compile(
    r"\$([\d.]+)\s+per\s+GB-?[Mm]onth\s+of\s+snapshot data stored\s+-\s+"
    r".+?([\d,]+\.?\d*)\s+GB-?Mo\s+USD\s+([\d,.\s]+)"
)
# EBS IOPS: $0.0095 per provisioned IOPS-month of gp3 - ... 36,000 IOPS-Mo USD 342.00
_RE_EBS_IOPS = re.compile(
    r"\$([\d.]+)\s+per\s+(?:provisioned\s+)?IOPS-?[Mm]onth\s*(?:of\s+\S+\s+-\s+.+?)?\s*"
    r"([\d,]+)\s+IOPS-?Mo\s+USD\s+([\d,.\s]+)"
)
# EBS throughput: $0.076 per provisioned MiBps-month of gp3 - ... 7.359 GiBps-mo USD 572.74
_RE_EBS_TP = re.compile(
    r"\$([\d.]+)\s+per\s+provisioned\s+MiBps-?[Mm]onth\s+of\s+\S+\s+-\s+"
    r".+?([\d,]+\.?\d*)\s+GiBps-?mo\s+USD\s+([\d,.\s]+)"
)
# VPN: $0.05 per VPN Connection-Hour 720 Hrs USD 36.00
_RE_VPN = re.compile(
    r"\$([\d.]+)\s+per\s+VPN Connection-Hour\s+([\d,]+)\s+Hrs\s+USD\s+([\d,.\s]+)"
)
# EKS: Amazon EKS cluster usage in ... 1,440 Hours USD 144.00
_RE_EKS = re.compile(
    r"Amazon EKS cluster usage in\s+.+?([\d,]+)\s+Hours\s+USD\s+([\d,.\s]+)"
)
# EKS extended: Amazon EKS extended support usage in ... 720 Hours USD 360.00
_RE_EKS_EXT = re.compile(
    r"Amazon EKS extended support usage in\s+.+?([\d,]+)\s+Hours\s+USD\s+([\d,.\s]+)"
)
# S3 storage: $0.023 per GB - first 50 TB / month of storage used 4,532.747 GB-Mo USD 104.25
_RE_S3 = re.compile(
    r"\$([\d.]+)\s+per\s+GB\s+-\s+.+?storage used\s+"
    r"([\d,]+\.?\d*)\s+GB-Mo\s+USD\s+([\d,.\s]+)"
)
# Data transfer internet: $0.138 per GB - ... data transfer out 15,175.762 GB USD 2,094.26
_RE_DT_OUT = re.compile(
    r"\$([\d.]+)\s+per\s+GB\s+-\s+.+?data transfer out\s+"
    r"([\d,]+\.?\d*)\s+GB\s+USD\s+([\d,.\s]+)"
)
# Bandwidth regional: $0.010 per GB - regional data transfer ... 62,936.991 GB USD 629.37
_RE_DT_REG = re.compile(
    r"\$([\d.]+)\s+per\s+GB\s+-\s+regional data transfer\s.+?"
    r"([\d,]+\.?\d*)\s+GB\s+USD\s+([\d,.\s]+)"
)
# SageMaker: $0.184 per Hosting ml.m5.large hour in ... 5,001.477 Hrs USD 920.27
_RE_SAGEMAKER = re.compile(
    r"\$([\d.]+)\s+per\s+(?:Hosting|Processing|Training|JupyterLab|BatchTransform)\s+"
    r"(\S+)\s+hour\s+in\s+.+?([\d,]+\.?\d*)\s+Hrs\s+USD\s+([\d,.\s]+)"
)
# Dedicated fee: Amazon Elastic Compute Cloud Dedicated per Region Fee USD 1,440.00
_RE_DEDICATED_FEE = re.compile(
    r"Amazon Elastic Compute Cloud Dedicated per Region Fee\s+USD\s+([\d,.\s]+)"
)
# CPU credits: $0.05 per vCPU-Hour of T3 CPU Credits 430.636 vCPU-Hours USD 21.53
_RE_CPU_CREDITS = re.compile(
    r"\$([\d.]+)\s+per\s+vCPU-Hour of T3 CPU Credits\s+"
    r"([\d,]+\.?\d*)\s+vCPU-Hours\s+USD\s+([\d,.\s]+)"
)
# VPC Public IPv4: Amazon Virtual Private Cloud Public IPv4 Addresses USD 410.50
_RE_EIP = re.compile(
    r"Amazon Virtual Private Cloud Public IPv4 Addresses\s+USD\s+([\d,.\s]+)"
)
# CloudWatch: AmazonCloudWatch ... USD X (subtotal de CloudWatch)
_RE_CW_SUB = re.compile(
    r"AmazonCloudWatch\s+\S+\s+USD\s+([\d,.\s]+)"
)
# CloudFront subtotal: CloudFront USD 96.29
_RE_CF_SUB = re.compile(r"^CloudFront\s+USD\s+([\d,.\s]+)")
# Config subtotal: Config USD 71.53
_RE_CONFIG_SUB = re.compile(r"^Config\s+USD\s+([\d,.\s]+)")
# Líneas "covered by" — informativas, se saltan.
_RE_COVERED = re.compile(r"covered by\s+(?:EC2 Instance|Compute|SageMaker)\s+Savings")


def _detect_ebs_type(desc: str) -> str:
    """Del texto 'General Purpose (gp3)' o 'Provisioned IOPS SSD (io1)' saca el tipo de EVS."""
    d = desc.lower()
    for aws_key, evs in AWS_DISK_MAP.items():
        if aws_key in d:
            return evs
    if "snapshot" in d:
        return "GPSSD"
    return DEFAULT_DISK_TYPE


def parse_bill(text: str) -> list[BillItem]:
    """Parsea el texto del bill de AWS a items cotizables.

    Salta Savings Plans y Marketplace: no son infra. Todo lo demás se parsea:
    EC2 (Linux/Windows/Dedicated/Spot), EBS, NAT, VPN, EKS, S3, data transfer,
    SageMaker, CloudWatch, CloudFront, VPC, Config, etc.
    """
    items: list[BillItem] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or _RE_COVERED.search(line):
            continue
        # Saltar Savings Plans y Marketplace.
        if "Savings Plan" in line or "Marketplace" in line:
            continue
        # Saltar subtotales de servicio (tienen "USD X" pero no "$X per").
        if " USD " in line and "$" not in line and "per " not in line:
            # Podría ser un subtotal como "EBS USD 7,836.32" — lo capturan
            # los regex específicos de abajo (CloudFront, Config, EIP).
            pass

        # EC2 On-Demand/Dedicated.
        m = _RE_EC2.search(line)
        if m:
            itype = m.group(4)
            hours = float(m.group(5).replace(",", ""))
            cost = _amt(m.group(6))
            os_type = m.group(3).lower()
            dedicated = m.group(2) == "Dedicated"
            specs = AWS_SPECS.get(itype)
            if specs is None:
                items.append(BillItem(
                    kind="passthrough", label=f"EC2 {itype} ({os_type})",
                    aws_cost=cost, is_passthrough=True,
                    note=f"AWS instance type '{itype}' — no mapping to Huawei flavor specs",
                ))
                continue
            qty = _hours_to_qty(hours)
            note = ""
            if dedicated:
                note = "AWS Dedicated instance — in Huawei Cloud this runs on a DeH (Dedicated Host)"
            items.append(BillItem(
                kind="ecs", label=f"EC2 {itype} ({os_type})",
                spec=itype, qty=qty, aws_cost=cost, os_type=os_type,
                vcpus=specs[0], ram_gb=specs[1], note=note,
            ))
            continue

        # EC2 Spot.
        m = _RE_EC2_SPOT.search(line)
        if m:
            itype = m.group(1)
            hours = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            specs = AWS_SPECS.get(itype)
            if specs is None:
                items.append(BillItem(
                    kind="passthrough", label=f"EC2 {itype} Spot",
                    aws_cost=cost, is_passthrough=True,
                    note=f"AWS Spot instance '{itype}' — no mapping",
                ))
                continue
            qty = _hours_to_qty(hours)
            items.append(BillItem(
                kind="ecs", label=f"EC2 {itype} Spot",
                spec=itype, qty=qty, aws_cost=cost, os_type="linux",
                vcpus=specs[0], ram_gb=specs[1],
                note="AWS Spot instance — quoted at on-demand price (Huawei has no Spot)",
            ))
            continue

        # NAT Gateway horas.
        m = _RE_NAT_HRS.search(line)
        if m:
            hours = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="nat", label="NAT Gateway",
                qty=_hours_to_qty(hours), aws_cost=cost,
            ))
            continue

        # NAT Gateway datos.
        m = _RE_NAT_DATA.search(line)
        if m:
            gb = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="nat_data", label=f"NAT data processed — {gb:g} GB",
                size=gb, aws_cost=cost,
            ))
            continue

        # EBS storage.
        m = _RE_EBS.search(line)
        if m:
            desc = m.group(2)
            gb = float(m.group(3).replace(",", ""))
            cost = _amt(m.group(4))
            evs_type = _detect_ebs_type(desc)
            items.append(BillItem(
                kind="evs", label=f"EBS {desc.strip()} — {gb:g} GB",
                spec=evs_type, size=gb, aws_cost=cost,
            ))
            continue

        # EBS snapshots.
        m = _RE_EBS_SNAP.search(line)
        if m:
            gb = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="evs", label=f"EBS snapshots — {gb:g} GB",
                spec="GPSSD", size=gb, aws_cost=cost,
                note="AWS EBS snapshots → EVS backup or OBS storage",
            ))
            continue

        # EBS IOPS.
        m = _RE_EBS_IOPS.search(line)
        if m:
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="passthrough", label="EBS provisioned IOPS",
                aws_cost=cost, is_passthrough=True,
                note="EVS disk types include IOPS — no separate charge in Huawei Cloud",
            ))
            continue

        # EBS throughput.
        m = _RE_EBS_TP.search(line)
        if m:
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="passthrough", label="EBS provisioned throughput",
                aws_cost=cost, is_passthrough=True,
                note="EVS disk types include throughput — no separate charge in Huawei Cloud",
            ))
            continue

        # VPN.
        m = _RE_VPN.search(line)
        if m:
            hours = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="vpn", label="VPN connection",
                qty=_hours_to_qty(hours), aws_cost=cost,
            ))
            continue

        # EKS.
        m = _RE_EKS.search(line)
        if m:
            hours = float(m.group(1).replace(",", ""))
            cost = _amt(m.group(2))
            items.append(BillItem(
                kind="cce", label="EKS cluster (CCE)",
                qty=_hours_to_qty(hours), aws_cost=cost,
            ))
            continue

        # EKS extended support.
        m = _RE_EKS_EXT.search(line)
        if m:
            hours = float(m.group(1).replace(",", ""))
            cost = _amt(m.group(2))
            items.append(BillItem(
                kind="cce", label="EKS extended support (CCE)",
                qty=_hours_to_qty(hours), aws_cost=cost,
            ))
            continue

        # S3 storage.
        m = _RE_S3.search(line)
        if m:
            gb = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="obs_storage", label=f"S3 storage — {gb:g} GB",
                size=gb, aws_cost=cost,
            ))
            continue

        # Data transfer internet.
        m = _RE_DT_OUT.search(line)
        if m:
            gb = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="eip_bw", label=f"Internet data transfer — {gb:g} GB",
                size=gb, aws_cost=cost,
            ))
            continue

        # Data transfer regional.
        m = _RE_DT_REG.search(line)
        if m:
            gb = float(m.group(2).replace(",", ""))
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="eip_bw", label=f"Regional data transfer — {gb:g} GB",
                size=gb, aws_cost=cost,
            ))
            continue

        # SageMaker.
        m = _RE_SAGEMAKER.search(line)
        if m:
            itype = m.group(2)
            hours = float(m.group(3).replace(",", ""))
            cost = _amt(m.group(4))
            specs = AWS_SPECS.get(itype)
            if specs is None:
                items.append(BillItem(
                    kind="passthrough", label=f"SageMaker {itype}",
                    aws_cost=cost, is_passthrough=True,
                    note=f"SageMaker instance '{itype}' — no mapping",
                ))
                continue
            qty = _hours_to_qty(hours)
            items.append(BillItem(
                kind="ecs", label=f"SageMaker {itype}",
                spec=itype, qty=qty, aws_cost=cost, os_type="linux",
                vcpus=specs[0], ram_gb=specs[1],
                note="SageMaker instance → ECS (ModelArts uses ECS underneath)",
            ))
            continue

        # Dedicated fee.
        m = _RE_DEDICATED_FEE.search(line)
        if m:
            cost = _amt(m.group(1))
            items.append(BillItem(
                kind="passthrough", label="EC2 Dedicated per Region Fee",
                aws_cost=cost, is_passthrough=True,
                note="AWS Dedicated Host fee → Huawei Cloud DeH ( Dedicated Host) — quote separately",
            ))
            continue

        # CPU credits.
        m = _RE_CPU_CREDITS.search(line)
        if m:
            cost = _amt(m.group(3))
            items.append(BillItem(
                kind="passthrough", label="T3 CPU Credits",
                aws_cost=cost, is_passthrough=True,
                note="Burstable CPU credits — no equivalent in Huawei Cloud (quoted as general compute)",
            ))
            continue

        # VPC Public IPv4.
        m = _RE_EIP.search(line)
        if m:
            cost = _amt(m.group(1))
            items.append(BillItem(
                kind="eip", label="VPC Public IPv4 addresses",
                aws_cost=cost, is_passthrough=True,
                note="AWS Public IPv4 → EIP — quoted at Huawei EIP rate",
            ))
            continue

        # CloudWatch.
        m = _RE_CW_SUB.search(line)
        if m:
            cost = _amt(m.group(1))
            if cost > 0.01:
                items.append(BillItem(
                    kind="passthrough", label="CloudWatch",
                    aws_cost=cost, is_passthrough=True,
                    note="AWS CloudWatch → Huawei Cloud CES (Cloud Eye Service)",
                ))
            continue

        # CloudFront.
        m = _RE_CF_SUB.match(line)
        if m:
            cost = _amt(m.group(1))
            items.append(BillItem(
                kind="passthrough", label="CloudFront",
                aws_cost=cost, is_passthrough=True,
                note="AWS CloudFront → Huawei Cloud CDN",
            ))
            continue

        # Config.
        m = _RE_CONFIG_SUB.match(line)
        if m:
            cost = _amt(m.group(1))
            items.append(BillItem(
                kind="passthrough", label="AWS Config",
                aws_cost=cost, is_passthrough=True,
                note="AWS Config → Huawei Cloud RMS (Resource Management Service)",
            ))
            continue

    return items


# --- Conversión a QuoteLines ------------------------------------------------

def build_quote_lines(items: list[BillItem], region: str,
                      resolve_flavor=None) -> tuple[list[QuoteLine], list[QuoteLine]]:
    """Convierte BillItems a QuoteLines.

    Devuelve (cotizables, passthrough). Las cotizables van a BSS; las
    passthrough ya tienen el monto de AWS puesto y no se ratean.

    `resolve_flavor` es opcional: la función del flavor_resolver. Si no se
    pasa o falla, el ECS cae a passthrough con el costo de AWS.
    """
    cotizables: list[QuoteLine] = []
    passthrough: list[QuoteLine] = []

    for item in items:
        if item.is_passthrough:
            _add_passthrough(passthrough, item, region)
            continue

        if item.kind == "ecs":
            _build_ecs(cotizables, passthrough, item, region, resolve_flavor)
        elif item.kind == "evs":
            cotizables.append(QuoteLine(
                kind="evs", spec=item.spec, region=region,
                qty=item.qty, size=int(item.size or 0),
                label=item.label, note=item.note,
            ))
        elif item.kind == "nat":
            cotizables.append(QuoteLine(
                kind="nat", spec="nat", region=region,
                qty=item.qty, label=item.label, note=item.note,
            ))
        elif item.kind == "nat_data":
            cotizables.append(QuoteLine(
                kind="nat_data", spec="nat", region=region,
                size=int(item.size or 0), label=item.label,
            ))
        elif item.kind == "eip":
            # EIP de AWS: no sabemos cuántas IPs ni Mbps. Lo pasamos como
            # passthrough con el costo de AWS y una nota.
            _add_passthrough(passthrough, item, region)
        elif item.kind == "eip_bw":
            cotizables.append(QuoteLine(
                kind="eip_bw", spec="19_bgp", region=region,
                size=int(item.size or 0), label=item.label,
            ))
        elif item.kind == "vpn":
            # VPN: producto de BSS de VPC. Si no se puede ratear, queda sin
            # precio y el aviso lo dice.
            cotizables.append(QuoteLine(
                kind="passthrough", spec="vpn", region=region,
                qty=item.qty, label=item.label, note=item.note or
                "AWS VPN → Huawei Cloud VPN Gateway",
            ))
            # Pero también llevar el costo de AWS como referencia.
            passthrough.append(QuoteLine(
                kind="passthrough", spec="vpn_ref", region=region,
                qty=item.qty, label=f"{item.label} — AWS cost reference",
                amount=item.aws_cost, currency="USD", source="aws_bill",
            ))
        elif item.kind == "cce":
            cotizables.append(QuoteLine(
                kind="cce", spec="cce", region=region,
                qty=item.qty, label=item.label, note=item.note,
            ))
        elif item.kind == "obs_storage":
            cotizables.append(QuoteLine(
                kind="obs_storage", spec="STANDARD", region=region,
                size=int(item.size or 0), label=item.label,
            ))
        else:
            _add_passthrough(passthrough, item, region)

    return cotizables, passthrough


def _add_passthrough(out: list[QuoteLine], item: BillItem, region: str) -> None:
    """Una línea que no se puede ratear en BSS: lleva el costo de AWS directo."""
    out.append(QuoteLine(
        kind="passthrough", spec=item.spec or "n/a", region=region,
        qty=item.qty, size=int(item.size) if item.size else None,
        label=item.label,
        amount=item.aws_cost, currency="USD", source="aws_bill",
        note=item.note,
    ))


def _build_ecs(cotizables: list, passthrough: list, item: BillItem,
               region: str, resolve_flavor) -> None:
    """Resuelve el flavor de Huawei para un EC2 de AWS y arma las líneas."""
    if resolve_flavor is None or item.vcpus is None or item.ram_gb is None:
        _add_passthrough(passthrough, item, region)
        return
    try:
        r = resolve_flavor(region=region, vcpus=item.vcpus,
                           ram_gb=item.ram_gb, os_type=item.os_type)
    except Exception as e:  # noqa: BLE001 — si el resolver falla, no tumbar todo.
        logger.warning("flavor resolver falló para %s: %s", item.spec, e)
        _add_passthrough(passthrough, item, region)
        return
    if r is None or r.elegido is None or r.elegido.flavor is None:
        _add_passthrough(passthrough, item, region)
        return

    flavor = r.elegido.flavor.name
    # Armar el pedido de ECS y descomponerlo en líneas.
    from .quote_service import EcsQuoteRequest
    req = EcsQuoteRequest(
        region=region, flavor=flavor,
        system_disk=Disk("", DEFAULT_SYSTEM_DISK_GB),
        qty=item.qty, os_type=item.os_type,
    )
    lns = build_lines(req)
    for ln in lns:
        ln.group = item.label
    # Nota del resolver + nota del item (dedicated, spot, sagemaker).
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


# --- Pipeline completo ------------------------------------------------------

def quote_bill(text: str, region: str, client=None,
               allow_bss: bool = True, resolve_flavor=None) -> QuoteResult:
    """Parsea el bill de AWS y cotiza todo en una sola QuoteResult.

    Las líneas cotizables (ECS, EVS, NAT, CCE, OBS, EIP bw) van a BSS.
    Las passthrough llevan el monto de AWS directo y no se ratean.
    """
    items = parse_bill(text)
    if not items:
        raise QuoteError(
            "no bill items could be parsed from the text. "
            "Make sure the text is from an AWS billing PDF."
        )

    cotizables, passthrough = build_quote_lines(items, region, resolve_flavor)

    # Ratear las cotizables en BSS (o catálogo).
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
        result.source = "aws_bill"

    # Las passthrough van con su monto de AWS.
    result.lines.extend(passthrough)

    # Totales: juntar lo de BSS y lo passthrough.
    result.totals = compute_totals(result.lines)

    # Avisos: si hay passthrough, decir cuánto representa.
    pt_total = sum(ln.amount for ln in passthrough if ln.amount is not None)
    if pt_total > 0:
        result.warnings.append(
            f"Items marked as passthrough ({pt_total:.2f} USD) are priced at "
            "the AWS cost — no direct Huawei Cloud equivalent was found. "
            "See the note on each line for the recommended Huawei service."
        )

    # Avisos de no cotizados.
    for ln in result.lines:
        if ln.amount is None and ln.error:
            result.warnings.append(f"{ln.label or ln.spec}: {ln.error}")

    return result


def bill_summary(items: list[BillItem]) -> dict:
    """Resumen para el modelo: cuántos items de cada kind, total AWS."""
    by_kind: dict[str, list[BillItem]] = {}
    for item in items:
        by_kind.setdefault(item.kind, []).append(item)
    return {
        "kinds": {k: len(v) for k, v in sorted(by_kind.items())},
        "total_aws_usd": round(sum(i.aws_cost for i in items), 2),
        "total_items": len(items),
    }
