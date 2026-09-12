"""Chequeo de sintaxis HCL en memoria (`tf_hcl_check`).

`terraform init` parsea la configuración: con una llave sin cerrar falla, y
un init fallido cortaba el pipeline SIN self-heal. Acá se cuida que el scanner
agarre los errores típicos del modelo (llave de menos, string cortado) sin
falsos positivos en HCL válido con interpolaciones, heredocs y comentarios, y
que el pipeline lo cure antes de llamar a init.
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
from app.tf_hcl_check import sanity_check

_VALIDO = '''
provider "huaweicloud" {
  region = "la-south-2" # una } en un comentario no cuenta
}

/* bloque
   con { llaves */
resource "huaweicloud_compute_instance" "web" {
  name      = "web-${var.env}-${lookup(var.m, "k")}"
  tags      = { role = "web", raw = "[" }
  user_data = <<-EOT
    #!/bin/bash
    echo "{"
  EOT
  ids = [1, (2 + 3)]
  escapada = "dice \\"hola\\""
}
'''


def test_hcl_valido_no_da_falsos_positivos():
    assert sanity_check({"main.tf": _VALIDO}) == []


@pytest.mark.parametrize("hcl,esperado", [
    ('resource "x" "y" {\n  name = "a"\n', "line 1: `{` sin cerrar"),
    ('resource "x" "y" {\n  name = "a\n}', "line 2: string sin cerrar"),
    ('resource "x" "y" {\n  ids = [1, 2}\n}', "line 2: `}` inesperado"),
    ('a = <<EOT\nhola\n', "heredoc <<EOT sin cerrar"),
    ('x = 1\n}\n', "line 2: `}` inesperado"),
])
def test_los_errores_tipicos_del_modelo_se_detectan(hcl, esperado):
    errores = sanity_check({"main.tf": hcl})
    assert len(errores) == 1 and esperado in errores[0]


def test_el_diagnostico_nombra_el_archivo_como_terraform():
    """`on main.tf line N` es lo que el self-heal usa para elegir qué mostrar."""
    errores = sanity_check({"vars.tf": "x = 1", "main.tf": "resource {\n"})
    assert errores == ["on main.tf line 1: `{` sin cerrar (falta `}`)"]
    assert tf.archivos_para_heal(errores[0], {"vars.tf": "x = 1", "main.tf": "resource {\n"})
    assert list(tf.archivos_para_heal(errores[0], {"vars.tf": "v", "main.tf": "m"}))[0] == "main.tf"


def test_solo_se_miran_tf_y_tfvars():
    assert sanity_check({"README.md": "{{{", "plan.tfplan": "{"}) == []


@pytest.mark.asyncio
async def test_el_pipeline_cura_la_sintaxis_antes_de_init(tmp_path, monkeypatch):
    """Antes: init fallaba con el error del parser y el pipeline terminaba ahí."""
    monkeypatch.setattr(tf, "TF_WORK_DIR", tmp_path)
    (tmp_path / "5").mkdir()
    (tmp_path / "5" / "main.tf").write_text('resource "huaweicloud_vpc" "v" {\n  name = "x"\n')

    heals = []

    async def fake_heal(db, agent, conversation_id, error_message):
        heals.append(error_message)
        (tmp_path / "5" / "main.tf").write_text('resource "huaweicloud_vpc" "v" {\n  name = "x"\n}\n')
        return True

    inits = []

    async def fake_init(conversation_id):
        inits.append(conversation_id)
        return tf.TFResult(command="init", success=False, stdout="", stderr="sin terraform en el test",
                           returncode=1, working_dir=str(tmp_path / "5"))

    class _Agente:
        system_prompt = "s"
        model_name = "m"

    monkeypatch.setattr(chat_service, "_self_heal", fake_heal)
    monkeypatch.setattr(chat_service, "_get_terraform_agent", lambda db, aid: _Agente())
    monkeypatch.setattr(tf, "tf_init", fake_init)

    r = await chat_service.run_terraform_pipeline(None, 5, None)
    assert len(heals) == 1 and "sintaxis HCL" in heals[0] and "line 1" in heals[0]
    # Init corrió DESPUÉS de curar, con el archivo ya cerrado.
    assert inits == [5]
    assert r.heal_attempts == 1 and r.healed
