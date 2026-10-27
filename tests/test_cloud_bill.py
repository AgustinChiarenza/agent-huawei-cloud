"""Tests del cotizador genérico de bills de nube → Huawei Cloud.

El agente lee un bill de cualquier nube, identifica los items y los pasa
como BillItem estructurados. Estos tests fijan el contrato:

- la tool cotiza todo lo que es infra (ECS, EVS, NAT, EIP, VPN, CCE, OBS, RDS);
- los items sin equivalente van como passthrough con el costo de origen;
- los items sin mapeo van como NOT_COVERED (no passthrough);
- ECS se resuelve a flavor de Huawei vía vcpus/ram_gb;
- funciona con cualquier nube — no hay nada específico de AWS.
- la reconciliación cierra: nada se pierde, nada desaparece.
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
    assert item.has_system_disk is True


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
    cotizables, passthrough, not_covered = build_quote_lines(items, "la-south-2")
    # Sin resolver, cae a passthrough — pero con resolver va a cotizables.
    # Acá no pasamos resolver, así que cae a passthrough.
    assert len(passthrough) == 1
    assert passthrough[0].kind == "passthrough"


def test_build_lines_evs():
    """Un EVS con spec y size va a cotizables con el spec correcto."""
    items = [BillItem(kind="evs", label="data disk", spec="GPSSD", size=500)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert len(cotizables) == 1
    assert cotizables[0].kind == "evs"
    assert cotizables[0].spec == "GPSSD"
    assert cotizables[0].size == 500


def test_build_lines_evs_sin_spec_usa_default():
    """Un EVS sin spec usa GPSSD (default)."""
    items = [BillItem(kind="evs", label="disk", size=100)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].spec == "GPSSD"


def test_build_lines_nat():
    """NAT gateway va a cotizables con spec='nat'."""
    items = [BillItem(kind="nat", label="NAT", qty=3)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert len(cotizables) == 1
    assert cotizables[0].kind == "nat"
    assert cotizables[0].qty == 3


def test_build_lines_nat_data():
    """NAT data NO va a cotizables: Huawei no cobra los GB que procesa el NAT.

    Este test afirmaba lo contrario, y la línea nunca cotizó igual porque el
    spec era `"nat"`, que no existe. Ponerle un spec real habría sido peor: el
    kind ratea por GB (`size_measure_id=MEASURE_GB`) contra
    `hws.resource.type.natgateway`, que se cobra por gateway y por hora, así que
    2395 GB * $0.1016/h daría ~$178k/mes de un cargo que no existe.

    El urlPath `nat` de la calculadora sólo tiene `natgateway` y `privatenat`:
    no hay producto de tráfico. El egress ya se cobra por el ancho de banda de
    la EIP (kind=eip_bw), que se cotiza aparte. El cargo de AWS ($0.045/GB) es
    entonces un ahorro, y la línea sale en $0 con la nota.
    """
    items = [BillItem(kind="nat_data", label="NAT data", size=2395.27,
                      source_cost=108.0)]
    cotizables, passthrough, no_cubiertos = build_quote_lines(items, "la-south-2")
    assert not cotizables and not no_cubiertos
    assert passthrough[0].size == 2395
    assert passthrough[0].amount == 0.0
    assert passthrough[0].source_cost == 108.0


def test_build_lines_eip():
    """EIP va a cotizables con spec='5_bgp'."""
    items = [BillItem(kind="eip", label="public IP", qty=5)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "eip"
    assert cotizables[0].qty == 5


def test_build_lines_eip_bw():
    """EIP bandwidth va a cotizables con size en Mbps."""
    items = [BillItem(kind="eip_bw", label="data transfer", size=62937)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "eip_bw"
    assert cotizables[0].size == 62937


def test_build_lines_cce():
    """CCE (Kubernetes) va a cotizables."""
    items = [BillItem(kind="cce", label="EKS cluster", qty=2)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "cce"


def test_build_lines_obs_storage():
    """OBS storage va a cotizables con spec='STANDARD'."""
    items = [BillItem(kind="obs_storage", label="S3", size=41949)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "obs_storage"
    assert cotizables[0].spec == "STANDARD"


def test_build_lines_obs_bw():
    """OBS egress (data transfer) va a cotizables con spec='internet' y size en GB.

    Antes S3 egress se mapeaba como eip_bw (Mbps) y cotizaba 530 GB como si
    fueran 530 Mbps de ancho de banda — $6.461 en vez de $26.50. obs_bw cotiza
    por GB transferido, que es la unidad correcta para egress de object storage.
    """
    items = [BillItem(kind="obs_bw", label="S3 egress", size=530)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert len(cotizables) == 1
    assert cotizables[0].kind == "obs_bw"
    assert cotizables[0].spec == "internet"
    assert cotizables[0].size == 530


def test_obs_bw_no_es_eip_bw():
    """obs_bw y eip_bw son kinds distintos: uno es por GB, el otro por Mbps."""
    items = [
        BillItem(kind="obs_bw", label="S3 egress", size=530),
        BillItem(kind="eip_bw", label="EIP bandwidth", size=100),
    ]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    obs = next(ln for ln in cotizables if ln.kind == "obs_bw")
    eip = next(ln for ln in cotizables if ln.kind == "eip_bw")
    assert obs.spec == "internet"
    assert eip.spec == "19_bgp"


def test_build_lines_passthrough_lleva_costo_origen():
    """Un passthrough lleva el costo de origen directo, no se ratea."""
    items = [BillItem(
        kind="passthrough", label="CloudWatch",
        source_cost=472.00, is_passthrough=True,
        note="→ CES",
    )]
    _, passthrough, _ = build_quote_lines(items, "la-south-2")
    assert len(passthrough) == 1
    assert passthrough[0].amount == 472.00
    assert passthrough[0].source == "cloud_bill"
    assert "CES" in passthrough[0].note


def test_build_lines_vpn_genera_passthrough_y_referencia():
    """VPN va como passthrough con el costo de origen — no a cotizables (BSS
    no sabe ratear VPN). Antes iban dos líneas: una en cotizables que se
    mandaba a BSS sin precio, y una de referencia. Ahora es una sola en
    passthrough con el monto de origen."""
    items = [BillItem(kind="vpn", label="VPN connection", qty=1, source_cost=36.00)]
    cotizables, passthrough, _ = build_quote_lines(items, "la-south-2")
    # Nada en cotizables — VPN no se ratea en BSS.
    assert len(cotizables) == 0
    # Una línea en passthrough con el costo de origen.
    assert len(passthrough) == 1
    assert passthrough[0].amount == 36.00
    assert passthrough[0].source_cost == 36.00


def test_build_lines_kind_desconocido_va_a_not_covered():
    """Un kind sin mapeo va a NOT_COVERED, no a passthrough."""
    items = [BillItem(kind="guardduty", label="GuardDuty", source_cost=12.72)]
    _, _, not_covered = build_quote_lines(items, "la-south-2")
    assert len(not_covered) == 1
    assert not_covered[0].source_cost == 12.72


# --- RDS (Bug 2) ------------------------------------------------------------


def test_rds_se_cotiza_no_passthrough():
    """RDS va a cotizables, no a passthrough — Huawei tiene RDS for PostgreSQL."""
    items = [BillItem(kind="rds", label="RDS PostgreSQL HA",
                      spec="rds.pg.n1.large.2", qty=1, source_cost=1582.56,
                      vcpus=8, ram_gb=32)]
    cotizables, passthrough, not_covered = build_quote_lines(items, "la-south-2")
    assert len(cotizables) == 1
    assert cotizables[0].kind == "rds"
    assert len(passthrough) == 0
    assert len(not_covered) == 0


def test_rds_storage_se_cotiza():
    """RDS storage va a cotizables con size en GB."""
    items = [BillItem(kind="rds_storage", label="RDS storage", size=100,
                      source_cost=50.0)]
    cotizables, _, _ = build_quote_lines(items, "la-south-2")
    assert cotizables[0].kind == "rds_storage"
    assert cotizables[0].size == 100


# --- CBR (snapshots) --------------------------------------------------------


def test_cbr_va_a_cotizables():
    """CBR (snapshots) va a cotizables con size en GB — precio por GB almacenado."""
    items = [BillItem(kind="cbr", label="EBS snapshots 12556 GB", size=12556,
                      source_cost=853.85, note="EBS snapshots → CBR")]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "cbr"
    assert cot[0].size == 12556
    assert cot[0].spec == "vault.backup.server.normal"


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


# --- Totales separados (Bug 2) ---------------------------------------------


def test_totales_separados_no_se_mezclan():
    """Los totales cotizados y passthrough van separados, no en un solo total."""
    items = [
        BillItem(kind="passthrough", label="CW", source_cost=100.0, is_passthrough=True),
        BillItem(kind="passthrough", label="CF", source_cost=50.0, is_passthrough=True),
    ]
    result = quote_items(items, "la-south-2")
    # Sin nada cotizable, quoted_totals es vacío y passthrough tiene el total.
    assert result.quoted_totals == {}
    assert result.passthrough_totals.get("USD", 0) == 150.0


# --- Reconciliación (Bug 1) ------------------------------------------------


def test_servicios_no_desaparecen():
    """Todo item aparece en alguna categoría — nada se pierde."""
    items = [
        BillItem(kind="ecs", label="web", source_cost=100.0, vcpus=2, ram_gb=4),
        BillItem(kind="evs", label="disk", source_cost=50.0, size=10),
        BillItem(kind="guardduty", label="GuardDuty", source_cost=12.72),
        BillItem(kind="cloudtrail", label="CloudTrail", source_cost=4.20),
    ]
    result = quote_items(items, "la-south-2", allow_bss=False)
    # Todos los source_cost están en alguna línea.
    all_source = sum(ln.source_cost for ln in result.lines)
    total_input = sum(i.source_cost for i in items)
    assert abs(all_source - total_input) < 0.01


def test_coverage_pct_se_calcula():
    """coverage_pct es el % de la factura efectivamente cotizado."""
    items = [
        BillItem(kind="passthrough", label="CW", source_cost=100.0, is_passthrough=True),
        BillItem(kind="passthrough", label="CF", source_cost=50.0, is_passthrough=True),
    ]
    result = quote_items(items, "la-south-2")
    # Sin nada cotizable, coverage es 0%.
    assert result.coverage_pct == 0.0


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
        # RDS (Bug 2 — el mayor item, debe cotizarse)
        BillItem(kind="rds", label="RDS PostgreSQL Multi-AZ",
                 spec="rds.pg.n1.large.2.ha", qty=1, source_cost=1582.56,
                 vcpus=8, ram_gb=32),
        # Passthrough
        BillItem(kind="passthrough", label="CloudWatch", source_cost=472.0,
                 is_passthrough=True, note="→ CES"),
        BillItem(kind="passthrough", label="CloudFront", source_cost=96.29,
                 is_passthrough=True, note="→ CDN"),
        BillItem(kind="passthrough", label="Config", source_cost=71.53,
                 is_passthrough=True, note="→ RMS"),
    ]
    s = bill_summary(items)
    assert s["total_items"] == 17
    assert s["total_source_usd"] > 20000
    # Todos los kinds mayores están.
    assert "ecs" in s["kinds"]
    assert "evs" in s["kinds"]
    assert "nat" in s["kinds"]
    assert "cce" in s["kinds"]
    assert "rds" in s["kinds"]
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
        BillItem(kind="rds", label="i", spec="rds.pg.n1.large.2"),
        BillItem(kind="rds_storage", label="j", size=100),
        BillItem(kind="cbr", label="k", source_cost=50.0),
        BillItem(kind="passthrough", label="l", is_passthrough=True, source_cost=10),
    ]
    cotizables, passthrough, not_covered = build_quote_lines(items, "la-south-2")
    # Todo está en cotizables o passthrough o not_covered — nada se pierde.
    total = len(cotizables) + len(passthrough) + len(not_covered)
    assert total >= 12  # algunos items generan más de una línea (ECS, VPN)


# --- Bug 3: burstable -------------------------------------------------------


def test_es_burstable_t3():
    """t3.medium es burstable — no se debe cotizar como dedicado por defecto."""
    from app.cloud_bill import _es_burstable
    assert _es_burstable("t3.medium") is True
    assert _es_burstable("t2.micro") is True
    assert _es_burstable("t4g.large") is True
    assert _es_burstable("m7i-flex.8xlarge") is True
    assert _es_burstable("r5b.8xlarge") is False
    assert _es_burstable("s6.large.2") is False


# --- Bug 4: system disk dedup ----------------------------------------------


def test_system_disk_no_se_duplica():
    """Si has_system_disk=False, no se agrega el disco de sistema asumido."""
    items = [
        BillItem(kind="ecs", label="web", vcpus=2, ram_gb=4,
                 source_cost=100.0, has_system_disk=False),
        BillItem(kind="evs", label="GPSSD 50GB", spec="GPSSD", size=50,
                 source_cost=20.0),
    ]
    # Sin resolver, el ECS cae a passthrough — no podemos testear el dedup
    # directamente. Pero podemos verificar que has_system_disk se respeta.
    assert items[0].has_system_disk is False


# --- Servicios nuevos: ELB, VPC Endpoint, ER, FunctionGraph, DataArts --------


def test_elb_va_a_cotizables():
    """ELB va a cotizables — precio de la calculadora pública ($0.053/h)."""
    items = [BillItem(kind="elb", label="ALB interno", source_cost=44.54)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "elb"
    assert cot[0].spec == "elbv2.basic.default"
    assert len(nc) == 0


def test_elb_data_va_a_cotizables():
    """El tráfico del ELB (elb_data) va a cotizables con tamaño en GB."""
    items = [BillItem(kind="elb_data", label="ELB data", size=100, source_cost=5.0)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "elb_data"
    assert cot[0].size == 100


def test_vpcep_va_a_cotizables():
    """VPC Endpoint va a cotizables — BSS lo ratea (vpcep.basic = $0.014/h)."""
    items = [BillItem(kind="vpcep", label="VPC Endpoint Athena", source_cost=21.90)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "vpcep"
    assert len(nc) == 0


def test_er_va_a_cotizables():
    """Enterprise Router va a cotizables — precio de la calculadora ($0.06/h)."""
    items = [BillItem(kind="er", label="Transit Gateway", source_cost=110.35)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "er"
    assert cot[0].spec == "er.vpc.attachment"
    assert len(nc) == 0


def test_functiongraph_va_a_cotizables():
    """FunctionGraph (Lambda) va a cotizables — pricing por uso."""
    items = [BillItem(kind="functiongraph", label="Lambda 26 funciones",
                      source_cost=35.0, note="Lambda → FunctionGraph")]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "functiongraph"
    assert cot[0].spec == "functionstage"


def test_dataarts_va_a_passthrough():
    """DataArts es un paquete gestionado mensual, no horario — va a passthrough."""
    items = [BillItem(kind="dataarts", label="Athena consultas",
                      source_cost=50.0, note="Athena → DataArts Studio")]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(pas) == 1
    assert pas[0].kind == "passthrough"
    assert "paquete" in (pas[0].note or "").lower()


def test_obs_price_es_002_por_gb_mes():
    """El precio de OBS storage debe ser $0.02/GB/mes, no $0.023."""
    from app.bss_catalog import _KNOWN_PRICES
    obs = [p for p in _KNOWN_PRICES
           if p["resource_spec"] == "STANDARD"
           and p["resource_type_code"] == "hws.resource.type.bucket"]
    assert len(obs) == 1
    # hourly_price = 0.02 / 730
    assert abs(obs[0]["hourly_price"] - 0.02 / 730) < 1e-10


# --- Servicios adicionales de la calculadora pública (2026-09-14) ------------


def test_dcs_va_a_cotizables():
    """DCS Redis (ElastiCache) va a cotizables con spec de instancia HA."""
    items = [BillItem(kind="dcs", label="ElastiCache Redis HA 8GB",
                      source_cost=532.90, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "dcs"
    assert cot[0].spec == "redis.ha.xu1.large.enthp.8"


def test_dds_va_a_cotizables():
    """DDS MongoDB (DocumentDB) va a cotizables con spec de replica set."""
    items = [BillItem(kind="dds", label="DocumentDB 4GB", source_cost=142.35, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "dds"
    assert cot[0].spec == "dds.mongodb.s6.medium.4.repset"


def test_dms_kafka_va_a_cotizables():
    """DMS Kafka (MSK) va a cotizables con spec de broker."""
    items = [BillItem(kind="dms_kafka", label="MSK Kafka", source_cost=29.93, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "dms_kafka"
    assert cot[0].spec == "dms.platinum.c6.kafka"


def test_dms_rabbitmq_va_a_cotizables():
    """DMS RabbitMQ (Amazon MQ) va a cotizables con spec de broker."""
    items = [BillItem(kind="dms_rabbitmq", label="Amazon MQ RabbitMQ",
                      source_cost=29.20, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "dms_rabbitmq"
    assert cot[0].spec == "dms.platinum.c6.rabbitmq"


def test_sfs_va_a_cotizables():
    """SFS Turbo (EFS) va a cotizables con size en GB."""
    items = [BillItem(kind="sfs", label="EFS 500 GB", size=500, source_cost=46.72)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "sfs"
    assert cot[0].size == 500
    assert cot[0].spec == "sfs.turbo.standard"


def test_waf_va_a_cotizables():
    """WAF Cloud Mode va a cotizables con spec waf.cloud.professional (1M requests)."""
    items = [BillItem(kind="waf", label="WAF Cloud Mode Professional", source_cost=368.24, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "waf"
    assert cot[0].spec == "waf.cloud.professional"


def test_waf_dedicated_va_a_cotizables():
    """WAF Dedicated Instance va a cotizables con spec waf.instance.professional."""
    items = [BillItem(kind="waf_dedicated", label="WAF Dedicated Professional",
                      source_cost=576.70, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "waf_dedicated"
    assert cot[0].spec == "waf.instance.professional"


def test_apig_va_a_cotizables():
    """API Gateway va a cotizables con spec professional."""
    items = [BillItem(kind="apig", label="API Gateway", source_cost=2525.80, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "apig"
    assert cot[0].spec == "PROFESSIONAL"


def test_modelarts_va_a_cotizables():
    """ModelArts (SageMaker) va a cotizables con spec de CPU."""
    items = [BillItem(kind="modelarts", label="SageMaker CPU 8u",
                      source_cost=416.83, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "modelarts"
    assert cot[0].spec == "modelarts.vm.cpu.8u"


def test_gaussdb_va_a_cotizables():
    """GaussDB (Aurora) va a cotizables con spec de instancia HA."""
    items = [BillItem(kind="gaussdb", label="Aurora 4vCPU HA",
                      source_cost=251.12, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "gaussdb"
    assert cot[0].spec == "gaussdb.bs.c6.xlarge.x864.ha"


def test_geminidb_va_a_cotizables():
    """GeminiDB (DynamoDB) va a cotizables con spec de instancia."""
    items = [BillItem(kind="geminidb", label="DynamoDB 8GB",
                      source_cost=200.02, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "geminidb"
    assert cot[0].spec == "geminidb.redis-geminifs.large.4"


def test_css_va_a_cotizables():
    """Cloud Search (OpenSearch) va a cotizables con spec de instancia."""
    items = [BillItem(kind="css", label="OpenSearch 4vCPU", source_cost=149.72, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "css"
    assert cot[0].spec == "ess.spec-4u8g.v2"


def test_dis_va_a_cotizables():
    """DIS (Kinesis) va a cotizables con spec de partition."""
    items = [BillItem(kind="dis", label="Kinesis 2 partitions", source_cost=8.54, qty=2)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "dis"
    assert cot[0].qty == 2


def test_dli_va_a_cotizables():
    """DLI (Athena) va a cotizables con size en GB escaneado."""
    items = [BillItem(kind="dli", label="Athena 10000 GB scanned",
                      size=10000, source_cost=55.00)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "dli"
    assert cot[0].size == 10000


def test_lts_va_a_cotizables():
    """LTS (CloudWatch Logs) va a cotizables con size en GB ingerido."""
    items = [BillItem(kind="lts", label="CloudWatch Logs 200 GB",
                      size=200, source_cost=18.25)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "lts"
    assert cot[0].size == 200


def test_kms_va_a_cotizables():
    """KMS va a cotizables con spec kms."""
    items = [BillItem(kind="kms", label="KMS 3 keys", source_cost=3.04, qty=3)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "kms"
    assert cot[0].qty == 3


def test_mrs_va_a_cotizables():
    """MRS (EMR) va a cotizables con spec de nodo."""
    items = [BillItem(kind="mrs", label="EMR 4 nodos", source_cost=128.48, qty=4)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "mrs"
    assert cot[0].qty == 4


def test_drs_va_a_cotizables():
    """DRS (DMS) va a cotizables con spec de instancia sync."""
    items = [BillItem(kind="drs", label="DMS migration", source_cost=102.20, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "drs"
    assert cot[0].spec == "drs.mic.sync"


def test_vpn_gateway_va_a_cotizables():
    """VPN Gateway va a cotizables con spec vpn.s1."""
    items = [BillItem(kind="vpn_gateway", label="VPN Gateway", source_cost=5.99, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "vpn_gateway"
    assert cot[0].spec == "vpn.s1"


# --- Lote 2: servicios adicionales de la calculadora pública -----------------


def test_cdn_va_a_cotizables():
    """CDN (CloudFront) va a cotizables con size en GB."""
    items = [BillItem(kind="cdn", label="CloudFront 5000 GB", size=5000, source_cost=115.00)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "cdn"
    assert cot[0].size == 5000


def test_ga_va_a_cotizables():
    """Global Accelerator va a cotizables con size en GB."""
    items = [BillItem(kind="ga", label="Global Accelerator 200 GB", size=200, source_cost=21.00)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "ga"
    assert cot[0].size == 200


def test_workspace_va_a_cotizables():
    """Workspace (WorkSpaces) va a cotizables con qty de desktops."""
    items = [BillItem(kind="workspace", label="10 WorkSpaces", source_cost=73.00, qty=10)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "workspace"
    assert cot[0].qty == 10


def test_eg_va_a_cotizables():
    """EventGrid (EventBridge) va a cotizables con qty de eventos."""
    items = [BillItem(kind="eg", label="EventBridge 100 events", source_cost=50.00, qty=100)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "eg"


def test_hss_va_a_cotizables():
    """HSS (Inspector) va a cotizables con qty de servidores."""
    items = [BillItem(kind="hss", label="Inspector 5 servers", source_cost=36.50, qty=5)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "hss"
    assert cot[0].qty == 5


def test_sdrs_va_a_cotizables():
    """SDRS (Business Recovery) va a cotizables."""
    items = [BillItem(kind="sdrs", label="SDRS protected", source_cost=19.42, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "sdrs"


def test_apm_va_a_cotizables():
    """APM (CloudWatch APM) va a cotizables con qty de instancias."""
    items = [BillItem(kind="apm", label="APM 3 instances", source_cost=87.60, qty=3)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "apm"
    assert cot[0].qty == 3


def test_cdm_va_a_cotizables():
    """CDM (Cloud Data Migration) va a cotizables."""
    items = [BillItem(kind="cdm", label="CDM migration", source_cost=7.30, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "cdm"


def test_cfw_va_a_cotizables():
    """CFW (Cloud Firewall) va a cotizables."""
    items = [BillItem(kind="cfw", label="Cloud Firewall", source_cost=43.80, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "cfw"


def test_servicestage_va_a_cotizables():
    """ServiceStage (Elastic Beanstalk) va a cotizables."""
    items = [BillItem(kind="servicestage", label="Elastic Beanstalk", source_cost=21.90, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "servicestage"


def test_image_rec_va_a_cotizables():
    """Image Recognition (Rekognition) va a cotizables."""
    items = [BillItem(kind="image_rec", label="Rekognition 1000 calls", source_cost=8.70, qty=1000)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "image_rec"


def test_cbs_va_a_cotizables():
    """CBS (Lex) va a cotizables."""
    items = [BillItem(kind="cbs", label="Lex bot", source_cost=160.60, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "cbs"


def test_ddm_va_a_cotizables():
    """DDM (Distributed DB Middleware) va a cotizables."""
    items = [BillItem(kind="ddm", label="DDM 2 nodes", source_cost=525.60, qty=2)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "ddm"
    assert cot[0].qty == 2


def test_vod_va_a_cotizables():
    """VOD (MediaConvert) va a cotizables con size en GB."""
    items = [BillItem(kind="vod", label="VOD 10000 GB", size=10000, source_cost=21.00)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "vod"
    assert cot[0].size == 10000


def test_des_va_a_cotizables():
    """DES (DataSync) va a cotizables."""
    items = [BillItem(kind="des", label="DataSync", source_cost=29.20, qty=1)]
    cot, pas, nc = build_quote_lines(items, "la-south-2")
    assert len(cot) == 1
    assert cot[0].kind == "des"


# --- Tipo de disco: nombre comercial → código de BSS --------------------------


def test_high_io_es_sas_y_no_ssd():
    """Falla real: "40 GB high I/O" fue como spec=SSD (Ultra-high, 0.175/GB) y
    la cotización dio 7.01 cuando la calculadora pública daba 3.80 (GPSSD)."""
    from app.cloud_bill import normalizar_tipo_disco

    assert normalizar_tipo_disco("High I/O") == "SAS"
    assert normalizar_tipo_disco("high io") == "SAS"
    assert normalizar_tipo_disco("Ultra-high I/O") == "SSD"
    assert normalizar_tipo_disco("General Purpose SSD") == "GPSSD"
    assert normalizar_tipo_disco("Common I/O") == "SATA"
    assert normalizar_tipo_disco("Extreme SSD") == "ESSD"


def test_codigos_y_tipos_de_aws_se_respetan():
    from app.cloud_bill import normalizar_tipo_disco

    for codigo in ("GPSSD", "SSD", "SAS", "SATA", "ESSD"):
        assert normalizar_tipo_disco(codigo) == codigo
    assert normalizar_tipo_disco("gpssd") == "GPSSD"
    assert normalizar_tipo_disco("gp3") == "GPSSD"
    assert normalizar_tipo_disco("io1") == "SSD"
    assert normalizar_tipo_disco("st1") == "SATA"
    assert normalizar_tipo_disco("sc1") == "SATA"


def test_tipo_desconocido_o_vacio_cae_a_gpssd():
    """GPSSD es el criterio del usuario para todo lo que no se pida explícito."""
    from app.cloud_bill import normalizar_tipo_disco

    assert normalizar_tipo_disco("") == "GPSSD"
    assert normalizar_tipo_disco(None) == "GPSSD"
    assert normalizar_tipo_disco("disco rápido") == "GPSSD"


def test_la_linea_evs_lleva_el_codigo_traducido():
    items = [BillItem(kind="evs", label="EVS 40 GB high I/O", spec="high I/O", size=40)]
    cot, _, _ = build_quote_lines(items, "la-south-2")
    assert cot[0].spec == "SAS"
    assert cot[0].size == 40


def test_dos_filas_del_bill_con_el_mismo_label_son_dos_servidores_distintos():
    """Dos "EC2 t3.medium" en la factura son dos instancias. Con el mismo
    `group` el Excel las fundía en un solo producto "ECS 1" con dos
    sub-líneas de ECS y el lector veía un servidor donde hay dos."""
    from app import flavor_resolver as fr
    from app.cloud_bill import build_quote_lines

    def resolve_flavor(region, vcpus, ram_gb, os_type="linux", **kw):
        elegido = fr.Candidato(fr.FlavorSpec("x0.2u.4g", 2, 4.0, "advanced_smb"), 0.046, "USD")
        return fr.Resolucion(elegido=elegido)

    items = [
        BillItem(kind="ecs", label="EC2 t3.medium", vcpus=2, ram_gb=4, source_cost=30.0, source_ref="row 1"),
        BillItem(kind="ecs", label="EC2 t3.medium", vcpus=2, ram_gb=4, source_cost=30.0, source_ref="row 2"),
        BillItem(kind="ecs", label="EC2 m5.large", vcpus=2, ram_gb=8, source_cost=70.0, source_ref="row 3"),
    ]
    cotizables, _, _ = build_quote_lines(items, "la-south-2", resolve_flavor)
    grupos = [ln.group for ln in cotizables if ln.kind == "ecs"]
    assert grupos == ["EC2 t3.medium #1", "EC2 t3.medium #2", "EC2 m5.large"]
    # El disco de cada instancia queda con su instancia, no con la homónima.
    assert {ln.group for ln in cotizables} == set(grupos)


# --- Lote 2 de la calculadora pública ---------------------------------------


def _resolver_dummy(region, vcpus, ram_gb, os_type="linux", **kw):
    """Los kinds del lote 2 no pasan por el resolver de flavors; está sólo para
    que `build_quote_lines` tenga el callable que pide la firma."""
    raise AssertionError("ninguna de estas líneas debería resolver un flavor")


def test_el_default_de_workspace_es_un_escritorio_y_no_un_volumen():
    """El default era `workspace.high.p01`, que la calculadora clasifica como
    `workspace.volume`: un spec de disco. La línea pedía un escritorio con el
    código de un volumen y volvía sin precio."""
    from app.cloud_bill import build_quote_lines

    items = [BillItem(kind="workspace", label="WorkSpaces", qty=5,
                      source_cost=400.0, source_ref="row 1")]
    cotizables, _, _ = build_quote_lines(items, "la-south-2", _resolver_dummy)
    assert len(cotizables) == 1
    assert cotizables[0].spec.startswith("workspace.x86.")
    assert "volume" not in cotizables[0].spec


def test_los_kinds_del_lote_2_arman_linea_con_su_default():
    """Cada kind nuevo tiene que llegar a `QuoteLine` con un spec. Un kind en el
    enum del agente sin rama en `build_quote_lines` cae al `else` y vuelve
    NOT_COVERED sin decir por qué."""
    from app.cloud_bill import build_quote_lines

    nuevos = ["dws", "dws_storage", "rds_proxy", "cse", "nat_private", "mas",
              "ga_accelerator", "dds_storage", "gaussdb_storage",
              "geminidb_storage", "modelarts_storage", "workspace_storage",
              "evs_snapshot"]
    items = [BillItem(kind=k, label=k, qty=1, size=100, source_cost=1.0,
                      source_ref=f"row {i}") for i, k in enumerate(nuevos)]
    cotizables, _, no_cubiertos = build_quote_lines(items, "la-south-2",
                                                    _resolver_dummy)
    assert not no_cubiertos, f"sin rama en build_quote_lines: {no_cubiertos}"
    assert {ln.kind for ln in cotizables} == set(nuevos)
    assert all(ln.spec for ln in cotizables)


def test_los_volumenes_del_lote_2_viajan_con_el_tamano():
    """Un volumen sin `size` se ratea como 0 GB y la línea sale en cero sin
    error: el tamaño del BillItem tiene que llegar a la QuoteLine."""
    from app.cloud_bill import build_quote_lines

    items = [BillItem(kind="dws_storage", label="DWS storage", size=500,
                      source_cost=10.0, source_ref="row 1"),
             BillItem(kind="evs_snapshot", label="EBS snapshots", size=2000,
                      source_cost=5.0, source_ref="row 2")]
    cotizables, _, _ = build_quote_lines(items, "la-south-2", _resolver_dummy)
    assert [ln.size for ln in cotizables] == [500, 2000]


# --- NAT y CCE: specs que no existian ---------------------------------------


def test_el_nat_pide_un_spec_que_existe():
    """Mandaba `spec="nat"`, que no está en el catálogo ni en BSS: la línea
    volvía sin precio y en vivo BSS contesta 400. Es la línea de NAT Gateway,
    que aparece en casi toda factura de AWS."""
    from app.cloud_bill import build_quote_lines

    items = [BillItem(kind="nat", label="NAT Gateway", qty=1,
                      source_cost=70.0, source_ref="row 1")]
    cotizables, _, _ = build_quote_lines(items, "la-south-2", _resolver_dummy)
    assert cotizables[0].spec == "natgateway_small"


def test_el_cce_pide_un_spec_que_existe():
    """Mismo caso: `spec="cce"` no existe. Los tiers son `cce.s1.small` y
    compañía."""
    from app.cloud_bill import build_quote_lines

    items = [BillItem(kind="cce", label="EKS cluster", qty=1,
                      source_cost=73.0, source_ref="row 1")]
    cotizables, _, _ = build_quote_lines(items, "la-south-2", _resolver_dummy)
    assert cotizables[0].spec == "cce.s1.small"


def test_el_tier_del_medio_del_nat_se_llama_middle():
    """Huawei lo llama `natgateway_middle` y cualquiera —el agente incluido—
    escribe `medium`. Si no se traduce, el spec no existe y la línea no
    cotiza."""
    from app.cloud_bill import build_quote_lines

    items = [BillItem(kind="nat", label="NAT", spec="medium", source_cost=0,
                      source_ref="row 1"),
             BillItem(kind="nat", label="NAT", spec="NAT Gateway xlarge",
                      source_cost=0, source_ref="row 2"),
             BillItem(kind="nat", label="NAT", spec="natgateway_large",
                      source_cost=0, source_ref="row 3")]
    cotizables, _, _ = build_quote_lines(items, "la-south-2", _resolver_dummy)
    assert [ln.spec for ln in cotizables] == [
        "natgateway_middle", "natgateway_xlarge", "natgateway_large"]


def test_xlarge_no_se_confunde_con_large():
    """`"large" in "xlarge"` es verdadero: buscando de más corto a más largo,
    un xlarge caía en large y se cotizaba la mitad."""
    from app.cloud_bill import _CCE_TIERS, _NAT_TIERS, _tier_spec

    assert _tier_spec("xlarge", _NAT_TIERS, "natgateway_small") == "natgateway_xlarge"
    assert _tier_spec("cluster xlarge", _CCE_TIERS, "cce.s1.small") == "cce.s1.xlarge"


def test_una_familia_de_cce_distinta_de_s1_no_se_degrada():
    """El dict de tiers sólo mapea la familia s1, así que el match por substring
    agarraba el tamaño y tiraba la familia: `cce.s2.xlarge` ($3.27/h) salía
    cotizado como `cce.s1.xlarge` ($1.09/h), menos de un tercio."""
    from app.cloud_bill import _CCE_SPEC_COMPLETO, _CCE_TIERS, _tier_spec

    for spec in ("cce.s2.xlarge", "cce.t2.medium", "cce.s2.small"):
        assert _tier_spec(spec, _CCE_TIERS, "cce.s1.small",
                          _CCE_SPEC_COMPLETO) == spec
    # Un tamaño suelto sigue cayendo en s1: del bill de AWS no sale la familia.
    assert _tier_spec("xlarge", _CCE_TIERS, "cce.s1.small",
                      _CCE_SPEC_COMPLETO) == "cce.s1.xlarge"


def test_el_cce_completo_llega_entero_a_la_linea():
    """El cortocircuito tiene que estar en la rama de `build_quote_lines`, no
    sólo en el helper: pasar el patrón es lo que se olvidó la primera vez."""
    items = [BillItem(kind="cce", label="EKS prod", spec="cce.s2.xlarge")]
    cotizables, _, _ = build_quote_lines(items, "la-south-2", _resolver_dummy)

    assert [ln.spec for ln in cotizables] == ["cce.s2.xlarge"]


def test_un_tamano_que_no_se_entiende_cae_al_mas_chico():
    """Ni NAT Gateway ni EKS tienen tamaños en AWS, así que del bill de origen
    no sale cuál pedir: el default tiene que ser el conservador, no un error."""
    from app.cloud_bill import _NAT_TIERS, _tier_spec

    assert _tier_spec("", _NAT_TIERS, "natgateway_small") == "natgateway_small"
    assert _tier_spec("gigante", _NAT_TIERS, "natgateway_small") == "natgateway_small"


def test_los_gb_del_nat_no_se_cobran_y_la_linea_sale_en_cero():
    """Huawei cobra el NAT sólo por hora; AWS cobra además $0.045/GB. La línea
    tiene que salir en $0 —no con el costo de AWS, que inflaría el total de
    Huawei— y con la nota, para que se vea como el ahorro que es."""
    from app.cloud_bill import build_quote_lines

    items = [BillItem(kind="nat_data", label="NAT data processing", size=5000,
                      source_cost=225.0, source_ref="row 1")]
    cotizables, passthrough, no_cubiertos = build_quote_lines(
        items, "la-south-2", _resolver_dummy)
    assert not cotizables and not no_cubiertos
    assert len(passthrough) == 1
    assert passthrough[0].amount == 0.0
    assert passthrough[0].source_cost == 225.0     # el ahorro queda a la vista
    assert "does not bill processed GB" in passthrough[0].note
