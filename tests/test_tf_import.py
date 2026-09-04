"""Tests de tf_import: IMPORT_MAP + empty_resource_hcl + import_resource (mockeado)."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import terraform_executor, tf_import


def test_import_map_covers_core_types():
    expected = {"ecs", "vpc", "subnet", "evs", "eip", "elb", "rds", "nat"}
    assert expected.issubset(set(tf_import.IMPORT_MAP.keys()))
    assert tf_import.IMPORT_MAP["ecs"] == ("huaweicloud_compute_instance", "id")
    assert tf_import.IMPORT_MAP["vpc"] == ("huaweicloud_vpc", "id")
    assert tf_import.IMPORT_MAP["evs"] == ("huaweicloud_evs_volume", "id")


def test_importable_types_sorted():
    types = tf_import.importable_types()
    assert types == sorted(types)
    assert "ecs" in types


def test_conv_id_negative_and_deterministic():
    c1 = tf_import._conv_id_for("ecs", "abc-123")
    c2 = tf_import._conv_id_for("ecs", "abc-123")
    assert c1 == c2  # determinista
    assert c1 < 0  # negativo
    assert c1 <= -30_000_000  # rango imports
    # Diferentes recursos → (casi siempre) diferentes conv_ids.
    c3 = tf_import._conv_id_for("vpc", "xyz")
    assert c3 < 0


def test_empty_resource_hcl_has_empty_block():
    files = tf_import.empty_resource_hcl("ecs", "web-1", "la-south-2")
    assert "main.tf" in files
    assert "versions.tf" in files
    assert "providers.tf" in files
    assert "variables.tf" in files
    # Bloque resource vacío declarado.
    assert 'resource "huaweicloud_compute_instance" "web_1"' in files["main.tf"]
    # provider block presente.
    assert 'provider "huaweicloud"' in files["providers.tf"]
    # versions con source correcto.
    assert "huaweicloud/huaweicloud" in files["versions.tf"]


def test_empty_resource_hcl_safe_name():
    files = tf_import.empty_resource_hcl("vpc", "my.vpc:1", "la-south-2")
    assert 'resource "huaweicloud_vpc" "my_vpc_1"' in files["main.tf"]


def test_empty_resource_hcl_unknown_type_raises():
    with pytest.raises(KeyError):
        tf_import.empty_resource_hcl("unknown", "x")


@pytest.mark.asyncio
async def test_import_resource_unknown_type():
    res = await tf_import.import_resource("unknown", "x", "n")
    assert res["ok"] is False
    assert "no importable" in res["error"]


@pytest.mark.asyncio
async def test_import_resource_success_mocked(monkeypatch, tmp_path):
    """Mockea init/import/plan_generate y verifica que lee generated.tf."""
    files = tf_import.empty_resource_hcl("ecs", "web", "la-south-2")

    # write_files escribe a un tmp dir controlado.
    conv_id = tf_import._conv_id_for("ecs", "i-123")
    work_dir = tmp_path / str(conv_id)
    work_dir.mkdir(parents=True)
    (work_dir / "main.tf").write_text(files["main.tf"])

    monkeypatch.setattr(terraform_executor, "write_files", lambda cid, f: work_dir)

    async def fake_init(cid):
        return terraform_executor.TFResult("init", True, "", "", 0, str(work_dir))

    async def fake_import(cid, addr, rid):
        return terraform_executor.TFResult("import", True, "", "", 0, str(work_dir))

    async def fake_plan_gen(cid):
        # Simula que terraform escribió generated.tf.
        (work_dir / "generated.tf").write_text(
            'resource "huaweicloud_compute_instance" "web" {\n  name      = "web"\n  flavor_id = "s6.large.2"\n}\n'
        )
        return terraform_executor.TFResult("plan", True, "", "", 0, str(work_dir))

    monkeypatch.setattr(terraform_executor, "tf_init", fake_init)
    monkeypatch.setattr(terraform_executor, "tf_import", fake_import)
    monkeypatch.setattr(terraform_executor, "tf_plan_generate_config", fake_plan_gen)

    res = await tf_import.import_resource("ecs", "i-123", "web", "la-south-2")
    assert res["ok"] is True
    assert res["hcl"] is not None
    assert "huaweicloud_compute_instance" in res["hcl"]
    assert res["address"] == "huaweicloud_compute_instance.web"
    assert res["resource_id"] == "i-123"
    assert all(s["ok"] for s in res["steps"])


@pytest.mark.asyncio
async def test_import_resource_init_fails(monkeypatch, tmp_path):
    conv_id = tf_import._conv_id_for("ecs", "i-456")
    work_dir = tmp_path / str(conv_id)
    work_dir.mkdir(parents=True)
    monkeypatch.setattr(terraform_executor, "write_files", lambda cid, f: work_dir)

    async def fake_init(cid):
        return terraform_executor.TFResult("init", False, "", "provider not found", 1, str(work_dir))

    monkeypatch.setattr(terraform_executor, "tf_init", fake_init)
    res = await tf_import.import_resource("ecs", "i-456", "web", "la-south-2")
    assert res["ok"] is False
    assert res["step"] == "init"
    assert "init falló" in res["error"]
