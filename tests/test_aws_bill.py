"""Tests del parser de bills de AWS y la migración a cotización de Huawei.

El caso real es: el usuario sube un PDF de su factura de AWS, el agente extrae
el texto y la tool cotiza todo. Estos tests fijan el contrato:

- el parser extrae TODOS los items de infra (ECS, EVS, NAT, VPN, CCE, OBS, etc.);
- Savings Plans y Marketplace se saltan (no son infra);
- las instancias de AWS se mapean a vCPU/RAM para el resolver de flavors;
- los items sin equivalente van como passthrough con el costo de AWS.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

from app.aws_bill import bill_summary, parse_bill

# Fragmentos del bill real (abril 2026, sa-east-1, $48,415 total).
_BILL_LINUX = """
$0.0168 per On Demand Linux t3.micro Instance Hour 720 Hrs USD 12.10
$0.0186 per On Demand Linux t2.micro Instance Hour 5,760 Hrs USD 107.14
$0.0302 per On Demand Linux t3a.small Instance Hour 1,438.394 Hrs USD 43.44
$0.0336 per On Demand Linux t3.small Instance Hour 9,354.517 Hrs USD 314.31
$0.1344 per On Demand Linux t3.large Instance Hour 7,175.314 Hrs USD 964.36
$0.4716 per On Demand Linux c6a.2xlarge Instance Hour 720 Hrs USD 339.55
$0.498 per On Demand Linux i3.xlarge Instance Hour 47.853 Hrs USD 23.83
$0.996 per On Demand Linux i3.2xlarge Instance Hour 135.866 Hrs USD 135.32
$2.046 per On Demand Linux g4dn.4xlarge Instance Hour 16.861 Hrs USD 34.50
"""

_BILL_WINDOWS = """
$0.0856 per On Demand Windows t3.medium Instance Hour 720 Hrs USD 61.63
$0.293 per On Demand Windows r5.large Instance Hour 2,158.558 Hrs USD 632.46
$5.264 per On Demand Windows r5b.8xlarge Instance Hour 720 Hrs USD 3,790.08
$7.896 per On Demand Windows r5b.12xlarge Instance Hour 720 Hrs USD 5,685.12
"""

_BILL_DEDICATED = """
$0.1418 per Dedicated Linux t3.large Instance Hour 178.103 Hrs USD 25.26
$0.402 per Dedicated Linux r5.xlarge Instance Hour 541.669 Hrs USD 230.75
"""

_BILL_SPOT = """
i3.xlarge Linux/UNIX Spot Instance-hour in South America (Sao Paulo) in VPC Zone #2 326.078 Hrs USD 35.39
"""

_BILL_NAT = """
$0.093 per GB Data Processed by NAT Gateways 2,395.27 GB USD 222.76
$0.093 per NAT Gateway Hour 12,240 Hrs USD 1,138.32
"""

_BILL_EBS = """
$0.152 per GB-month of General Purpose (gp3) provisioned storage - South America (Sao Paulo) 22,476.195 GB-Mo USD 3,416.38
$0.19 per GB-month of General Purpose SSD (gp2) provisioned storage - South America (Sao Paulo) 11,065 GB-Mo USD 2,102.35
$0.238 per GB-month of Provisioned IOPS SSD (io1) provisioned storage - South America (Sao Paulo) 1,542 GB-Mo USD 367.00
$0.068 per GB-Month of snapshot data stored - South America (Sao Paulo) 12,556.598 GB-Mo USD 853.85
$0.0095 per provisioned IOPS-month of gp3 - South America (Sao Paulo) 36,000 IOPS-Mo USD 342.00
$0.076 per provisioned MiBps-month of gp3 - South America (Sao Paulo) 7.359 GiBps-mo USD 572.74
"""

_BILL_VPN_EKS_S3 = """
$0.05 per VPN Connection-Hour 720 Hrs USD 36.00
Amazon EKS cluster usage in South America (Sao Paulo) 1,440 Hours USD 144.00
Amazon EKS extended support usage in South America (Sao Paulo) 720 Hours USD 360.00
$0.023 per GB - first 50 TB / month of storage used 4,532.747 GB-Mo USD 104.25
"""

_BILL_DATA_TRANSFER = """
$0.010 per GB - regional data transfer - in/out/between EC2 AZs or using elastic IPs or ELB 62,936.991 GB USD 629.37
$0.138 per GB - next 40 TB / month data transfer out 15,175.762 GB USD 2,094.26
$0.150 per GB - up to 10 TB / month data transfer out 10,240 GB USD 1,536.00
"""

_BILL_SAGEMAKER = """
$0.184 per Hosting ml.m5.large hour in South America (Sao Paulo) 5,001.477 Hrs USD 920.27
$1.469 per JupyterLab ml.m5.4xlarge hour in South America (Sao Paulo) 1,115.059 Hrs USD 1,638.02
$2.938 per JupyterLab ml.m5.8xlarge hour in South America (Sao Paulo) 329.184 Hrs USD 967.14
$3.859 per JupyterLab ml.r5.8xlarge hour in South America (Sao Paulo) 300.861 Hrs USD 1,161.02
"""

_BILL_SAVINGS_PLANS = """
Savings Plans for AWS Compute usage USD 13,611.86
1 year No Upfront Compute Savings Plan 720 Hrs USD 4,760.64
1 year No Upfront r5b EC2 Instance Savings Plan in sa-east-1 546 Hrs USD 4,222.76
"""

_BILL_PASSTHROUGH = """
Amazon Elastic Compute Cloud Dedicated per Region Fee USD 1,440.00
$0.05 per vCPU-Hour of T3 CPU Credits 430.636 vCPU-Hours USD 21.53
Amazon Virtual Private Cloud Public IPv4 Addresses USD 410.5
CloudFront USD 96.29
Config USD 71.53
"""

_BILL_COVERED = """
t3.micro Linux instance usage in sa-east-1 covered by EC2 Instance Savings Plans 720 Hrs (USD 12.09)
t3.small Linux instance usage covered by Compute Savings Plans 507.08 Hrs (USD 17.04)
"""

_FULL_BILL = "\n".join([
    _BILL_LINUX, _BILL_WINDOWS, _BILL_DEDICATED, _BILL_SPOT, _BILL_NAT,
    _BILL_EBS, _BILL_VPN_EKS_S3, _BILL_DATA_TRANSFER, _BILL_SAGEMAKER,
    _BILL_SAVINGS_PLANS, _BILL_PASSTHROUGH, _BILL_COVERED,
])


# --- Parser -----------------------------------------------------------------


def test_parsea_todas_las_instancias_linux():
    """Sin esto el Excel cotiza 14 instancias y deja 5 como 'pendiente'."""
    items = [i for i in parse_bill(_BILL_LINUX) if i.kind == "ecs"]
    assert len(items) == 9  # t3.micro, t2.micro, t3a.small, t3.small, t3.large, c6a.2xlarge, i3.xlarge, i3.2xlarge, g4dn.4xlarge
    # t2.micro: 5,760 Hrs → 8 instancias.
    t2 = next(i for i in items if "t2.micro" in i.label)
    assert t2.qty == 8
    assert t2.vcpus == 1 and t2.ram_gb == 1
    # i3.xlarge: storage-optimized, pero se mapea a vCPU/RAM igual.
    i3 = next(i for i in items if "i3.xlarge" in i.label)
    assert i3.vcpus == 2 and i3.ram_gb == 15.25
    # g4dn.4xlarge: GPU, pero se mapea a vCPU/RAM igual.
    g4 = next(i for i in items if "g4dn" in i.label)
    assert g4.vcpus == 16 and g4.ram_gb == 64


def test_parsea_todas_las_instancias_windows():
    """Windows tiene que aparecer: r5b.8xlarge ($3,790) y r5b.12xlarge ($5,685)
    son los items más caros del bill y no se pueden dejar afuera."""
    items = [i for i in parse_bill(_BILL_WINDOWS) if i.kind == "ecs"]
    assert len(items) == 4
    r5b12 = next(i for i in items if "r5b.12xlarge" in i.label)
    assert r5b12.os_type == "windows"
    assert r5b12.vcpus == 48 and r5b12.ram_gb == 384
    assert r5b12.aws_cost == 5685.12


def test_parsea_instancias_dedicadas():
    """Las dedicated no se saltan: se cotizan como ECS con nota de DeH."""
    items = [i for i in parse_bill(_BILL_DEDICATED) if i.kind == "ecs"]
    assert len(items) == 2
    assert all("DeH" in i.note for i in items)


def test_parsea_spot():
    items = [i for i in parse_bill(_BILL_SPOT) if i.kind == "ecs"]
    assert len(items) == 1
    assert "Spot" in items[0].label
    assert "on-demand" in items[0].note


def test_parsea_nat_gateway():
    """NAT = instancia + datos. Dos items, no uno."""
    items = parse_bill(_BILL_NAT)
    nat = [i for i in items if i.kind == "nat"]
    nat_data = [i for i in items if i.kind == "nat_data"]
    assert len(nat) == 1 and len(nat_data) == 1
    # 12,240 Hrs → 17 instancias.
    assert nat[0].qty == 17
    assert nat_data[0].size == 2395.27


def test_parsea_ebs_storage():
    """EBS es $7,836 — no se puede dejar como 'pendiente'."""
    items = [i for i in parse_bill(_BILL_EBS) if i.kind == "evs"]
    # gp3, gp2, io1, snapshots = 4 líneas de EVS.
    assert len(items) == 4
    gp3 = next(i for i in items if "gp3" in i.label.lower() or "GPSSD" in i.spec)
    assert gp3.spec == "GPSSD"
    assert gp3.size == 22476.195
    # IOPS y throughput van como passthrough (EVS los incluye).
    pt = [i for i in parse_bill(_BILL_EBS) if i.kind == "passthrough"]
    assert len(pt) == 2


def test_parsea_vpn_y_eks_y_s3():
    items = parse_bill(_BILL_VPN_EKS_S3)
    vpn = [i for i in items if i.kind == "vpn"]
    cce = [i for i in items if i.kind == "cce"]
    obs = [i for i in items if i.kind == "obs_storage"]
    assert len(vpn) == 1
    assert len(cce) == 2  # cluster + extended support
    assert len(obs) == 1
    assert obs[0].size == 4532.747


def test_parsea_data_transfer():
    """Data transfer es $4,260 — bandwidth cotizable como EIP bw."""
    items = [i for i in parse_bill(_BILL_DATA_TRANSFER) if i.kind == "eip_bw"]
    assert len(items) == 3
    total_gb = sum(i.size for i in items)
    assert total_gb > 80000  # 62,936 + 15,175 + 10,240


def test_parsea_sagemaker():
    """SageMaker instances son ECS comunes (ml.m5.large = m5.large)."""
    items = [i for i in parse_bill(_BILL_SAGEMAKER) if i.kind == "ecs"]
    assert len(items) == 4
    ml = next(i for i in items if "ml.m5.large" in i.label)
    assert ml.vcpus == 2 and ml.ram_gb == 8


def test_salta_savings_plans():
    """Savings Plans no son infra: se saltan."""
    items = parse_bill(_BILL_SAVINGS_PLANS)
    assert items == []


def test_salta_lineas_covered_by():
    """Las líneas 'covered by Savings Plans' son informativas: se saltan."""
    items = parse_bill(_BILL_COVERED)
    assert items == []


def test_parsea_passthrough():
    """Dedicated fee, CPU credits, EIP, CloudFront, Config → passthrough."""
    items = parse_bill(_BILL_PASSTHROUGH)
    pt = [i for i in items if i.kind == "passthrough"]
    eip = [i for i in items if i.kind == "eip"]
    assert len(pt) >= 3  # dedicated fee, CPU credits, CloudFront, Config
    assert len(eip) == 1
    # El dedicated fee lleva el monto de AWS.
    deh = next(i for i in pt if "Dedicated" in i.label)
    assert deh.aws_cost == 1440.00


def test_no_deja_nada_pendiente():
    """El bill entero se parsea sin dejar items sueltos. Todo es ECS, EVS,
    NAT, VPN, CCE, OBS, EIP, passthrough — nada se pierde."""
    items = parse_bill(_FULL_BILL)
    valid_kinds = {"ecs", "evs", "nat", "nat_data", "eip", "eip_bw",
                   "vpn", "cce", "obs_storage", "passthrough"}
    for item in items:
        assert item.kind in valid_kinds, f"kind desconocido: {item.kind}"
    # Savings Plans no aparecen.
    assert not any("Savings" in i.label for i in items)
    # Hay items de cada tipo mayor.
    kinds = {i.kind for i in items}
    assert "ecs" in kinds
    assert "evs" in kinds
    assert "nat" in kinds
    assert "cce" in kinds


def test_bill_summary():
    items = parse_bill(_FULL_BILL)
    s = bill_summary(items)
    assert s["total_items"] > 20
    assert s["total_aws_usd"] > 30000  # sin Savings Plans, pero con todo lo demás
    assert "ecs" in s["kinds"]
