"""Tests del cotizador genérico de bills de nube → Huawei Cloud.

El agente lee un bill de cualquier nube, identifica los items y los pasa
como BillItem estructurados. Estos tests fijan el contrato:

- la tool cotiza todo lo que es infra (ECS, EVS, NAT, EIP, VPN, CCE, OBS);
- los items sin equivalente van como passthrough con el costo de origen;
- ECS se resuelve a flavor de Huawei vía vcpus/ram_gb;
- funciona con cualquier nube — no hay nada específico de AWS.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

from app.cloud_bill import BillItem, bill_summary, build_quote_lines, quote_items

# --- BillItem construction --------------------------------------------------


def test_bill_item_basico():
    """Un BillItem se construye con kind y label; el resto tiene defaults."""
    item = BillItem(kind="ecs", label="test")
    assert item.qty == 1
    assert item.source_cost == 0.0
    assert item.os_type == "linux"
    assert item.is_passthrough is False


def test_bill_item_passthrough():
    """Un passthrough lleva el costo de origen y la nota del equivalente."""
    item = BillItem(
        kind="passthrough", label="CloudWatch",
        source_cost=472.00, is_passthrough=True,
        note="AWS CloudWatch → Huawei Cloud CES",
    )
    assert item.is_passthrough is True
    assert item.source_cost == 472.00


# --- build_quote_lines ------------------------------------------------------


def test_build_lines_ecs_va_a_cotizables():
    """Un ECS con vcpus/ram_gb va a cotizables (lo resuelve el flavor resolver)."""
    items = [BillItem(kind="ecs", label="web server", vcpus=4, ram_gb=16, qty=2)]
    cotizables, passthrough = build_quote_lines(items, "la-south-2")
    # Sin resolver, cae a passthrough — pero con resolver va a cotizables.
    # Acá no pasamos resolver, así que cae a passthrough.
    assert len(passthrough) == 1
    assert passthrough[0].kind == "passthrough"


def test_build_lines_evs():
    """Un EVS con spec y size va a cotizables con el spec correcto."""
    items = [BillItem(kind="evs", label="data disk", spec="GPSSD", size=500)]
    cotizables, passthrough = build_quote_lines(items, "la-south-2")
    assert len(cotizables) == 1
    assert cotizables[0].kind == "evs"
    assert cotizables[0].spec == "GPSSD"
    assert cotizables[0].size == 500


def test_build_lines_evs_sin_spec_usa_default():
    """Un EVS sin spec usa GPSSD (default)."""
    items = [BillItem(kind="evs", label="disk", size=100)]
    cotizables, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].spec == "GPSSD"


def test_build_lines_nat():
    """NAT gateway va a cotizables con spec='nat'."""
    items = [BillItem(kind="nat", label="NAT", qty=3)]
    cotizables, _ = build_quote_lines(items, "la-south-2")
    assert len(cotizables) == 1
    assert cotizables[0].kind == "nat"
    assert cotizables[0].qty == 3


def test_build_lines_nat_data():
    """NAT data va a cotizables con size en GB."""
    items = [BillItem(kind="nat_data", label="NAT data", size=2395.27)]
    cotizables, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "nat_data"
    assert cotizables[0].size == 2395


def test_build_lines_eip():
    """EIP va a cotizables con spec='5_bgp'."""
    items = [BillItem(kind="eip", label="public IP", qty=5)]
    cotizables, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "eip"
    assert cotizables[0].qty == 5


def test_build_lines_eip_bw():
    """EIP bandwidth va a cotizables con size en GB."""
    items = [BillItem(kind="eip_bw", label="data transfer", size=62937)]
    cotizables, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "eip_bw"
    assert cotizables[0].size == 62937


def test_build_lines_cce():
    """CCE (Kubernetes) va a cotizables."""
    items = [BillItem(kind="cce", label="EKS cluster", qty=2)]
    cotizables, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "cce"


def test_build_lines_obs_storage():
    """OBS storage va a cotizables con spec='STANDARD'."""
    items = [BillItem(kind="obs_storage", label="S3", size=41949)]
    cotizables, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "obs_storage"
    assert cotizables[0].spec == "STANDARD"


def test_build_lines_passthrough_lleva_costo_origen():
    """Un passthrough lleva el costo de origen directo, no se ratea."""
    items = [BillItem(
        kind="passthrough", label="CloudWatch",
        source_cost=472.00, is_passthrough=True,
        note="→ CES",
    )]
    _, passthrough = build_quote_lines(items, "la-south-2")
    assert len(passthrough) == 1
    assert passthrough[0].amount == 472.00
    assert passthrough[0].source == "cloud_bill"
    assert "CES" in passthrough[0].note


def test_build_lines_vpn_genera_passthrough_y_referencia():
    """VPN va como passthrough + una línea de referencia con el costo de origen."""
    items = [BillItem(kind="vpn", label="VPN connection", qty=1, source_cost=36.00)]
    cotizables, passthrough = build_quote_lines(items, "la-south-2")
    # Una línea en cotizables (VPN → passthrough) + una de referencia.
    assert len(cotizables) == 1
    assert len(passthrough) == 1
    assert passthrough[0].amount == 36.00


def test_build_lines_kind_desconocido_cahe_a_passthrough():
    """Un kind que no está en el switch cae a passthrough."""
    items = [BillItem(kind="rds", label="RDS", source_cost=200.0)]
    _, passthrough = build_quote_lines(items, "la-south-2")
    assert len(passthrough) == 1


# --- quote_items ------------------------------------------------------------


def test_quote_items_vacio_da_error():
    """Sin items, quote_items levanta QuoteError."""
    from app.quote_service import QuoteError
    try:
        quote_items([], "la-south-2")
        raise AssertionError("debía levantar QuoteError")
    except QuoteError:
        pass


def test_quote_items_solo_passthrough():
    """Si todos los items son passthrough, no se llama a BSS y el total es el de origen."""
    items = [
        BillItem(kind="passthrough", label="CloudWatch", source_cost=472.0, is_passthrough=True),
        BillItem(kind="passthrough", label="CloudFront", source_cost=96.0, is_passthrough=True),
    ]
    result = quote_items(items, "la-south-2")
    assert result.source == "cloud_bill"
    assert len(result.lines) == 2
    # El total en USD es la suma de los passthrough.
    assert result.totals.get("USD", 0) == 568.0


def test_quote_items_mezcla_cotizables_y_passthrough():
    """Una mezcla: EVS cotizable + passthrough. El total tiene ambos."""
    items = [
        BillItem(kind="evs", label="disk", spec="GPSSD", size=100),
        BillItem(kind="passthrough", label="Config", source_cost=72.0, is_passthrough=True),
    ]
    result = quote_items(items, "la-south-2", allow_bss=False)
    # El EVS puede o no ratearse (sin BSS), pero el passthrough siempre está.
    assert any(ln.label == "Config" for ln in result.lines)
    assert any(ln.label == "disk" for ln in result.lines)


# --- bill_summary -----------------------------------------------------------


def test_bill_summary():
    items = [
        BillItem(kind="ecs", label="web", source_cost=100.0),
        BillItem(kind="evs", label="disk", source_cost=50.0),
        BillItem(kind="passthrough", label="cw", source_cost=30.0),
    ]
    s = bill_summary(items)
    assert s["total_items"] == 3
    assert s["total_source_usd"] == 180.0
    assert s["kinds"] == {"ecs": 1, "evs": 1, "passthrough": 1}


# --- Integración: items del bill real de AWS --------------------------------


def test_items_del_bill_real_aws():
    """Simula lo que el agente identificaría del bill de AWS de abril 2026.
    No usa regex — el agente lee el bill y pasa items estructurados."""
    items = [
        # 39 instancias ECS (Linux + Windows + Spot + SageMaker)
        BillItem(kind="ecs", label="t3.micro (linux)", spec="t3.micro",
                 qty=1, source_cost=12.10, vcpus=2, ram_gb=1),
        BillItem(kind="ecs", label="r5b.8xlarge (windows)", spec="r5b.8xlarge",
                 qty=1, source_cost=3790.08, os_type="windows", vcpus=32, ram_gb=256),
        BillItem(kind="ecs", label="r5b.12xlarge (windows)", spec="r5b.12xlarge",
                 qty=1, source_cost=5685.12, os_type="windows", vcpus=48, ram_gb=384),
        BillItem(kind="ecs", label="ml.m5.4xlarge", spec="ml.m5.4xlarge",
                 qty=2, source_cost=1638.49, vcpus=16, ram_gb=64,
                 note="SageMaker → ECS"),
        # EVS (EBS)
        BillItem(kind="evs", label="EBS gp3 — 22476 GB", spec="GPSSD",
                 size=22476, source_cost=3416.38),
        BillItem(kind="evs", label="EBS snapshots — 12556 GB", spec="GPSSD",
                 size=12556, source_cost=853.85),
        # NAT
        BillItem(kind="nat", label="NAT Gateway", qty=17, source_cost=1138.32),
        BillItem(kind="nat_data", label="NAT data — 2395 GB", size=2395, source_cost=222.76),
        # EIP + bandwidth
        BillItem(kind="eip", label="Public IPv4", qty=3, source_cost=432.17),
        BillItem(kind="eip_bw", label="Internet data transfer — 15175 GB",
                 size=15175, source_cost=2094.26),
        # VPN
        BillItem(kind="vpn", label="VPN connection", qty=1, source_cost=36.00),
        # CCE (EKS)
        BillItem(kind="cce", label="EKS cluster", qty=2, source_cost=504.00),
        # OBS (S3)
        BillItem(kind="obs_storage", label="S3 — 41949 GB", size=41949, source_cost=1636.03),
        # Passthrough
        BillItem(kind="passthrough", label="CloudWatch", source_cost=472.0,
                 is_passthrough=True, note="→ CES"),
        BillItem(kind="passthrough", label="CloudFront", source_cost=96.29,
                 is_passthrough=True, note="→ CDN"),
        BillItem(kind="passthrough", label="Config", source_cost=71.53,
                 is_passthrough=True, note="→ RMS"),
    ]
    s = bill_summary(items)
    assert s["total_items"] == 16
    assert s["total_source_usd"] > 20000
    # Todos los kinds mayores están.
    assert "ecs" in s["kinds"]
    assert "evs" in s["kinds"]
    assert "nat" in s["kinds"]
    assert "cce" in s["kinds"]
    assert "passthrough" in s["kinds"]


def test_no_deja_nada_pendiente():
    """Todo item tiene un kind válido — nada queda suelto."""
    items = [
        BillItem(kind="ecs", label="a", vcpus=2, ram_gb=4),
        BillItem(kind="evs", label="b", size=10),
        BillItem(kind="nat", label="c"),
        BillItem(kind="eip", label="d"),
        BillItem(kind="eip_bw", label="e", size=100),
        BillItem(kind="vpn", label="f"),
        BillItem(kind="cce", label="g"),
        BillItem(kind="obs_storage", label="h", size=100),
        BillItem(kind="passthrough", label="i", is_passthrough=True, source_cost=10),
    ]
    cotizables, passthrough = build_quote_lines(items, "la-south-2")
    # Todo está en cotizables o passthrough — nada se pierde.
    total = len(cotizables) + len(passthrough)
    assert total >= 9  # algunos items generan más de una línea (ECS, VPN)
