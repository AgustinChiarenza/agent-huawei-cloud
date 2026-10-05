"""El costo por pod se saca repartiendo el precio del nodo, y el reparto tiene trampas.

Huawei factura el nodo (una ECS), no el pod. Para repartirlo hay que partir el
precio en $/vCPU-h y $/GB-h, y ahí está el problema: yo había dado por sentado
que el precio es exactamente lineal en (vCPU, GB). Medido contra el catálogo
real de la-south-2, es falso para 5 de 14 familias:

  - `x0` sí: reproduce sus 80 flavors al 0.00% con $0.020/vCPU-h + $0.0015/GB-h.
  - `s6` es lineal salvo `s6.small.1`, que a $0.014 está al 55% de lo que
    predice la recta — un SKU de entrada barato. Por eso el ajuste tira
    outliers y reajusta.
  - `t7` (burstable) es genuinamente no lineal: `t7.large.025` cuesta MÁS que
    `t7.large.05`.
  - `g6` (GPU) tiene el precio dominado por la placa.
  - familias con un solo ratio GB/vCPU quedan indeterminadas y mínimos
    cuadrados devuelve basura: `e3` daba $/vCPU-h NEGATIVO y `e7` $/GB-h = 0.

De ahí la decisión central que estos tests blindan: el ajuste sólo decide el
REPARTO entre CPU y RAM, nunca el total. Las tarifas se normalizan contra el
precio real del flavor, así un ajuste malo mueve plata entre columnas pero no
infla ni licúa la factura.

Los datos de abajo son los del catálogo real, no inventados.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

from dataclasses import replace

import pytest

from app import pod_costing
from app.pod_costing import MuestraPod, Nodo

# --- Datos reales del catálogo de la-south-2 (vCPU, GB, $/h, flavor) ---------
X0 = [
    (1, 1.0, 0.02150, "x0.1u.1g"), (1, 2.0, 0.02300, "x0.1u.2g"),
    (1, 3.0, 0.02450, "x0.1u.3g"), (1, 4.0, 0.02600, "x0.1u.4g"),
    (2, 2.0, 0.04300, "x0.2u.2g"), (2, 16.0, 0.06400, "x0.2u.16g"),
    (3, 9.0, 0.07350, "x0.3u.9g"), (4, 2.0, 0.08300, "x0.4u.2g"),
    (4, 32.0, 0.12800, "x0.4u.32g"),
]
S6 = [
    (1, 1.0, 0.01400, "s6.small.1"),   # el SKU barato que rompía el ajuste
    (1, 2.0, 0.02700, "s6.medium.2"), (1, 4.0, 0.03000, "s6.medium.4"),
    (2, 4.0, 0.05400, "s6.large.2"), (2, 8.0, 0.06000, "s6.large.4"),
    (4, 8.0, 0.10800, "s6.xlarge.2"), (4, 16.0, 0.12000, "s6.xlarge.4"),
    (8, 16.0, 0.21600, "s6.2xlarge.2"), (8, 32.0, 0.24000, "s6.2xlarge.4"),
]
T7 = [
    (2, 0.5, 0.00390, "t7.large.025"), (2, 1.0, 0.00360, "t7.large.05"),
    (2, 2.0, 0.00560, "t7.large.1"), (2, 4.0, 0.00960, "t7.large.2"),
    (2, 8.0, 0.01350, "t7.large.4"), (4, 8.0, 0.02740, "t7.xlarge.2"),
    (4, 16.0, 0.03030, "t7.xlarge.4"),
]
G6 = [
    (4, 16.0, 0.52600, "g6.xlarge.4"), (16, 64.0, 1.20400, "g6.4xlarge.4"),
    (24, 96.0, 1.54800, "g6.6xlarge.4"), (36, 252.0, 2.38800, "g6.9xlarge.7"),
    (72, 504.0, 4.77600, "g6.18xlarge.7"),
]
# Familia con un solo ratio: indeterminada. Es el caso de `e3`/`e7`.
UN_SOLO_RATIO = [
    (4, 16.0, 0.20, "z1.xlarge.4"), (8, 32.0, 0.40, "z1.2xlarge.4"),
    (16, 64.0, 0.80, "z1.4xlarge.4"),
]


def test_el_ajuste_reproduce_x0_exacto():
    a = pod_costing.ajustar_familia("x0", X0)
    assert a is not None
    assert a.cpu_hora == pytest.approx(0.020, abs=1e-6)
    assert a.ram_hora == pytest.approx(0.0015, abs=1e-6)
    assert a.error_max_pct < 0.01
    assert a.descartados == ()


def test_el_sku_barato_de_s6_no_arruina_el_ajuste():
    """s6.small.1 está al 55% de la recta: se descarta y el resto ajusta exacto."""
    a = pod_costing.ajustar_familia("s6", S6)
    assert a is not None, "s6 es lineal salvo un SKU; tenía que ajustar"
    assert "s6.small.1" in a.descartados
    assert a.cpu_hora == pytest.approx(0.024, abs=1e-6)
    assert a.ram_hora == pytest.approx(0.0015, abs=1e-6)
    assert a.error_max_pct < 0.01


def test_burstable_no_se_ajusta():
    """t7.large.025 cuesta MÁS que t7.large.05: no hay plano que lo describa."""
    assert pod_costing.ajustar_familia("t7", T7) is None


def test_gpu_no_se_ajusta():
    """En g6 el precio lo pone la placa, no (vCPU, GB)."""
    assert pod_costing.ajustar_familia("g6", G6) is None


def test_una_familia_con_un_solo_ratio_no_se_ajusta():
    """Indeterminado: cualquier punto de la recta de soluciones ajusta igual.
    Sin este corte salían $/vCPU-h negativos (e3) y $/GB-h = 0 (e7)."""
    assert pod_costing.ajustar_familia("z1", UN_SOLO_RATIO) is None


def test_no_se_ajusta_con_menos_de_tres_flavors():
    assert pod_costing.ajustar_familia("x0", X0[:2]) is None


def test_el_ajuste_ignora_precios_y_tamanos_invalidos():
    sucio = [*X0, (0, 4.0, 0.03, "raro.0u"), (2, 0.0, 0.03, "raro.0g"),
             (2, 4.0, 0.0, "raro.gratis")]
    a = pod_costing.ajustar_familia("x0", sucio)
    assert a is not None
    assert a.cpu_hora == pytest.approx(0.020, abs=1e-6)


def test_familia_de():
    assert pod_costing.familia_de("s6.large.2") == "s6"
    assert pod_costing.familia_de("x0.4u.8g") == "x0"
    assert pod_costing.familia_de("") == ""


# --- Normalización: la tarifa SIEMPRE cierra con el precio del flavor -------

def test_la_tarifa_con_ajuste_reconcilia_con_el_precio():
    a = pod_costing.ajustar_familia("x0", X0)
    t = pod_costing.tarifa_de_nodo("x0.4u.8g", 4, 8.0, 0.09200, a)
    assert t.origen == "fit"
    assert t.cpu_hora * 4 + t.ram_hora * 8.0 == pytest.approx(0.09200, abs=1e-9)


def test_la_tarifa_sin_ajuste_tambien_reconcilia():
    """Un ajuste malo no puede inflar ni licuar la factura: el total sale del
    precio del flavor, el ajuste sólo reparte."""
    t = pod_costing.tarifa_de_nodo("g6.xlarge.4", 4, 16.0, 0.52600, None)
    assert t.origen == "default"
    assert t.cpu_share == pytest.approx(pod_costing.cpu_share_default())
    assert t.cpu_hora * 4 + t.ram_hora * 16.0 == pytest.approx(0.52600, abs=1e-9)


def test_el_share_default_se_puede_tocar_por_env(monkeypatch):
    monkeypatch.setenv("POD_COST_CPU_SHARE", "0.6")
    t = pod_costing.tarifa_de_nodo("g6.xlarge.4", 4, 16.0, 1.0, None)
    assert t.cpu_hora * 4 == pytest.approx(0.6)
    monkeypatch.setenv("POD_COST_CPU_SHARE", "banana")
    assert pod_costing.cpu_share_default() == pytest.approx(0.85)
    monkeypatch.setenv("POD_COST_CPU_SHARE", "1.5")  # fuera de (0,1)
    assert pod_costing.cpu_share_default() == pytest.approx(0.85)


def test_un_flavor_sin_precio_da_tarifa_cero():
    t = pod_costing.tarifa_de_nodo("x0.1u.1g", 1, 1.0, 0.0, None)
    assert t.cpu_hora == 0.0 and t.ram_hora == 0.0


# --- Reparto -----------------------------------------------------------------

def _nodo_x0(horas=24.0):
    """Nodo x0.4u.8g: 4 vCPU, 8 GB, $0.092/h."""
    a = pod_costing.ajustar_familia("x0", X0)
    t = pod_costing.tarifa_de_nodo("x0.4u.8g", 4, 8.0, 0.09200, a)
    return Nodo(name="nodo-1", flavor="x0.4u.8g", horas=horas, vcpus=4,
                ram_gb=8.0, resource_id="ecs-123", tarifa=t)


def test_un_pod_paga_el_maximo_entre_request_y_uso():
    """Lo reservado se paga aunque no se use; y si se pasa del request, se paga
    lo usado. Es lo que hace que la suma cierre contra el nodo."""
    nodo = _nodo_x0()
    pide_mas = MuestraPod("ns", "a", "nodo-1", 1.0, cpu_request=2.0, cpu_usage=0.5,
                          ram_request_gb=4.0, ram_usage_gb=1.0)
    usa_mas = MuestraPod("ns", "b", "nodo-1", 1.0, cpu_request=0.1, cpu_usage=1.5,
                         ram_request_gb=0.5, ram_usage_gb=3.0)
    assert pide_mas.cpu_facturable == 2.0
    assert pide_mas.ram_facturable_gb == 4.0
    assert usa_mas.cpu_facturable == 1.5
    assert usa_mas.ram_facturable_gb == 3.0
    t = nodo.tarifa
    assert pod_costing.costo_pod(pide_mas, t) == pytest.approx(
        2.0 * t.cpu_hora + 4.0 * t.ram_hora)


def test_las_horas_de_vida_cuentan():
    """Un pod que vivió 3 h de un día no paga 24."""
    nodo = _nodo_x0()
    corto = MuestraPod("ns", "a", "nodo-1", 3.0, cpu_request=1.0, ram_request_gb=2.0)
    largo = MuestraPod("ns", "b", "nodo-1", 24.0, cpu_request=1.0, ram_request_gb=2.0)
    assert pod_costing.costo_pod(corto, nodo.tarifa) == pytest.approx(
        pod_costing.costo_pod(largo, nodo.tarifa) * 3.0 / 24.0)


def test_el_reparto_cierra_contra_el_costo_del_nodo():
    nodo = _nodo_x0(horas=10.0)
    muestras = [
        MuestraPod("ns", "a", "nodo-1", 10.0, cpu_request=1.0, ram_request_gb=2.0),
        MuestraPod("ns", "b", "nodo-1", 10.0, cpu_request=0.5, ram_request_gb=1.0),
    ]
    res = pod_costing.repartir(muestras, {"nodo-1": nodo})
    tot = res["totals"]
    assert tot["node_cost"] == pytest.approx(10.0 * 0.09200)
    assert tot["allocated_cost"] + tot["idle_cost"] == pytest.approx(tot["node_cost"], abs=1e-6)
    assert tot["pods"] == 2 and tot["nodes"] == 1


def test_el_idle_es_lo_que_nadie_reservo():
    """Un nodo de 4 vCPU con un pod de 1 vCPU tiene 3 vCPU pagos y ociosos."""
    nodo = _nodo_x0(horas=1.0)
    res = pod_costing.repartir(
        [MuestraPod("ns", "a", "nodo-1", 1.0, cpu_request=1.0, ram_request_gb=2.0)],
        {"nodo-1": nodo})
    # 1 de 4 vCPU y 2 de 8 GB = una cuarta parte del nodo.
    assert res["totals"]["allocated_cost"] == pytest.approx(0.09200 / 4, abs=1e-6)
    assert res["totals"]["idle_pct"] == pytest.approx(75.0, abs=0.01)
    assert res["nodes"][0]["overallocated"] is False


def test_un_nodo_lleno_no_deja_idle():
    nodo = _nodo_x0(horas=1.0)
    res = pod_costing.repartir(
        [MuestraPod("ns", "a", "nodo-1", 1.0, cpu_request=4.0, ram_request_gb=8.0)],
        {"nodo-1": nodo})
    assert res["totals"]["idle_cost"] == pytest.approx(0.0, abs=1e-9)
    assert res["totals"]["allocated_cost"] == pytest.approx(0.09200, abs=1e-9)


def test_si_los_requests_pasan_la_capacidad_lo_dice():
    """No se clampea en silencio: `overallocated` avisa que el idle es negativo."""
    nodo = _nodo_x0(horas=1.0)
    res = pod_costing.repartir(
        [MuestraPod("ns", "a", "nodo-1", 1.0, cpu_request=8.0, ram_request_gb=16.0)],
        {"nodo-1": nodo})
    assert res["nodes"][0]["overallocated"] is True
    assert res["totals"]["idle_cost"] < 0


def test_el_waste_es_el_request_que_no_se_usa():
    nodo = _nodo_x0(horas=1.0)
    res = pod_costing.repartir(
        [MuestraPod("ns", "a", "nodo-1", 1.0, cpu_request=2.0, cpu_usage=0.0,
                    ram_request_gb=4.0, ram_usage_gb=0.0)],
        {"nodo-1": nodo})
    pod = res["pods"][0]
    assert pod["waste_cost"] == pytest.approx(pod["cost"], abs=1e-9)


def test_un_pod_en_un_nodo_sin_precio_queda_huerfano():
    """Sin precio de nodo no hay costo que repartir: inventarlo sería inventar plata."""
    sin_tarifa = Nodo(name="nodo-2", flavor="raro.1u", horas=1.0, tarifa=None)
    res = pod_costing.repartir(
        [MuestraPod("ns", "a", "nodo-2", 1.0, cpu_request=1.0),
         MuestraPod("ns", "b", "fantasma", 1.0, cpu_request=1.0)],
        {"nodo-2": sin_tarifa})
    assert res["pods"] == []
    assert {o["pod"] for o in res["orphans"]} == {"a", "b"}
    assert res["totals"]["node_cost"] == 0.0


def test_los_pods_vienen_ordenados_por_costo():
    nodo = _nodo_x0(horas=1.0)
    res = pod_costing.repartir([
        MuestraPod("ns", "chico", "nodo-1", 1.0, cpu_request=0.1),
        MuestraPod("ns", "grande", "nodo-1", 1.0, cpu_request=2.0),
        MuestraPod("ns", "medio", "nodo-1", 1.0, cpu_request=1.0),
    ], {"nodo-1": nodo})
    assert [p["pod"] for p in res["pods"]] == ["grande", "medio", "chico"]


# --- Corrección por la tarifa real facturada ---------------------------------

def test_el_factor_escala_el_precio_sin_mover_el_reparto():
    """El reparto CPU/RAM lo decide el ajuste de la familia; el factor de BSS
    sólo dice cuánta plata hay en total. Si el factor moviera el share, la
    tarifa efectiva del nodo dependería de su descuento."""
    a = pod_costing.ajustar_familia("x0", X0)
    t = pod_costing.tarifa_de_nodo("x0.4u.8g", 4, 8.0, 0.09200, a)
    c = pod_costing.aplicar_factor(t, 0.5)
    assert c.precio_hora == pytest.approx(0.046)
    assert c.cpu_hora == pytest.approx(t.cpu_hora / 2)
    assert c.ram_hora == pytest.approx(t.ram_hora / 2)
    assert c.cpu_share == pytest.approx(t.cpu_share)


def test_el_invariante_sigue_cerrando_despues_del_factor():
    """`cpu_hora*vCPU + ram_hora*GB == precio_hora` es lo que hace que la suma de
    los pods más el idle dé el costo del nodo. Un factor que lo rompa descuadra
    la respuesta entera."""
    a = pod_costing.ajustar_familia("x0", X0)
    for factor in (0.25, 0.73, 1.0, 1.4):
        t = pod_costing.aplicar_factor(
            pod_costing.tarifa_de_nodo("x0.4u.32g", 4, 32.0, 0.12800, a), factor)
        assert t.cpu_hora * 4 + t.ram_hora * 32.0 == pytest.approx(t.precio_hora)


def test_un_factor_invalido_deja_la_tarifa_como_estaba():
    """0 o negativo sólo puede venir de una división rara; mejor precio de lista
    que un nodo gratis."""
    a = pod_costing.ajustar_familia("x0", X0)
    t = pod_costing.tarifa_de_nodo("x0.4u.8g", 4, 8.0, 0.09200, a)
    assert pod_costing.aplicar_factor(t, 0.0) is t
    assert pod_costing.aplicar_factor(t, -1.0) is t


def test_la_tarifa_original_no_se_modifica():
    """Las tarifas se comparten entre todos los nodos del mismo flavor: si
    `aplicar_factor` mutara, el descuento de un nodo se le pegaría a los otros."""
    a = pod_costing.ajustar_familia("x0", X0)
    t = pod_costing.tarifa_de_nodo("x0.4u.8g", 4, 8.0, 0.09200, a)
    pod_costing.aplicar_factor(t, 0.5)
    assert t.precio_hora == pytest.approx(0.09200)


def test_la_facturacion_del_nodo_llega_a_la_respuesta():
    """El que consume el API tiene que poder ver de dónde salió el número."""
    nodo = _nodo_x0(horas=1.0)
    nodo = replace(nodo, facturacion={"effective_hourly": 0.046, "factor": 0.5})
    res = pod_costing.repartir([], {"nodo-1": nodo})
    assert res["nodes"][0]["billing"]["factor"] == 0.5


def test_sin_facturacion_la_clave_viene_en_none():
    res = pod_costing.repartir([], {"nodo-1": _nodo_x0(horas=1.0)})
    assert res["nodes"][0]["billing"] is None
