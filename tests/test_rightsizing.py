"""Tests de rightsizing: heurística de flavor downgrade y recomendaciones."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import ecs_pricing, rightsizing


@pytest.fixture
def fake_prices(monkeypatch):
    prices = {
        ("la-south-2", "s6.large.2"): {"monthly": 50.0},
        ("la-south-2", "s6.medium.2"): {"monthly": 25.0},
        ("la-south-2", "s6.small.1"): {"monthly": 10.0},
        ("la-south-2", "s6.small.2"): {"monthly": 12.0},
    }
    def _lookup(region, flavor):
        if region is None:
            for (r, f), v in prices.items():
                if f == flavor:
                    return v
            return None
        return prices.get((region, flavor))
    monkeypatch.setattr(ecs_pricing, "lookup_price", _lookup)
    return prices


def test_suggest_smaller_large_to_medium(fake_prices):
    assert rightsizing.suggest_smaller_flavor("s6.large.2", "la-south-2") == "s6.medium.2"


def test_suggest_smaller_medium_to_small(fake_prices):
    assert rightsizing.suggest_smaller_flavor("s6.medium.2", "la-south-2") == "s6.small.2"


def test_suggest_smaller_already_small(fake_prices):
    assert rightsizing.suggest_smaller_flavor("s6.small.1", "la-south-2") is None


def test_suggest_smaller_candidate_not_in_catalog(fake_prices, monkeypatch):
    # s6.xlarge.2 → candidate s6.large.2 existe; pero si removemos large, None
    monkeypatch.setattr(ecs_pricing, "lookup_price",
                        lambda region, flavor: None)
    assert rightsizing.suggest_smaller_flavor("s6.large.2", "la-south-2") is None


def test_suggest_smaller_unknown_pattern(fake_prices):
    assert rightsizing.suggest_smaller_flavor("foo.bar.baz", "la-south-2") is None
    assert rightsizing.suggest_smaller_flavor(None, "la-south-2") is None
    assert rightsizing.suggest_smaller_flavor("s6.large.2", None) == "s6.medium.2"  # región fallback


def test_rightsizing_recommendations_filters(monkeypatch, fake_prices):
    # 2 ECS: una idle (cpu 5%), una busy (cpu 80%). Solo la idle se recomienda.
    ecs_list = [
        {"id": "i1", "name": "idle", "type": "ecs", "status": "RUNNING",
         "flavor": "s6.large.2", "region": "la-south-2"},
        {"id": "i2", "name": "busy", "type": "ecs", "status": "RUNNING",
         "flavor": "s6.large.2", "region": "la-south-2"},
        {"id": "i3", "name": "stopped", "type": "ecs", "status": "STOPPED",
         "flavor": "s6.large.2", "region": "la-south-2"},
    ]
    cpu_map = {"i1": 5.0, "i2": 80.0}
    monkeypatch.setattr(rightsizing.observability_service, "list_resources",
                        lambda types=None: ecs_list)
    monkeypatch.setattr(rightsizing, "_ecs_cpu_avg_7d", lambda iid, region=None: cpu_map.get(iid))

    recs = rightsizing.rightsizing_recommendations()
    assert len(recs) == 1
    assert recs[0]["id"] == "i1"
    assert recs[0]["suggested_flavor"] == "s6.medium.2"
    assert recs[0]["savings_monthly"] == 25.0


def test_rightsizing_no_candidate_skipped(monkeypatch, fake_prices):
    # flavor small ya es el más chico → no recomienda
    ecs_list = [
        {"id": "i1", "name": "tiny", "type": "ecs", "status": "RUNNING",
         "flavor": "s6.small.1", "region": "la-south-2"},
    ]
    monkeypatch.setattr(rightsizing.observability_service, "list_resources",
                        lambda types=None: ecs_list)
    monkeypatch.setattr(rightsizing, "_ecs_cpu_avg_7d", lambda iid, region=None: 2.0)
    recs = rightsizing.rightsizing_recommendations()
    assert recs == []


def test_rightsizing_list_resources_fails_defensive(monkeypatch):
    monkeypatch.setattr(rightsizing.observability_service, "list_resources",
                        lambda types=None: (_ for _ in ()).throw(RuntimeError("boom")))
    assert rightsizing.rightsizing_recommendations() == []
