"""Caché de ratings de BSS (`quote_pricing`).

BSS es lento y con rate limit; cotizar dos veces lo mismo (o 20 máquinas con el
mismo flavor) repetía requests idénticos. El caché guarda el precio por producto
rateado con éxito. Lo que se cuida acá: que un hit no llame a BSS, que un miss
parcial mande SÓLO lo que falta, que los fallos no se cacheen, que el TTL vence
y que dos cuentas no se mezclen.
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

from app import credentials, quote_pricing
from app.quote_pricing import HOURS_PER_MONTH, QuoteLine


class _Result:
    def __init__(self, id_, amount):
        self.id, self.amount = id_, amount
        self.official_website_amount = amount


class _Resp:
    currency = "USD"

    def __init__(self, results):
        self.product_rating_results = results


class _Bss:
    """Cuenta los requests y qué specs viajaron en cada uno."""
    def __init__(self, precio=0.10):
        self.precio = precio
        self.requests: list[list[str]] = []

    def list_on_demand_resource_ratings(self, req):
        infos = req.body.product_infos
        self.requests.append([i.resource_spec for i in infos])
        return _Resp([_Result(i.id, self.precio) for i in infos])


@pytest.fixture(autouse=True)
def _project_id_falso(monkeypatch):
    import app.obs_client as obs_client
    monkeypatch.setattr(obs_client, "project_id", lambda region: "proj-1", raising=False)


def _ecs(spec="s6.large.2", qty=1):
    return QuoteLine(kind="ecs", spec=spec, region="la-south-2", qty=qty)


def test_segunda_cotizacion_igual_no_llama_a_bss():
    bss = _Bss()
    a = [_ecs()]
    assert quote_pricing._rate_demand_batch(bss, "la-south-2", a) == (True, "")
    b = [_ecs()]
    assert quote_pricing._rate_demand_batch(bss, "la-south-2", b) == (True, "")
    assert len(bss.requests) == 1
    # La línea del hit queda igual de completa que la rateada en vivo.
    assert b[0].unit_price == 0.10
    assert b[0].amount == round(0.10 * HOURS_PER_MONTH, 2)
    assert b[0].currency == "USD" and b[0].source == "bss"


def test_miss_parcial_manda_solo_lo_que_falta():
    """Con 20 máquinas del mismo flavor, BSS ve UNA. Y si después aparece un
    disco nuevo, el request lleva el disco y no vuelve a llevar el flavor."""
    bss = _Bss()
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs()])
    lines = [_ecs(), QuoteLine(kind="evs", spec="GPSSD", region="la-south-2", size=40)]
    quote_pricing._rate_demand_batch(bss, "la-south-2", lines)
    assert bss.requests == [["s6.large.2"], ["GPSSD"]]
    assert all(ln.amount is not None for ln in lines)


def test_la_cantidad_es_parte_de_la_key():
    """`subscription_num` cambia el importe: 3 ECS no es el precio de 1."""
    bss = _Bss()
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs(qty=1)])
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs(qty=3)])
    assert len(bss.requests) == 2


def test_un_fallo_no_se_cachea():
    """Un 400 puede ser transitorio o un spec mal escrito que el usuario va a
    corregir: la próxima cotización tiene que volver a intentar."""
    class _Roto:
        llamadas = 0

        def list_on_demand_resource_ratings(self, req):
            self.llamadas += 1
            raise RuntimeError('{"error_msg":"Can not find product"}')

    roto = _Roto()
    for _ in range(2):
        ok, motivo = quote_pricing._rate_demand_batch(roto, "la-south-2", [_ecs()])
        assert not ok and "Can not find product" in motivo
    assert roto.llamadas == 2


def test_el_ttl_vence(monkeypatch):
    bss = _Bss()
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs()])
    monkeypatch.setattr(quote_pricing, "_RATING_TTL_SEGUNDOS", 0.0)
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs()])
    assert len(bss.requests) == 2


def test_dos_cuentas_no_comparten_precios():
    """`amount` trae el descuento comercial del tenant: el precio de una cuenta
    no es el de otra. La huella de la cuenta va en la key."""
    bss = _Bss()
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs()])
    credentials.set_credentials("HPUAOTRACUENTA9", "otra-secret", "la-south-2")
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs()])
    assert len(bss.requests) == 2


def test_el_prepago_tiene_su_propia_key():
    """Un mes prepago no es 730 h on-demand: modo y período van en la key."""
    class _BssPeriodo(_Bss):
        def list_rate_on_period_detail(self, req):
            infos = req.body.product_infos
            self.requests.append([f"period:{i.resource_spec}" for i in infos])

            class _Official:
                product_rating_results = [_Result(i.id, 50.0) for i in infos]

            class _R:
                currency = "USD"
                official_website_rating_result = _Official()

            return _R()

    bss = _BssPeriodo()
    quote_pricing._rate_demand_batch(bss, "la-south-2", [_ecs()])
    quote_pricing._rate_period_batch(bss, "la-south-2", [_ecs()], quote_pricing.PERIOD_MONTH, 1)
    quote_pricing._rate_period_batch(bss, "la-south-2", [_ecs()], quote_pricing.PERIOD_MONTH, 1)
    assert bss.requests == [["s6.large.2"], ["period:s6.large.2"]]
