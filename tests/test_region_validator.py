"""Validación de región antes de BSS/Terraform (`region_validator`).

El modelo inventaba regiones: `sa-east-1` (AWS) en una cotización, o
`sa-brazil-1` y `la-south-2` mezcladas. Cada una terminaba en un 400 críptico
de BSS o en un `terraform init` de 40 s que fallaba en el provider. Acá se
cuida que se corte antes, con la sugerencia correcta, y que una región que la
cuenta tiene habilitada pase aunque el SDK no la liste.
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

from app import region_validator as rv
from app.agent import local_tools


@pytest.mark.parametrize("entrada,esperado", [
    ("la-south-2", "la-south-2"),
    ("  SA-Brazil-1 ", "sa-brazil-1"),   # mayúsculas y espacios no son un error
    ("ap-southeast-1", "ap-southeast-1"),
])
def test_regiones_reales_pasan_normalizadas(entrada, esperado):
    assert rv.validar(entrada) == esperado


def test_un_codigo_de_aws_se_rechaza_y_se_dice_que_es_de_aws():
    """El usuario que migra ve `sa-east-1` en su factura y no sabe que no
    aplica: el error tiene que decirlo y traer el equivalente."""
    with pytest.raises(rv.RegionInvalida) as ei:
        rv.validar("sa-east-1")
    assert "AWS" in str(ei.value)
    assert ei.value.sugerencias == ["sa-brazil-1"]


def test_un_codigo_de_aws_sin_equivalente_no_inventa_uno():
    with pytest.raises(rv.RegionInvalida) as ei:
        rv.validar("us-east-1")
    assert ei.value.sugerencias == []


def test_una_ciudad_sugiere_su_codigo():
    with pytest.raises(rv.RegionInvalida) as ei:
        rv.validar("Santiago")
    assert ei.value.sugerencias == ["la-south-2"]


def test_un_codigo_parecido_sugiere_los_cercanos():
    with pytest.raises(rv.RegionInvalida) as ei:
        rv.validar("la-south-3")
    assert "la-south-2" in ei.value.sugerencias


def test_la_region_de_la_cuenta_manda_aunque_el_sdk_no_la_liste(monkeypatch):
    """Una región nueva tarda en llegar al SDK; si la cuenta la tiene
    habilitada, se cotiza ahí."""
    from app import obs_client
    monkeypatch.setattr(obs_client, "regiones_de_la_cuenta", lambda: ["xx-nueva-9"])
    assert rv.validar("xx-nueva-9") == "xx-nueva-9"


def test_sin_cuenta_igual_valida(monkeypatch):
    from app import obs_client

    def _sin_creds():
        raise RuntimeError("no creds")

    monkeypatch.setattr(obs_client, "regiones_de_la_cuenta", _sin_creds)
    assert rv.validar("la-south-2") == "la-south-2"
    assert not rv.es_valida("sa-east-1")


# --- Terraform: se lee la región literal de los .tf --------------------------


def test_regiones_en_hcl_lee_el_provider_y_la_variable():
    files = {
        "provider.tf": 'provider "huaweicloud" {\n  region = "la-south-2"\n}\n',
        "vars.tf": 'variable "region" {\n  default = "sa-brazil-1"\n}\n',
        "main.tf": 'resource "huaweicloud_vpc" "v" {\n  region = var.region\n}\n',
    }
    assert rv.regiones_en_hcl(files) == {"la-south-2", "sa-brazil-1"}
    assert rv.validar_hcl(files) == []


def test_validar_hcl_marca_la_region_inventada():
    errores = rv.validar_hcl({"main.tf": 'provider "huaweicloud" {\n  region = "sa-east-1"\n}'})
    assert len(errores) == 1 and "sa-brazil-1" in errores[0]


# --- Las tools de cotizar cortan antes de BSS -------------------------------


@pytest.mark.asyncio
async def test_cotizar_con_region_de_aws_no_llega_a_bss(monkeypatch):
    """Ni resolver de flavors ni BSS: la tool devuelve el error con la
    sugerencia para que el modelo reintente con la región correcta."""
    llamadas = []
    monkeypatch.setattr(local_tools, "_resolver_flavor", lambda a: llamadas.append(a))
    r = await local_tools.ejecutar("cotizar_ecs", {"region": "sa-east-1", "flavor": "s6.large.2"})
    assert r["ok"] is False
    assert "AWS" in r["error"]
    assert r["regiones_sugeridas"] == ["sa-brazil-1"]
    assert llamadas == []


@pytest.mark.asyncio
async def test_cotizar_factura_con_region_inventada_tampoco():
    r = await local_tools.ejecutar("cotizar_factura", {
        "region": "sa-east-1",
        "items": [{"kind": "ecs", "label": "web", "vcpus": 2, "ram_gb": 4, "source_cost": 30}],
    })
    assert r["ok"] is False and r["regiones_sugeridas"] == ["sa-brazil-1"]


# --- Lo que falta se pide, no se inventa --------------------------------------


def test_la_region_no_es_obligatoria_en_el_schema():
    """Con `region` requerida el modelo la inventaba (sa-east-1) para poder
    llamar la tool. Ahora se omite y cae a la de la cuenta."""
    por_nombre = {d["function"]["name"]: d["function"]["parameters"] for d in local_tools.definiciones()}
    assert "region" not in por_nombre["cotizar_ecs"]["required"]
    assert "region" not in por_nombre["cotizar_infra"]["required"]
    assert "region" not in por_nombre["cotizar_factura"]["required"]


@pytest.mark.asyncio
async def test_sin_cuenta_ni_region_la_tool_pide_la_region():
    from app import credentials
    credentials.clear()
    r = await local_tools.ejecutar("cotizar_ecs", {"flavor": "s6.large.2"})
    assert r["ok"] is False and "preguntale al usuario" in r["error"]


def test_el_prompt_dice_que_preguntar_y_que_no():
    from app import mcp_client
    p = mcp_client._PROMPT_AGENTE
    assert "preguntá UNA sola vez" in p
    assert "GPSSD" in p and "on-demand" in p
