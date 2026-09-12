"""Tests de cost_estimate: parseo de plan JSON y estimación de Δ costo.

No requiere creds ni terraform — testea estimate_plan_delta + format_estimate
con fixtures de plan JSON. lookup_price se testea con el catálogo real si existe,
o se monkeypatchea para determinismo.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import cost_estimate, ecs_pricing


def _plan(changes: list[dict]) -> dict:
    return {"resource_changes": changes}


def _ecs_change(address: str, action: str, flavor: str = "s6.large.2", region: str = "la-south-2") -> dict:
    values = {"flavor_id": flavor, "region": region}
    if action == "create":
        return {"address": address, "type": "huaweicloud_compute_instance",
                "change": {"actions": ["create"], "after": values}}
    if action == "delete":
        return {"address": address, "type": "huaweicloud_compute_instance",
                "change": {"actions": ["delete"], "before": values}}
    # update
    return {"address": address, "type": "huaweicloud_compute_instance",
            "change": {"actions": ["update"], "before": {"flavor_id": "s6.large.2", "region": region},
                       "after": {"flavor_id": "s6.medium.2", "region": region}}}


@pytest.fixture
def fake_prices(monkeypatch):
    """Catálogo determinista: s6.large.2=$50/mes, s6.medium.2=$25/mes."""
    prices = {
        ("la-south-2", "s6.large.2"): {"monthly": 50.0, "ondemand_hourly": None},
        ("la-south-2", "s6.medium.2"): {"monthly": 25.0, "ondemand_hourly": None},
    }
    def fake_lookup(region, flavor):
        return prices.get((region, flavor))
    monkeypatch.setattr(ecs_pricing, "lookup_price", fake_lookup)
    # Lo que no está en el estático va al cotizador (DB local / BSS): acá se
    # corta, que estos tests son del cálculo del delta, no del rating.
    monkeypatch.setattr(cost_estimate, "_ratear", lambda lines, region: None)
    return prices


def test_empty_plan_delta_zero():
    d = cost_estimate.estimate_plan_delta({})
    assert d["monthly_delta"] == 0.0
    assert d["items"] == []
    assert d["created_count"] == 0


def test_none_plan():
    d = cost_estimate.estimate_plan_delta(None)
    assert d["monthly_delta"] == 0.0


def test_create_adds_monthly(fake_prices):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "create")])
    d = cost_estimate.estimate_plan_delta(plan)
    assert d["created_count"] == 1
    assert d["monthly_delta"] == 50.0
    assert d["items"][0]["monthly"] == 50.0
    assert d["items"][0]["delta"] == 50.0


def test_delete_subtracts_monthly(fake_prices):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "delete")])
    d = cost_estimate.estimate_plan_delta(plan)
    assert d["deleted_count"] == 1
    assert d["monthly_delta"] == -50.0
    assert d["items"][0]["delta"] == -50.0


def test_create_and_delete_net(fake_prices):
    plan = _plan([
        _ecs_change("huaweicloud_compute_instance.a", "create", "s6.large.2"),
        _ecs_change("huaweicloud_compute_instance.b", "delete", "s6.medium.2"),
    ])
    d = cost_estimate.estimate_plan_delta(plan)
    assert d["created_count"] == 1
    assert d["deleted_count"] == 1
    assert d["monthly_delta"] == 25.0  # 50 - 25


def test_unpriced_flavor_doesnt_break(fake_prices):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "create", "unknown.flavor.9")])
    d = cost_estimate.estimate_plan_delta(plan)
    assert d["created_count"] == 1
    assert d["monthly_delta"] == 0.0  # sin precio → no suma
    assert d["unpriced_count"] == 1
    assert d["priced_count"] == 0
    assert d["items"][0]["monthly"] is None


def test_update_delta_new_minus_old(fake_prices):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "update")])
    d = cost_estimate.estimate_plan_delta(plan)
    # after s6.medium.2 ($25) - before s6.large.2 ($50) = -25 (downsize ahorra)
    assert d["monthly_delta"] == -25.0


def test_non_ecs_resource_ignored(fake_prices):
    plan = _plan([{
        "address": "huaweicloud_vpc.main",
        "type": "huaweicloud_vpc",
        "change": {"actions": ["create"], "after": {"name": "main"}},
    }])
    d = cost_estimate.estimate_plan_delta(plan)
    assert d["items"] == []
    assert d["monthly_delta"] == 0.0


def test_format_estimate_suma(fake_prices):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "create", "s6.large.2")])
    d = cost_estimate.estimate_plan_delta(plan)
    s = cost_estimate.format_estimate(d)
    assert "suma" in s
    assert "$50.00" in s
    assert "1 recurso creado" in s


def test_format_estimate_ahorra(fake_prices):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "delete", "s6.large.2")])
    d = cost_estimate.estimate_plan_delta(plan)
    s = cost_estimate.format_estimate(d)
    assert "ahorra" in s
    assert "$50.00" in s


def test_format_estimate_empty():
    assert cost_estimate.format_estimate({}) == ""
    assert cost_estimate.format_estimate({"items": [], "monthly_delta": 0.0}) == ""


def test_format_estimate_unpriced_flag(fake_prices):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "create", "unknown.x.1")])
    d = cost_estimate.estimate_plan_delta(plan)
    s = cost_estimate.format_estimate(d)
    assert "sin precio" in s


def test_monthly_from_price_prefers_monthly():
    assert cost_estimate._monthly_from_price({"monthly": 30.0, "ondemand_hourly": 0.05}) == 30.0


def test_monthly_from_price_fallback_hourly():
    m = cost_estimate._monthly_from_price({"monthly": None, "ondemand_hourly": 0.10})
    assert m == round(0.10 * 730, 2)


def test_monthly_from_price_none():
    assert cost_estimate._monthly_from_price(None) is None
    assert cost_estimate._monthly_from_price({}) is None


# --- Discos y EIP se cotizan con el cotizador; presupuesto -------------------


@pytest.fixture
def cotizador_falso(monkeypatch, fake_prices):
    """Rating determinista: 0.0001/GB-h para discos, 0.005/h la IP, 0.01/Mbps-h
    el ancho de banda, 0.05/h una ECS que el estático no conoce."""
    def fake_ratear(lines, region):
        for ln in lines:
            if ln.kind == "evs":
                ln.amount = round(0.0001 * (ln.size or 0) * 730, 2)
            elif ln.kind == "eip":
                ln.amount = round(0.005 * 730, 2)
            elif ln.kind == "eip_bw":
                ln.amount = round(0.01 * (ln.size or 0) * 730, 2)
            elif ln.kind == "ecs":
                ln.amount = round(0.05 * 730, 2)
    monkeypatch.setattr(cost_estimate, "_ratear", fake_ratear)


def test_el_disco_de_sistema_de_la_ecs_suma_al_compute(cotizador_falso):
    plan = _plan([{
        "address": "huaweicloud_compute_instance.web", "type": "huaweicloud_compute_instance",
        "change": {"actions": ["create"], "after": {
            "flavor_id": "s6.large.2", "region": "la-south-2",
            "system_disk_size": 100, "system_disk_type": "GPSSD",
            "data_disks": [{"size": 500, "type": "SAS"}],
        }},
    }])
    d = cost_estimate.estimate_plan_delta(plan)
    # 50 (compute) + 100 GB + 500 GB a 0.0001/GB-h
    assert d["monthly_delta"] == round(50 + 0.0001 * 600 * 730, 2)


def test_un_volumen_evs_y_una_eip_tienen_precio(cotizador_falso):
    plan = _plan([
        {"address": "huaweicloud_evs_volume.data", "type": "huaweicloud_evs_volume",
         "change": {"actions": ["create"], "after": {"size": 200, "volume_type": "SSD", "region": "la-south-2"}}},
        {"address": "huaweicloud_vpc_eip.ip", "type": "huaweicloud_vpc_eip",
         "change": {"actions": ["create"], "after": {
             "region": "la-south-2", "publicip": [{"type": "5_bgp"}], "bandwidth": [{"size": 5}]}}},
    ])
    d = cost_estimate.estimate_plan_delta(plan)
    assert d["created_count"] == 2 and d["unpriced_count"] == 0
    esperado = round(0.0001 * 200 * 730, 2) + round(0.005 * 730, 2) + round(0.01 * 5 * 730, 2)
    assert d["monthly_delta"] == round(esperado, 2)


def test_una_ecs_que_el_estatico_no_conoce_va_al_cotizador(cotizador_falso):
    plan = _plan([_ecs_change("huaweicloud_compute_instance.x", "create", "ac8.large.2")])
    d = cost_estimate.estimate_plan_delta(plan)
    assert d["priced_count"] == 1 and d["monthly_delta"] == round(0.05 * 730, 2)


def test_el_presupuesto_avisa_pero_no_bloquea(fake_prices, monkeypatch):
    monkeypatch.setenv("TF_BUDGET_MONTHLY_USD", "40")
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "create", "s6.large.2")])
    d = cost_estimate.estimate_plan_delta(plan)
    assert cost_estimate.excede_presupuesto(d)
    s = cost_estimate.format_estimate(d)
    assert "Excede el presupuesto" in s and "$40.00" in s and "$10.00" in s
    monkeypatch.setenv("TF_BUDGET_MONTHLY_USD", "100")
    assert not cost_estimate.excede_presupuesto(d)
    assert "Excede" not in cost_estimate.format_estimate(d)


def test_sin_presupuesto_no_hay_aviso(fake_prices, monkeypatch):
    monkeypatch.setenv("TF_BUDGET_MONTHLY_USD", "")
    plan = _plan([_ecs_change("huaweicloud_compute_instance.web", "create", "s6.large.2")])
    assert "Excede" not in cost_estimate.format_estimate(cost_estimate.estimate_plan_delta(plan))


async def test_estimar_conversacion_sin_terraform_lo_dice(tmp_path, monkeypatch):
    from app import terraform_executor as tf
    monkeypatch.setattr(tf, "TF_WORK_DIR", tmp_path)
    r = await cost_estimate.estimar_conversacion(77)
    assert r["ok"] is False and "No hay archivos Terraform" in r["error"]


async def test_estimar_conversacion_corre_init_plan_y_estima(tmp_path, monkeypatch, fake_prices):
    from app import terraform_executor as tf
    monkeypatch.setattr(tf, "TF_WORK_DIR", tmp_path)
    monkeypatch.setenv("TF_BUDGET_MONTHLY_USD", "40")
    (tmp_path / "9").mkdir()
    (tmp_path / "9" / "main.tf").write_text('resource "huaweicloud_compute_instance" "web" {}')
    comandos = []

    async def fake_init(cid):
        comandos.append("init")
        return tf.TFResult("init", True, "", "", 0, str(tmp_path / "9"))

    async def fake_plan_out(cid):
        comandos.append("plan")
        return tf.TFResult("plan", True, "", "", 0, str(tmp_path / "9"))

    async def fake_parse(work_dir):
        return _plan([_ecs_change("huaweicloud_compute_instance.web", "create", "s6.large.2")])

    monkeypatch.setattr(tf, "tf_init", fake_init)
    monkeypatch.setattr(tf, "tf_plan_out", fake_plan_out)
    monkeypatch.setattr(cost_estimate, "parse_plan_json", fake_parse)

    r = await cost_estimate.estimar_conversacion(9)
    assert r["ok"] and comandos == ["init", "plan"]
    res = r["result"]
    assert res["monthly_delta_usd"] == 50.0 and res["excede_presupuesto"] is True
    assert res["presupuesto_mensual_usd"] == 40.0 and "Excede" in res["resumen"]
