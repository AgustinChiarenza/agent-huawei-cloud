"""El total de BSS venía truncado porque pedíamos el detalle diario.

`ListCustomerselfResourceRecords` tiene `statistic_type` con default 3 ("por
detalle"): un record por recurso POR DÍA. Nunca lo pasábamos, así que un mes
eran ~24.000 records contra los ~126 del total mensual por recurso, y el tope
de `_BSS_MAX_RECORDS` (5000) descartaba el resto sin decir nada. Septiembre
2026 mostraba 6.83 USD de 439.07 facturados, porque los primeros 5000 records
que devolvió BSS eran los sub-centavo del storage interno de MaaS. El error no
era un porcentaje fijo: dependía del orden en que BSS mandara las páginas.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import credentials, obs_billing, obs_client


@pytest.fixture(autouse=True)
def login(monkeypatch):
    credentials.set_credentials("AK-BSS", "SK", "la-south-2")
    obs_billing._bss_cache.update(key=None, ts=0.0, data=None)
    monkeypatch.setattr(obs_billing, "_is_closed_cycle", lambda cycle: False)
    yield
    credentials.clear()
    obs_billing._bss_cache.update(key=None, ts=0.0, data=None)


class _Resp:
    def __init__(self, records, total):
        self.fee_records = records
        self.total_count = total


class _Rec:
    def __init__(self, i, amount=1.0):
        self.resource_id = f"r-{i}"
        self.resource_name = f"nombre-{i}"
        self.cloud_service_type = "hws.service.type.modelarts"
        self.cloud_service_type_name = "ModelArts"
        self.resource_type = "hws.resource.type.modelartstokens"
        self.resource_type_name = "ModelArts Tokens"
        self.amount = amount
        self.usage = 100.0
        self.usage_measure_id = "109"
        self.unit_price = 0.001
        self.unit = "USD/1k tokens"
        self.region = "la-south-2"
        self.region_name = "LA-Santiago"
        self.charge_mode = "3"


class _Bss:
    """Fake que se comporta como la API: `statistic_type` cambia cuántos records
    hay. Con el default (3) son 30 por recurso — uno por día."""

    def __init__(self, recursos=10, dias=30):
        self.recursos, self.dias = recursos, dias
        self.vistos: list[int | None] = []

    def list_customerself_resource_records(self, req):
        st = getattr(req, "statistic_type", None)
        self.vistos.append(st)
        n = self.recursos if st == 1 else self.recursos * self.dias
        off = getattr(req, "offset", 0) or 0
        lim = getattr(req, "limit", 100) or 100
        page = [_Rec(i) for i in range(off, min(off + lim, n))]
        return _Resp(page, n)


def test_el_breakdown_pide_el_agregado_por_ciclo(monkeypatch):
    bss = _Bss()
    monkeypatch.setattr(obs_client, "bss_client", lambda: bss)

    obs_billing._bss_all_records("2026-09")

    assert bss.vistos[0] == obs_billing._BSS_STAT_CICLO == 1, \
        "sin statistic_type=1 la API devuelve el detalle diario y el tope trunca"


def test_el_agregado_por_ciclo_trae_un_record_por_recurso(monkeypatch):
    """Con el default se traían 300 records (10 recursos × 30 días) para el mismo
    mes; el breakdown sólo necesita los 10 totales."""
    bss = _Bss(recursos=10, dias=30)
    monkeypatch.setattr(obs_client, "bss_client", lambda: bss)

    assert len(obs_billing._bss_all_records("2026-09")) == 10


def test_si_hay_mas_records_que_el_tope_lo_grita(monkeypatch, caplog):
    """Truncar callado es lo que dejó el total en 6.83 de 439. Tiene que doler."""
    bss = _Bss(recursos=obs_billing._BSS_MAX_RECORDS + 500, dias=1)
    monkeypatch.setattr(obs_client, "bss_client", lambda: bss)

    with caplog.at_level("ERROR"):
        recs = obs_billing._bss_all_records("2026-09")

    assert len(recs) == obs_billing._BSS_MAX_RECORDS
    assert any("INCOMPLETO" in r.message or "INCOMPLETO" in r.getMessage()
               for r in caplog.records), "truncó sin avisar"


def test_el_diario_sigue_pidiendo_por_dia(monkeypatch):
    """`bss_daily_breakdown` necesita la fecha de cada record: el agregado por
    ciclo la perdería."""
    bss = _Bss()
    monkeypatch.setattr(obs_client, "bss_client", lambda: bss)

    obs_billing._bss_records_for_range("2026-09-01", "2026-09-05")

    assert bss.vistos[0] == obs_billing._BSS_STAT_DIA == 2


def test_bss_ecs_usage_pide_por_ciclo(monkeypatch):
    bss = _Bss()
    monkeypatch.setattr(obs_client, "bss_client", lambda: bss)

    obs_billing.bss_ecs_usage("2026-09")

    assert bss.vistos[0] == obs_billing._BSS_STAT_CICLO


def test_el_cache_en_disco_esta_versionado(monkeypatch):
    """Los meses cerrados se cachean para siempre: los archivos escritos con la
    query vieja tienen los datos truncados y hay que dejarlos huérfanos."""
    escritas: list[str] = []
    bss = _Bss()
    monkeypatch.setattr(obs_client, "bss_client", lambda: bss)
    monkeypatch.setattr(obs_billing, "_is_closed_cycle", lambda cycle: True)
    monkeypatch.setattr(obs_billing, "_bss_disk_get", lambda key: None)
    monkeypatch.setattr(obs_billing, "_bss_disk_set", lambda key, data: escritas.append(key))

    obs_billing._bss_all_records("2026-08")
    obs_billing.bss_ecs_usage("2026-08")

    assert escritas, "no cacheó nada"
    assert all(obs_billing._BSS_CACHE_VER in k for k in escritas), escritas
