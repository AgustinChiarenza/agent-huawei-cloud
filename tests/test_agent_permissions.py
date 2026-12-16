"""Arnés de permisos: qué puede hacer el agente en cada modo.

Lo que se prueba acá es la tabla de decisión. Es corta a propósito: si hace
falta leer código para saber si el agente puede destruir una VPC, el arnés no
sirve.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app.agent.permissions import (
    Denegado,
    Efecto,
    Modo,
    efecto_de_comando,
    efecto_de_tool,
    modo_de,
    permite,
    requiere_aprobacion,
    verificar,
)


def test_destroy_es_apply_no_plan():
    """Borrar es mutar. Hoy /api/tf/run corría destroy sin pasar por guardrails."""
    assert efecto_de_comando("destroy") is Efecto.APPLY
    assert efecto_de_comando("apply") is Efecto.APPLY


def test_los_comandos_que_no_tocan_infra_son_plan():
    for c in ("init", "validate", "plan"):
        assert efecto_de_comando(c) is Efecto.PLAN


def test_un_comando_desconocido_no_esta_clasificado():
    assert efecto_de_comando("import") is None
    assert efecto_de_comando("") is None


def test_solo_las_tools_de_la_allowlist_son_lectura():
    assert efecto_de_tool("ecs_list_servers") is Efecto.LECTURA
    # Borrar por API está habilitado, pero como APPLY: en modo plan pide
    # aprobación. Antes era None (bloqueada siempre) y todo iba por Terraform.
    assert efecto_de_tool("ecs_delete_server") is Efecto.APPLY
    # La de crear del MCP (disco SAS, EIP que compra de más) sigue sin exponerse.
    assert efecto_de_tool("ecs_create_server") is None, "sin clasificar = bloqueada"
    assert efecto_de_tool("inventada_por_el_modelo") is None


@pytest.mark.parametrize(
    "modo,efecto,esperado",
    [
        (Modo.SOLO_LECTURA, Efecto.LECTURA, True),
        (Modo.SOLO_LECTURA, Efecto.PLAN, False),
        (Modo.SOLO_LECTURA, Efecto.APPLY, False),
        (Modo.PLAN, Efecto.LECTURA, True),
        (Modo.PLAN, Efecto.PLAN, True),
        (Modo.PLAN, Efecto.APPLY, False),      # se puede, pero con aprobación
        (Modo.APPLY_AUTO, Efecto.APPLY, True),
    ],
)
def test_tabla_de_permisos(modo, efecto, esperado):
    assert permite(modo, efecto) is esperado


def test_lo_no_clasificado_nunca_se_permite():
    for modo in Modo:
        assert permite(modo, None) is False, "default deny"


def test_en_modo_plan_el_apply_pide_aprobacion():
    assert requiere_aprobacion(Modo.PLAN, Efecto.APPLY) is True
    # En apply_auto no hace falta aprobar, y en solo_lectura no se puede ni aprobando.
    assert requiere_aprobacion(Modo.APPLY_AUTO, Efecto.APPLY) is False
    assert requiere_aprobacion(Modo.SOLO_LECTURA, Efecto.APPLY) is False


def test_verificar_deja_pasar_lo_permitido():
    verificar(Modo.PLAN, Efecto.PLAN, "terraform plan")
    verificar(Modo.PLAN, Efecto.APPLY, "terraform apply")  # aprobable
    verificar(Modo.APPLY_AUTO, Efecto.APPLY, "terraform apply")


def test_verificar_corta_lo_prohibido():
    with pytest.raises(Denegado) as e:
        verificar(Modo.SOLO_LECTURA, Efecto.APPLY, "terraform destroy")
    assert "solo_lectura" in str(e.value)
    assert "terraform destroy" in str(e.value)


def test_el_mensaje_de_lo_no_clasificado_dice_qué_hacer():
    with pytest.raises(Denegado) as e:
        verificar(Modo.APPLY_AUTO, None, "ecs_delete_server")
    assert "permissions.py" in str(e.value), "el error tiene que decir dónde clasificarla"


def test_modo_invalido_cae_al_default():
    assert modo_de(None) is Modo.PLAN
    assert modo_de("") is Modo.PLAN
    assert modo_de("cualquier_cosa") is Modo.PLAN
    assert modo_de("solo_lectura") is Modo.SOLO_LECTURA
