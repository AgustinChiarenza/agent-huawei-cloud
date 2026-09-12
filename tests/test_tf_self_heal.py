"""Self-heal de Terraform con el contenido del archivo en el prompt.

Antes iba sólo el error: el modelo, sin ver el .tf, reescribía de memoria,
cambiaba lo que estaba bien, perdía recursos y el heal terminaba en OTRO
error. Acá se cuida que el prompt lleve los archivos actuales, que el que
Terraform nombra vaya primero, que no se pase del presupuesto y que sin
archivos en disco el heal siga funcionando como antes.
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

from app import chat_service
from app import terraform_executor as tf


def test_el_archivo_que_terraform_nombra_va_primero():
    files = {"vars.tf": "variable \"a\" {}", "main.tf": "resource \"x\" \"y\" {}", "out.tf": "output \"o\" {}"}
    err = "Error: Unsupported argument\n\n  on main.tf line 3, in resource \"x\" \"y\":"
    out = tf.archivos_para_heal(err, files)
    assert list(out)[0] == "main.tf"
    assert set(out) == set(files)


def test_sin_archivo_nombrado_van_todos_en_orden():
    files = {"b.tf": "b", "a.tf": "a"}
    out = tf.archivos_para_heal("Error: Provider produced inconsistent result", files)
    assert list(out) == ["a.tf", "b.tf"]


def test_el_presupuesto_corta_pero_nunca_deja_afuera_al_nombrado(monkeypatch):
    monkeypatch.setattr(tf, "_HEAL_MAX_CHARS", 100)
    files = {"a.tf": "x" * 90, "main.tf": "y" * 90, "z.tf": "z" * 90}
    out = tf.archivos_para_heal("on main.tf line 1", files)
    assert list(out) == ["main.tf"]


def test_read_files_ignora_state_y_dot_terraform(tmp_path, monkeypatch):
    monkeypatch.setattr(tf, "TF_WORK_DIR", tmp_path)
    d = tmp_path / "7"
    (d / ".terraform").mkdir(parents=True)
    (d / "main.tf").write_text("resource {}")
    (d / "terraform.tfvars").write_text("a = 1")
    (d / "terraform.tfstate").write_text("{}")
    (d / "plan.tfplan").write_bytes(b"\x00")
    assert tf.read_files(7) == {"main.tf": "resource {}", "terraform.tfvars": "a = 1"}
    assert tf.read_files(999) == {}


@pytest.mark.asyncio
async def test_el_prompt_de_heal_lleva_el_archivo_y_el_error(tmp_path, monkeypatch):
    """El modelo tiene que ver el .tf actual, en el mismo formato en que lo
    devuelve, y la corrección se escribe a disco."""
    monkeypatch.setattr(tf, "TF_WORK_DIR", tmp_path)
    (tmp_path / "3").mkdir()
    (tmp_path / "3" / "main.tf").write_text('resource "huaweicloud_vpc" "v" {\n  nmae = "x"\n}\n')

    prompts = []

    async def fake_modelo(messages, model, temperature):
        prompts.append(messages)
        return '<<<FILE:main.tf>>>\nresource "huaweicloud_vpc" "v" {\n  name = "x"\n}\n<<<ENDFILE>>>'

    monkeypatch.setattr(chat_service.maas_client, "chat_completion", fake_modelo)

    class _Agente:
        system_prompt = "sos terraform"
        model_name = "glm"

    ok = await chat_service._self_heal(
        None, _Agente(), 3, 'Error: Unsupported argument\n  on main.tf line 2: nmae')
    assert ok
    user = prompts[0][1]["content"]
    assert "on main.tf line 2" in user
    assert "<<<FILE:main.tf>>>" in user and 'nmae = "x"' in user
    assert "corregí sobre ESTOS" in user
    assert 'name = "x"' in (tmp_path / "3" / "main.tf").read_text()


@pytest.mark.asyncio
async def test_sin_archivos_en_disco_el_heal_manda_solo_el_error(tmp_path, monkeypatch):
    monkeypatch.setattr(tf, "TF_WORK_DIR", tmp_path)
    prompts = []

    async def fake_modelo(messages, model, temperature):
        prompts.append(messages)
        return "no puedo"

    monkeypatch.setattr(chat_service.maas_client, "chat_completion", fake_modelo)

    class _Agente:
        system_prompt = "s"
        model_name = "m"

    assert await chat_service._self_heal(None, _Agente(), 42, "Error: algo") is False
    assert "corregí sobre ESTOS" not in prompts[0][1]["content"]
