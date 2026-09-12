"""Snapshot del inventario: una foto por cuenta, no una lista por turno.

Lo que más importa acá es la dimensión de cuenta en la key: es el mismo bug que
ya apareció en los caches de billing y de project_id, y con function calling el
agente consulta más seguido, así que la superficie es mayor.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import credentials, observability_service
from app.agent import snapshot

RECURSOS_A = [
    {"type": "ecs", "region": "la-south-2", "id": "ecs-1"},
    {"type": "ecs", "region": "la-south-2", "id": "ecs-2"},
    {"type": "vpc", "region": "la-south-2", "id": "vpc-1"},
]
RECURSOS_B = [{"type": "rds", "region": "sa-brazil-1", "id": "rds-9"}]


@pytest.fixture(autouse=True)
def limpio():
    snapshot.limpiar_cache()
    yield
    snapshot.limpiar_cache()
    credentials.clear()


@pytest.fixture
def listado(monkeypatch):
    estado = {"llamadas": 0, "devuelve": RECURSOS_A}

    def fake():
        estado["llamadas"] += 1
        return estado["devuelve"]

    monkeypatch.setattr(observability_service, "list_resources", fake)
    return estado


def test_resume_por_tipo_y_region(listado):
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")
    snap = snapshot.obtener()
    assert snap["total"] == 3
    assert snap["por_tipo"] == {"ecs": 2, "vpc": 1}
    assert snap["por_region"] == {"la-south-2": 3}


def test_cachea_por_cuenta(listado):
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")
    snapshot.obtener()
    snapshot.obtener()
    assert listado["llamadas"] == 1, "no puede re-listar en cada turno"


def test_dos_cuentas_no_comparten_snapshot(listado):
    """El bug que ya apareció en project_id y en billing: key sin cuenta."""
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")
    a = snapshot.obtener()

    listado["devuelve"] = RECURSOS_B
    credentials.set_credentials("AK-B", "SK-B", "sa-brazil-1")
    b = snapshot.obtener()

    assert a["por_tipo"] == {"ecs": 2, "vpc": 1}
    assert b["por_tipo"] == {"rds": 1}, "le sirvió el inventario de la otra cuenta"
    assert listado["llamadas"] == 2


def test_refrescar_ignora_el_cache(listado):
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")
    snapshot.obtener()
    snapshot.obtener(refrescar=True)
    assert listado["llamadas"] == 2


def test_sin_credenciales_no_hay_snapshot(listado):
    credentials.clear()
    assert snapshot.obtener() is None
    assert listado["llamadas"] == 0, "ni siquiera intenta listar"


def test_si_falla_el_listado_devuelve_lo_anterior(listado, monkeypatch):
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")
    viejo = snapshot.obtener()

    def rota():
        raise RuntimeError("Huawei no responde")

    monkeypatch.setattr(observability_service, "list_resources", rota)
    assert snapshot.obtener(refrescar=True) == viejo, "mejor una foto vieja que ninguna"


def test_si_falla_y_no_hay_nada_previo_devuelve_none(monkeypatch):
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")

    def rota():
        raise RuntimeError("Huawei no responde")

    monkeypatch.setattr(observability_service, "list_resources", rota)
    assert snapshot.obtener() is None


def test_el_texto_para_el_modelo_es_util(listado):
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")
    texto = snapshot.como_texto(snapshot.obtener())
    assert "3 recursos" in texto
    assert "2 ecs" in texto
    assert "la-south-2" in texto


def test_una_cuenta_vacia_no_agrega_ruido_al_contexto(listado):
    listado["devuelve"] = []
    credentials.set_credentials("AK-A", "SK-A", "la-south-2")
    assert snapshot.como_texto(snapshot.obtener()) == ""
    assert snapshot.como_texto(None) == ""


# --- TTL adaptivo tras un apply/destroy -------------------------------------


def test_una_mutacion_invalida_el_snapshot(listado):
    """Después de un apply el agente decía "no veo la VPC que acabás de crear":
    el snapshot de 120 s era el de antes."""
    snapshot.obtener()
    assert listado["llamadas"] == 1
    listado["devuelve"] = RECURSOS_A + [{"type": "vpc", "region": "la-south-2", "id": "vpc-nueva"}]
    snapshot.marcar_mutacion()
    snap = snapshot.obtener()
    assert listado["llamadas"] == 2
    assert snap["por_tipo"]["vpc"] == 2


def test_tras_una_mutacion_el_ttl_es_corto_y_despues_vuelve_al_normal(monkeypatch):
    cuenta = "c1"
    ahora = 1000.0
    assert snapshot.ttl_para(cuenta, ahora) == snapshot.SNAPSHOT_TTL_SEC
    snapshot._mutado[cuenta] = ahora
    assert snapshot.ttl_para(cuenta, ahora + 1) == snapshot.TTL_TRAS_MUTACION_SEC
    assert snapshot.ttl_para(cuenta, ahora + snapshot.VENTANA_MUTACION_SEC + 1) == snapshot.SNAPSHOT_TTL_SEC


def test_la_mutacion_de_una_cuenta_no_toca_a_la_otra(listado):
    snapshot.obtener()
    credentials.set_credentials("HPUAOTRACUENTA9", "otra-secret", "la-south-2")
    listado["devuelve"] = RECURSOS_B
    snapshot.obtener()
    assert listado["llamadas"] == 2
    snapshot.marcar_mutacion()          # sobre la cuenta B
    credentials.set_credentials("HPUATEST1234", "secret-test-key", "la-south-2")
    snapshot.obtener()                  # A sigue en caché
    assert listado["llamadas"] == 2


def test_marcar_mutacion_sin_credenciales_no_rompe():
    credentials.clear()
    snapshot.marcar_mutacion()
    assert snapshot._mutado == {}


@pytest.mark.asyncio
async def test_un_apply_exitoso_marca_la_mutacion(tmp_path, monkeypatch):
    """El hook vive en run_terraform, el único punto por donde pasan apply y
    destroy (con o sin auto-curación)."""
    from app import terraform_executor as tf
    marcadas = []
    monkeypatch.setattr(snapshot, "marcar_mutacion", lambda cuenta=None: marcadas.append(1))

    class _Proc:
        returncode = 0

        async def communicate(self):
            return b"Apply complete!", b""

    async def fake_exec(*a, **kw):
        return _Proc()

    monkeypatch.setattr(tf.asyncio, "create_subprocess_exec", fake_exec)
    r = await tf.run_terraform("apply", tmp_path)
    assert r.success and marcadas == [1]
    await tf.run_terraform("plan", tmp_path)
    assert marcadas == [1], "un plan no muta nada"
