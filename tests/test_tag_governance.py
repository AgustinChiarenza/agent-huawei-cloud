"""Tags obligatorios en el plan de Terraform.

`require_owner_tag` cubría un solo tag y dos tipos de recurso. Un equipo real
necesita owner, env y cost-center en todo lo que se crea: es lo que hace que la
factura se pueda repartir y que alguien responda por cada recurso. Es también de
las primeras cosas que pide una revisión de compliance.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import tf_guardrails as gr


def _plan(*recursos):
    return {"resource_changes": [
        {"address": a, "type": t, "change": {"actions": acc, "after": after}}
        for a, t, acc, after in recursos
    ]}


def _crear(address, tipo="huaweicloud_compute_instance", tags=None):
    return (address, tipo, ["create"], {"tags": tags if tags is not None else {}})


@pytest.fixture
def exige(monkeypatch):
    def _set(*tags):
        monkeypatch.setenv("HWC_REQUIRED_TAGS", ",".join(tags))
    return _set


def test_sin_configurar_no_exige_nada(monkeypatch):
    monkeypatch.delenv("HWC_REQUIRED_TAGS", raising=False)
    assert gr._eval_required_tags(_plan(_crear("ecs.a")), {}) == []


def test_marca_los_tags_que_faltan(exige):
    exige("owner", "env", "cost-center")
    v = gr._eval_required_tags(_plan(_crear("ecs.a", tags={"owner": "ana"})), {})
    assert len(v) == 1
    assert v[0]["message"] == "Faltan los tags env, cost-center."
    assert v[0]["address"] == "ecs.a"


def test_el_mensaje_se_lee_bien_con_uno_solo(exige):
    """El mensaje lo lee una persona que tiene que arreglar el .tf."""
    exige("owner")
    v = gr._eval_required_tags(_plan(_crear("ecs.a", tags={})), {})
    assert v[0]["message"] == "Falta el tag owner."


def test_pasa_si_estan_todos(exige):
    exige("owner", "env")
    plan = _plan(_crear("ecs.a", tags={"owner": "ana", "env": "prod", "extra": "x"}))
    assert gr._eval_required_tags(plan, {}) == []


def test_no_rechaza_por_mayusculas(exige):
    """Huawei y la gente escriben Owner, owner y OWNER. Rechazar por eso sería
    ruido, no gobierno."""
    exige("owner", "env")
    plan = _plan(_crear("ecs.a", tags={"Owner": "ana", "ENV": "prod"}))
    assert gr._eval_required_tags(plan, {}) == []


def test_solo_valida_lo_que_se_crea(exige):
    """No rompemos lo que ya existe: un update no dispara la política."""
    exige("owner")
    plan = {"resource_changes": [{
        "address": "ecs.vieja", "type": "huaweicloud_compute_instance",
        "change": {"actions": ["update"], "after": {"tags": {}}},
    }]}
    assert gr._eval_required_tags(plan, {}) == []


def test_ignora_lo_que_no_es_etiquetable(exige):
    """Una regla de security group no tiene tags: exigírselos sería un falso
    positivo que enseña a ignorar los guardrails."""
    exige("owner")
    plan = {"resource_changes": [{
        "address": "sg.regla", "type": "huaweicloud_networking_secgroup_rule",
        "change": {"actions": ["create"], "after": {"direction": "ingress"}},
    }]}
    assert gr._eval_required_tags(plan, {}) == []


def test_cubre_cualquier_tipo_etiquetable(exige):
    """La regla vieja miraba dos tipos hardcodeados. El provider agrega recursos
    seguido y una lista blanca desactualizada deja pasar justo lo nuevo."""
    exige("owner")
    plan = _plan(
        _crear("bucket", tipo="huaweicloud_obs_bucket"),
        _crear("rds", tipo="huaweicloud_rds_instance"),
        _crear("vpc", tipo="huaweicloud_vpc"),
    )
    direcciones = {v["address"] for v in gr._eval_required_tags(plan, {})}
    assert direcciones == {"bucket", "rds", "vpc"}


def test_la_politica_esta_publicada(monkeypatch):
    monkeypatch.setenv("HWC_REQUIRED_TAGS", "owner")
    ids = {p["id"] for p in gr.list_policies()}
    assert "required_tags" in ids


def test_bloquea_el_apply(monkeypatch):
    """severity=block: un plan sin los tags no puede aplicarse."""
    monkeypatch.setenv("HWC_GUARDRAILS_ENABLED", "1")
    monkeypatch.setenv("HWC_REQUIRED_TAGS", "owner")
    res = gr.evaluate(_plan(_crear("ecs.a")), {})
    assert res["enabled"] is True
    assert res["allowed"] is False
    assert any(v["policy_id"] == "required_tags" for v in res["violations"])
