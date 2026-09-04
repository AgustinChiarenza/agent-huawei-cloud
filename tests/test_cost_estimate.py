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
    assert "1 ECS creado" in s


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
