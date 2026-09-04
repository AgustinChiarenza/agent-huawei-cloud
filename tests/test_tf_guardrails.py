"""Tests de tf_guardrails: policies + evaluate (plan + HCL) + fail-open."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import tf_guardrails


def _change(addr, rtype, after, actions=("create",)):
    return {
        "address": addr,
        "type": rtype,
        "change": {"actions": list(actions), "after": after, "before": {}},
    }


def test_list_policies_shape():
    pols = tf_guardrails.list_policies()
    ids = {p["id"] for p in pols}
    assert "no_open_ingress_0000" in ids
    assert "require_owner_tag" in ids
    assert "region_allowed" in ids
    for p in pols:
        assert p["severity"] in ("block", "warn")


def test_is_enabled_default(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    assert tf_guardrails.is_enabled() is True
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "0")
    assert tf_guardrails.is_enabled() is False


def test_evaluate_disabled(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "0")
    res = tf_guardrails.evaluate({"resource_changes": []}, {})
    assert res["enabled"] is False
    assert res["allowed"] is True


def test_evaluate_no_changes_passes(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    res = tf_guardrails.evaluate({"resource_changes": []}, {})
    assert res["allowed"] is True
    assert len(res["violations"]) == 0
    assert "no_open_ingress_0000" in res["passed"]


def test_blocks_open_ingress_0000(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    ch = _change(
        "huaweicloud_vpc_security_group_rule.bad",
        "huaweicloud_vpc_security_group_rule",
        {"cidr": "0.0.0.0/0", "direction": "ingress", "port_range_min": 22},
    )
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    assert res["allowed"] is False
    assert any(v["policy_id"] == "no_open_ingress_0000" for v in res["violations"])


def test_allows_restricted_cidr(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    ch = _change(
        "huaweicloud_vpc_security_group_rule.ok",
        "huaweicloud_vpc_security_group_rule",
        {"cidr": "10.0.0.0/24", "direction": "ingress", "port_range_min": 22},
    )
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    assert "no_open_ingress_0000" in res["passed"]


def test_blocks_missing_owner_tag(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    monkeypatch.setenv("HWC_REQUIRE_OWNER_TAG", "1")
    ch = _change(
        "huaweicloud_compute_instance.web",
        "huaweicloud_compute_instance",
        {"name": "web", "tags": {"env": "prod"}},
    )
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    assert res["allowed"] is False
    assert any(v["policy_id"] == "require_owner_tag" for v in res["violations"])


def test_passes_with_owner_tag(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    ch = _change(
        "huaweicloud_compute_instance.web",
        "huaweicloud_compute_instance",
        {"name": "web", "tags": {"Owner": "team-a"}},
    )
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    assert "require_owner_tag" in res["passed"]


def test_region_allowed_blocks(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    monkeypatch.setenv("HWC_ALLOWED_REGIONS", "la-south-2,cn-north-4")
    ch = _change("huaweicloud_compute_instance.web", "huaweicloud_compute_instance",
                  {"name": "web", "region": "ap-southeast-1", "tags": {"Owner": "x"}})
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    assert any(v["policy_id"] == "region_allowed" for v in res["violations"])


def test_region_allowed_empty_allows_all(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    monkeypatch.setenv("HWC_ALLOWED_REGIONS", "")
    ch = _change("huaweicloud_compute_instance.web", "huaweicloud_compute_instance",
                  {"name": "web", "region": "ap-southeast-1", "tags": {"Owner": "x"}})
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    assert "region_allowed" in res["passed"]


def test_flavor_minimum_warn(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    monkeypatch.setenv("HWC_MIN_FLAVOR", "s6.small.1")
    ch = _change("huaweicloud_compute_instance.web", "huaweicloud_compute_instance",
                  {"name": "web", "flavor_id": "s6.micro.1", "tags": {"Owner": "x"}})
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    flav = [v for v in res["violations"] if v["policy_id"] == "flavor_minimum"]
    assert flav
    assert flav[0]["severity"] == "warn"
    assert res["allowed"] is True  # warn no bloquea


def test_rds_public_ip_warn(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    ch = _change("huaweicloud_rds_instance.db", "huaweicloud_rds_instance",
                  {"name": "db", "public_ips": ["1.2.3.4"]})
    res = tf_guardrails.evaluate({"resource_changes": [ch]}, {})
    assert any(v["policy_id"] == "no_public_eip_on_rds" for v in res["violations"])


def test_hcl_static_open_sg_detected(monkeypatch):
    """Chequeo estático sobre .tf: SG ingress 0.0.0.0/0 en el HCL."""
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    files = {
        "main.tf": (
            'resource "huaweicloud_vpc_security_group_rule" "bad" {\n'
            '  direction = "ingress"\n'
            '  cidr      = "0.0.0.0/0"\n'
            '  port_range_min = 22\n'
            '}\n'
        ),
    }
    res = tf_guardrails.evaluate({}, files)
    assert any(v["policy_id"] == "no_open_ingress_0000" for v in res["violations"])


def test_format_violations_empty(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    assert tf_guardrails.format_violations({"enabled": True, "violations": []}) == "🛡 Guardrails: todas las políticas pasaron."


def test_format_violations_blocked(monkeypatch):
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    res = {"enabled": True, "allowed": False, "violations": [
        {"policy_id": "no_open_ingress_0000", "severity": "block", "address": "x", "message": "m"}
    ]}
    out = tf_guardrails.format_violations(res)
    assert "BLOQUEADO" in out


def test_extract_block_balanced():
    content = 'resource "x" "y" { a = 1 { b = 2 } } trailing'
    block = tf_guardrails._extract_block(content, len('resource "x" "y" '))
    assert block.startswith("{") and block.endswith("}")
    assert "a = 1" in block and "b = 2" in block
    assert "trailing" not in block


@pytest.mark.asyncio
async def test_evaluate_conversation_fail_open(monkeypatch, tmp_path):
    """Si el plan falla, evalúa sólo HCL (no rompe)."""
    from app import terraform_executor
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")

    # Forzar work dir en tmp_path y un .tf limpio.
    monkeypatch.setattr(terraform_executor, "get_work_dir", lambda cid: tmp_path)
    (tmp_path / "main.tf").write_text('resource "huaweicloud_vpc" "x" {\n  name = "x"\n}\n')

    async def fake_plan_out(cid):
        return terraform_executor.TFResult("plan", False, "", "err", 1, str(tmp_path))
    monkeypatch.setattr(terraform_executor, "tf_plan_out", fake_plan_out)

    async def fake_parse(work_dir):
        return None
    from app import cost_estimate
    monkeypatch.setattr(cost_estimate, "parse_plan_json", fake_parse)

    res = await tf_guardrails.evaluate_conversation(1)
    assert res["enabled"] is True
    assert res["allowed"] is True  # HCL limpio → sin violaciones
