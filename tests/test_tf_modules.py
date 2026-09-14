"""Tests de tf_modules: registry + write_module + ensure_modules + instantiate (mockeado)."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import terraform_executor, tf_modules


def test_list_modules_includes_known():
    mods = {m["name"] for m in tf_modules.list_modules()}
    assert "huawei-ecs" in mods
    assert "huawei-obs-bucket" in mods


def test_list_modules_has_variables():
    mods = {m["name"]: m for m in tf_modules.list_modules()}
    ecs = mods["huawei-ecs"]
    var_names = {v["name"] for v in ecs["variables"]}
    assert "name" in var_names
    assert "flavor_id" in var_names
    assert "image_id" in var_names


def test_write_module_creates_files(tmp_path):
    mod_dir = tf_modules.write_module(tmp_path, "huawei-ecs")
    assert mod_dir is not None
    assert (mod_dir / "main.tf").exists()
    assert (mod_dir / "variables.tf").exists()
    assert (mod_dir / "outputs.tf").exists()
    content = (mod_dir / "main.tf").read_text()
    assert "huaweicloud_compute_instance" in content
    assert "huaweicloud_vpc" in content


def test_write_module_unknown_returns_none(tmp_path):
    assert tf_modules.write_module(tmp_path, "no-existe") is None


def test_write_module_idempotent(tmp_path):
    tf_modules.write_module(tmp_path, "huawei-ecs")
    mod_dir = tf_modules.write_module(tmp_path, "huawei-ecs")  # no debe romper
    assert (mod_dir / "main.tf").exists()


def test_ensure_modules_detects_reference(tmp_path):
    # Root main.tf referencia el módulo.
    (tmp_path / "main.tf").write_text(
        'module "web" {\n  source = "./modules/huawei-ecs"\n  name = "web"\n}\n'
    )
    written = tf_modules.ensure_modules(tmp_path)
    assert "huawei-ecs" in written
    assert (tmp_path / "modules" / "huawei-ecs" / "main.tf").exists()


def test_ensure_modules_no_reference(tmp_path):
    (tmp_path / "main.tf").write_text('resource "huaweicloud_vpc" "x" {\n  name = "x"\n}\n')
    written = tf_modules.ensure_modules(tmp_path)
    assert written == []


def test_ensure_modules_unknown_module_warning(tmp_path):
    (tmp_path / "main.tf").write_text(
        'module "x" {\n  source = "./modules/no-existe"\n}\n'
    )
    written = tf_modules.ensure_modules(tmp_path)
    assert written == []  # no lo escribe, sólo warning


def test_root_hcl_has_module_block():
    files = tf_modules._root_hcl("huawei-ecs", {"name": "web", "image_id": "img-123"}, "la-south-2")
    assert 'module "huawei_ecs"' in files["main.tf"]
    assert 'source = "./modules/huawei-ecs"' in files["main.tf"]
    assert 'name = "web"' in files["main.tf"]
    assert 'image_id = "img-123"' in files["main.tf"]
    assert "huaweicloud/huaweicloud" in files["versions.tf"]


def test_instantiate_unknown_module():
    res = tf_modules.instantiate("no-existe", {}, -1)
    assert res["ok"] is False
    assert "desconocido" in res["error"]


def test_list_modules_includes_rds():
    mods = {m["name"] for m in tf_modules.list_modules()}
    assert "huawei-rds" in mods


def test_list_modules_includes_elb():
    mods = {m["name"] for m in tf_modules.list_modules()}
    assert "huawei-elb" in mods


def test_list_modules_includes_nat():
    mods = {m["name"] for m in tf_modules.list_modules()}
    assert "huawei-nat-gateway" in mods


def test_write_rds_module_creates_files(tmp_path):
    """El módulo RDS escribe main.tf/variables.tf/outputs.tf con los resources esperados."""
    mod_dir = tf_modules.write_module(tmp_path, "huawei-rds")
    assert mod_dir is not None
    assert (mod_dir / "main.tf").exists()
    assert (mod_dir / "variables.tf").exists()
    assert (mod_dir / "outputs.tf").exists()
    content = (mod_dir / "main.tf").read_text()
    assert "huaweicloud_rds_instance" in content
    assert "huaweicloud_vpc" in content
    assert "huaweicloud_networking_secgroup" in content


def test_write_elb_module_creates_files(tmp_path):
    """El módulo ELB escribe los resources de loadbalancer, listener y backendgroup."""
    mod_dir = tf_modules.write_module(tmp_path, "huawei-elb")
    assert mod_dir is not None
    content = (mod_dir / "main.tf").read_text()
    assert "huaweicloud_elb_loadbalancer" in content
    assert "huaweicloud_elb_listener" in content
    assert "huaweicloud_elb_backendgroup" in content
    assert "huaweicloud_elb_healthcheck" in content
    # availability_zone debe ser lista (documentado en el system prompt).
    assert "availability_zone" in content


def test_write_nat_module_creates_files(tmp_path):
    """El módulo NAT gateway escribe nat_gateway + snat_rule."""
    mod_dir = tf_modules.write_module(tmp_path, "huawei-nat-gateway")
    assert mod_dir is not None
    content = (mod_dir / "main.tf").read_text()
    assert "huaweicloud_nat_gateway" in content
    assert "huaweicloud_snat_rule" in content


def test_root_hcl_rds():
    """_root_hcl genera el module block correcto para RDS con sus parámetros."""
    files = tf_modules._root_hcl(
        "huawei-rds",
        {"name": "mydb", "admin_pass": "S3cret!23", "engine": "postgresql"},
        "la-south-2",
    )
    assert 'module "huawei_rds"' in files["main.tf"]
    assert 'source = "./modules/huawei-rds"' in files["main.tf"]
    assert 'name = "mydb"' in files["main.tf"]
    assert 'engine = "postgresql"' in files["main.tf"]


def test_root_hcl_elb():
    """_root_hcl genera el module block correcto para ELB."""
    files = tf_modules._root_hcl(
        "huawei-elb",
        {"name": "myelb", "subnet_id": "subnet-123"},
        "la-south-2",
    )
    assert 'module "huawei_elb"' in files["main.tf"]
    assert 'source = "./modules/huawei-elb"' in files["main.tf"]
    assert 'name = "myelb"' in files["main.tf"]
    assert 'subnet_id = "subnet-123"' in files["main.tf"]


def test_root_hcl_nat():
    """_root_hcl genera el module block correcto para NAT gateway."""
    files = tf_modules._root_hcl(
        "huawei-nat-gateway",
        {"name": "mynat", "subnet_id": "subnet-456"},
        "la-south-2",
    )
    assert 'module "huawei_nat_gateway"' in files["main.tf"]
    assert 'source = "./modules/huawei-nat-gateway"' in files["main.tf"]
    assert 'name = "mynat"' in files["main.tf"]


def test_rds_module_has_sensitive_vars():
    """admin_pass, access_key y secret_key deben ser sensitive en variables.tf."""
    mod_dir = tf_modules.write_module(Path("/tmp/_test_rds_mod"), "huawei-rds")
    var_content = (mod_dir / "variables.tf").read_text()
    assert 'sensitive = true' in var_content
    assert 'variable "admin_pass"' in var_content


def test_instantiate_mocked_pipeline(monkeypatch, tmp_path):
    """Mockea write_files + tf_init/validate/plan para testear instantiate end-to-end."""
    conv_id = -12345
    work_dir = tmp_path / str(conv_id)
    work_dir.mkdir(parents=True)

    monkeypatch.setattr(terraform_executor, "write_files", lambda cid, f: work_dir)

    async def fake_init(cid):
        return terraform_executor.TFResult("init", True, "", "", 0, str(work_dir))

    async def fake_validate(cid):
        return terraform_executor.TFResult("validate", True, "", "", 0, str(work_dir))

    async def fake_plan(cid):
        return terraform_executor.TFResult("plan", True, "Plan: 3 to add.", "", 0, str(work_dir))

    monkeypatch.setattr(terraform_executor, "tf_init", fake_init)
    monkeypatch.setattr(terraform_executor, "tf_validate", fake_validate)
    monkeypatch.setattr(terraform_executor, "tf_plan_out", fake_plan)

    res = tf_modules.instantiate("huawei-obs-bucket", {"name": "my-bkt"}, conv_id)
    assert res["ok"] is True
    assert res["plan"]["success"] is True
    assert "3 to add" in res["plan"]["stdout"]
