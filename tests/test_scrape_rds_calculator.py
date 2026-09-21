"""RDS desde la calculadora pública al catálogo local.

La planilla oficial sólo cubre SQL Server; MySQL y PostgreSQL salían "sin
precios de RDS en el catálogo". La calculadora trae los tres motores con
vCPU/RAM y precio por hora. Estos tests fijan qué se toma del payload
(on-demand, dedupe por spec, volúmenes por GB) y qué se deja afuera
(throughput/IOPS de GPSSD2, specs sin precio o sin vCPU/RAM).
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

from app import bss_catalog, rds_resolver
from app import scrape_rds_calculator as scr


def _plan(mode, amount, factor="Duration"):
    return {"billingMode": mode, "amount": amount, "usageFactor": factor}


def _vm(spec, cpu, mem_gb, on_demand, mem_mb=None):
    return {
        "resourceSpecCode": spec, "cloudServiceType": "hws.service.type.rds",
        "resourceType": "hws.resource.type.rds.vm",
        "cpu": f"{cpu}BSSUNIT.pluralUnit.23", "mem": f"{mem_gb}BSSUNIT.pluralUnit.17",
        "productSpecSysDesc": f"DB Engine:MySQL;vCPU:{cpu}CORE;Memory:{mem_mb or mem_gb * 1024}MB",
        "planList": [_plan("YEARLY", on_demand * 8000), _plan("MONTHLY", on_demand * 700),
                     _plan("ONDEMAND", on_demand)],
    }


# Un recorte con la forma real del payload (2026-09-21, la-south-2).
PAYLOAD = {"region": "la-south-2", "product": {
    "rds_rds.vm": [
        _vm("rds.mysql.n1.4xlarge.4.ha", 16, 64, 1.2),
        _vm("rds.mysql.n1.4xlarge.4.ha", 16, 64, 1.2),          # repetido: otra versión de motor
        _vm("rds.pg.x1.xlarge.4", 4, 16, 0.45),
        # `mem` viene en GB redondeado; el desc en MB manda (12 GB reales).
        _vm("rds.pg.n1.xlarge.3", 4, 12, 0.40, mem_mb=12288),
        {"resourceSpecCode": "rds.mysql.sin.precio", "cpu": "4BSSUNIT", "mem": "16BSSUNIT",
         "planList": [_plan("MONTHLY", 100)]},
        {"resourceSpecCode": "rds.mysql.sin.cpu", "cpu": None, "mem": "16BSSUNIT",
         "planList": [_plan("ONDEMAND", 1.0)]},
    ],
    "rds_rds.volume": [
        {"resourceSpecCode": "rds.mysql.volume.cloudssd.ha", "planList": [_plan("ONDEMAND", 0.00048)]},
        {"resourceSpecCode": "rds.mysql.volume.gpssd2.throughput",
         "planList": [_plan("ONDEMAND", 5.2e-05, factor="throughput_duration")]},
        {"resourceSpecCode": "rds.mysql.volume.gpssd2.iops",
         "planList": [_plan("ONDEMAND", 6.5e-06, factor="iops_duration")]},
    ],
}}


def test_del_payload_salen_instancias_dedupeadas_y_volumenes_por_gb():
    instancias, volumenes = scr.parse_product_info(PAYLOAD)
    assert [(i["spec"], i["vcpus"], i["ram_gb"], i["hourly_price"]) for i in instancias] == [
        ("rds.mysql.n1.4xlarge.4.ha", 16, 64.0, 1.2),
        ("rds.pg.x1.xlarge.4", 4, 16.0, 0.45),
        ("rds.pg.n1.xlarge.3", 4, 12.0, 0.40),
    ]
    assert volumenes == [{"spec": "rds.mysql.volume.cloudssd.ha", "hourly_price": 0.00048}], \
        "throughput e IOPS de GPSSD2 se cobran por otra unidad: no son storage por GB"


def test_guardar_deja_el_catalogo_listo_para_el_resolver(tmp_path):
    """Lo que se guarda tiene que ser lo que `load_rds_flavors` lee y
    `rds_resolver` elige: el round-trip completo, sin red."""
    db = tmp_path / "cat.db"

    class Resp:
        def __init__(self, data): self._d = data
        def raise_for_status(self): pass
        def json(self): return self._d

    class Cliente:
        def __init__(self): self.llamadas = []
        def get(self, url, params=None, headers=None):
            self.llamadas.append((url, params))
            return Resp(PAYLOAD)

    cliente = Cliente()
    r = scr.scrape_region("la-south-2", db_path=db, client=cliente)
    assert r == {"region": "la-south-2", "instances": 3, "volumes": 1}
    (url, params), = cliente.llamadas
    assert url.endswith("/productInfo") and params["urlPath"] == "rds" and params["region"] == "la-south-2"

    flavors = [rds_resolver.parse_flavor(*f)
               for f in bss_catalog.load_rds_flavors(db_path=db, region="la-south-2")]
    eleccion = rds_resolver.resolve("la-south-2", "postgresql", 4, 12, flavors=flavors)
    assert eleccion.flavor.name == "rds.pg.n1.xlarge.3" and eleccion.flavor.hourly == 0.40
    prices = bss_catalog.load_prices(db_path=db, region="la-south-2")
    assert prices["rds.mysql.volume.cloudssd.ha"] == (0.00048, "USD")
    # ECS no ve las bases como servidores.
    assert bss_catalog.load_flavors(db_path=db, region="la-south-2") == []


def test_una_region_sin_specs_es_error_no_catalogo_vacio(tmp_path):
    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"product": {}}

    class Cliente:
        def get(self, *a, **kw): return Resp()

    import pytest
    with pytest.raises(ValueError, match="no devolvió specs"):
        scr.scrape_region("xx-nada-1", db_path=tmp_path / "cat.db", client=Cliente())
