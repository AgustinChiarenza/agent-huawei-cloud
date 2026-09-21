"""Elección del flavor de RDS por motor + vCPU/RAM.

El cotizador de bills recibía `kind=rds` con vcpus/ram_gb y no tenía con qué
resolverlos: el modelo adivinaba un código o la línea quedaba sin precio y
sin explicación. Estos tests fijan el criterio: el más barato que cumpla,
Standard por defecto, HA cuando el bill dice Multi-AZ, y un motivo legible
cuando no hay catálogo para ese motor.
"""
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

from app import bss_catalog, rds_resolver
from app.cloud_bill import BillItem, build_quote_lines

# Un recorte real del catálogo de la-south-2 (planilla oficial de SQL Server).
_CATALOGO = [
    ("rds.mssql.spec.n1.se.xlarge.4", 4, 16.0, 0.9),
    ("rds.mssql.spec.x1.se.xlarge.4", 4, 16.0, 1.136),
    ("rds.mssql.spec.n1.se.xlarge.4.ha", 4, 16.0, 1.8),
    ("rds.mssql.spec.x1.se.xlarge.4.ha", 4, 16.0, 2.272),
    ("rds.mssql.byol.x1.se.xlarge.4", 4, 16.0, 0.618),
    ("rds.mssql.spec.x1.ee.xlarge.4", 4, 16.0, 3.1),
    ("rds.mssql.spec.x1.web.xlarge.4", 4, 16.0, 0.7),
    ("rds.mssql.spec.x1.se.2xlarge.4", 8, 32.0, 2.475),
    ("rds.mssql.spec.x1.se.xlarge.4.rr", 4, 16.0, 1.0),   # read replica: nunca
    ("rds.mssql.spec.x1.se.large.4", 2, 8.0, None),       # sin precio en la planilla
]
FLAVORS = [rds_resolver.parse_flavor(*f) for f in _CATALOGO]


def _resolve(**kw):
    kw.setdefault("region", "la-south-2")
    kw.setdefault("flavors", FLAVORS)
    return rds_resolver.resolve(**kw)


def test_parse_desarma_el_codigo_de_la_planilla():
    f = rds_resolver.parse_flavor("rds.mssql.byol.x1.ee.2xlarge.8.ha", 8, 64.0, 3.4)
    assert (f.engine, f.license, f.tier, f.edition) == ("mssql", "byol", "x1", "ee")
    assert (f.vcpus, f.ram_gb, f.ha, f.replica, f.hourly) == (8, 64.0, True, False, 3.4)
    assert rds_resolver.parse_flavor("rds.mssql.spec.x1.se.xlarge.4.rr", 4, 16.0, 1).replica
    assert rds_resolver.parse_flavor("rds.storage.ssd.ha", 0, 0.0, 0.001) is None, \
        "el storage no es un flavor"


def test_parse_reconoce_las_gramaticas_de_la_calculadora():
    """MySQL/PG no tienen licencia ni edición; SQL Server en la calculadora
    lleva la edición antes de la familia y a veces la versión. Los segmentos
    se reconocen por su forma, no por su posición."""
    f = rds_resolver.parse_flavor("rds.mysql.n1.4xlarge.4.ha", 16, 64.0, 1.2)
    assert (f.engine, f.license, f.tier, f.edition, f.ha, f.version) == ("mysql", "spec", "n1", "", True, "")
    f = rds_resolver.parse_flavor("rds.pg.x1.2xlarge.4.rr", 8, 32.0, 1.0)
    assert (f.engine, f.tier, f.replica) == ("pg", "x1", True)
    f = rds_resolver.parse_flavor("rds.mssql.se.c3.xlarge.4", 4, 16.0, 1.136)
    assert (f.license, f.edition, f.tier, f.ha) == ("spec", "se", "c3", False)
    f = rds_resolver.parse_flavor("rds.mssql.2014.se.c3.xlarge.4.ha", 4, 16.0, 2.272)
    assert (f.version, f.edition, f.tier, f.ha) == ("2014", "se", "c3", True)
    assert rds_resolver.parse_flavor("rds.mysql.volume.cloudssd.ha", 0, 0.0, 0.0005) is None
    assert rds_resolver.parse_flavor("rds.volume.ultrahigh", 0, 0.0, 0.0002) is None


def test_mysql_y_postgres_se_resuelven_con_el_catalogo_de_la_calculadora():
    flavors = [rds_resolver.parse_flavor(*f) for f in [
        ("rds.mysql.n1.xlarge.4", 4, 16.0, 0.30),
        ("rds.mysql.x1.xlarge.4", 4, 16.0, 0.45),
        ("rds.mysql.c6.xlarge.4", 4, 16.0, 0.30),      # mismo precio que n1
        ("rds.mysql.n1.xlarge.4.ha", 4, 16.0, 0.60),
        ("rds.pg.n1.xlarge.4", 4, 16.0, 0.35),
        ("rds.mssql.se.c3.xlarge.4", 4, 16.0, 1.136),
    ]]
    r = rds_resolver.resolve("la-south-2", "mysql", 4, 16, flavors=flavors)
    # A igual precio gana el nombre más chico (c6 < n1): la elección es estable.
    assert r.flavor.name == "rds.mysql.c6.xlarge.4"
    assert r.notas == ["familia c6; dedicado rds.mysql.x1.xlarge.4 sale 0.450 USD/h"], \
        "MySQL no tiene edición: nada de 'se cotizó Standard'"
    assert rds_resolver.resolve("la-south-2", "mysql", 4, 16, ha=True, flavors=flavors).flavor.name \
        == "rds.mysql.n1.xlarge.4.ha"
    assert rds_resolver.resolve("la-south-2", "postgres", 4, 16, flavors=flavors).flavor.name \
        == "rds.pg.n1.xlarge.4"
    # Con la calculadora, SQL Server también resuelve sin planilla.
    assert rds_resolver.resolve("la-south-2", "sqlserver", 4, 16, flavors=flavors).flavor.name \
        == "rds.mssql.se.c3.xlarge.4"


def test_a_igual_precio_se_prefiere_el_codigo_sin_version_fijada():
    flavors = [rds_resolver.parse_flavor(*f) for f in [
        ("rds.mssql.2014.se.c3.xlarge.4", 4, 16.0, 1.136),
        ("rds.mssql.se.c3.xlarge.4", 4, 16.0, 1.136),
        ("rds.mssql.2008.se.c3.xlarge.4", 4, 16.0, 1.136),
    ]]
    r = rds_resolver.resolve("la-south-2", "sqlserver", 4, 16, flavors=flavors)
    assert r.flavor.name == "rds.mssql.se.c3.xlarge.4"


def test_el_storage_por_defecto_es_por_motor():
    assert rds_resolver.storage_spec("mysql", False) == "rds.mysql.volume.cloudssd"
    assert rds_resolver.storage_spec("postgresql", True) == "rds.pg.volume.cloudssd.ha"
    assert rds_resolver.storage_spec("sqlserver", True) == "rds.storage.ssd.ha"
    assert rds_resolver.storage_spec(None, False) == "rds.storage.ssd"


def test_elige_el_mas_barato_que_cumple_y_lo_explica():
    """4 vCPU / 16 GB Standard sin HA: el n1 (uso general) es más barato que el
    x1 (dedicado) con el mismo vCPU/RAM; se elige y la nota dice cuánto sale
    el dedicado, por si el lector lo quiere."""
    r = _resolve(engine="sqlserver", vcpus=4, ram_gb=16)
    assert r.flavor.name == "rds.mssql.spec.n1.se.xlarge.4"
    assert any("edición no indicada" in n for n in r.notas)
    assert any("dedicado rds.mssql.spec.x1.se.xlarge.4 sale 1.136" in n for n in r.notas)


def test_ha_edicion_y_licencia_cambian_el_flavor():
    assert _resolve(engine="sqlserver", vcpus=4, ram_gb=16, ha=True).flavor.name \
        == "rds.mssql.spec.n1.se.xlarge.4.ha"
    assert _resolve(engine="sql server", vcpus=4, ram_gb=16, edition="enterprise").flavor.name \
        == "rds.mssql.spec.x1.ee.xlarge.4"
    assert _resolve(engine="mssql", vcpus=4, ram_gb=16, edition="web").flavor.name \
        == "rds.mssql.spec.x1.web.xlarge.4"
    r = _resolve(engine="sqlserver", vcpus=4, ram_gb=16, license="byol")
    assert r.flavor.name == "rds.mssql.byol.x1.se.xlarge.4"
    # Una edición inventada cae a Standard y lo dice, no revienta.
    r = _resolve(engine="sqlserver", vcpus=4, ram_gb=16, edition="datacenter")
    assert r.flavor.edition == "se" and any("'datacenter' no reconocida" in n for n in r.notas)


def test_sube_al_flavor_siguiente_cuando_no_hay_exacto_y_lo_anota():
    r = _resolve(engine="sqlserver", vcpus=6, ram_gb=20)
    assert r.flavor.name == "rds.mssql.spec.x1.se.2xlarge.4"
    assert any("6 vCPU / 20 GB → 8 vCPU / 32 GB" in n for n in r.notas)


def test_sin_precio_va_ultimo_y_la_replica_nunca():
    """`large.4` no tiene precio en la planilla: aunque cumple 2 vCPU / 8 GB,
    se prefiere el siguiente con cifra. La read replica no es una instancia
    primaria y no entra nunca."""
    r = _resolve(engine="sqlserver", vcpus=2, ram_gb=8)
    assert r.flavor.name == "rds.mssql.spec.n1.se.xlarge.4"
    assert r.flavor.hourly == 0.9


def test_sin_catalogo_para_el_motor_lo_dice_en_vez_de_dejar_sin_precio():
    r = _resolve(engine="postgresql", vcpus=4, ram_gb=16)
    assert r.flavor is None
    assert r.motivo == "sin precios de RDS for PostgreSQL en el catálogo de la-south-2 (hay: SQL Server)"
    r = _resolve(engine="oracle", vcpus=4, ram_gb=16)
    assert r.flavor is None and "no reconocido" in r.motivo
    r = _resolve(engine="sqlserver", vcpus=None, ram_gb=16)
    assert r.flavor is None and "faltan vcpus" in r.motivo
    r = _resolve(engine="sqlserver", vcpus=64, ram_gb=512)
    assert r.flavor is None and "máximo del catálogo: 8 vCPU / 32 GB" in r.motivo


def test_si_el_tamano_existe_con_otra_licencia_o_edicion_lo_sugiere():
    """Dublín tiene SQL Server sólo BYOL: "ningún flavor cumple 4 vCPU" era
    falso. El motivo dice qué combinaciones sí hay para ese tamaño."""
    flavors = [rds_resolver.parse_flavor(*f) for f in [
        ("rds.mssql.byol.x1.se.xlarge.4", 4, 16.0, 0.618),
        ("rds.mssql.ee.c3.xlarge.4", 4, 16.0, 3.1),
    ]]
    r = rds_resolver.resolve("eu-west-101", "sqlserver", 4, 16, flavors=flavors)
    assert r.flavor is None
    assert r.motivo == ("RDS SQL Server Standard con licencia incluida no está en eu-west-101; "
                        "para 4 vCPU / 16 GB hay: Standard BYOL, Enterprise (pasá edition/license)")
    assert rds_resolver.resolve("eu-west-101", "sqlserver", 4, 16, license="byol",
                                flavors=flavors).flavor.name == "rds.mssql.byol.x1.se.xlarge.4"


def test_el_motor_se_infiere_del_label_del_bill():
    assert rds_resolver.motor_desde_texto("RDS PostgreSQL Multi-AZ db.m5.large") == "pg"
    assert rds_resolver.motor_desde_texto("Amazon RDS for SQL Server SE") == "mssql"
    assert rds_resolver.motor_desde_texto("RDS db.r5.large") is None


# --- cloud_bill: de BillItem a línea -----------------------------------------


def test_un_item_rds_del_bill_sale_con_flavor_ha_y_storage_ha(monkeypatch):
    """"RDS SQL Server Multi-AZ, 4 vCPU / 16 GB, 200 GB" del bill de AWS: la
    instancia se resuelve a un flavor `.ha` y el storage también, sin que el
    modelo tenga que saber ningún código."""
    monkeypatch.setattr(rds_resolver, "catalogo", lambda region: FLAVORS)
    items = [
        BillItem(kind="rds", label="RDS SQL Server Multi-AZ", engine="sqlserver",
                 vcpus=4, ram_gb=16, ha=True, source_cost=1500.0),
        BillItem(kind="rds_storage", label="RDS storage", size=200, ha=True, source_cost=50.0),
    ]
    cotizables, passthrough, not_covered = build_quote_lines(items, "la-south-2")
    assert not passthrough and not not_covered
    rds, storage = cotizables
    assert rds.spec == "rds.mssql.spec.n1.se.xlarge.4.ha"
    assert storage.spec == "rds.storage.ssd.ha" and storage.size == 200


def test_el_storage_de_mysql_sale_con_el_volumen_de_mysql(monkeypatch):
    """Sin motor, el storage salía con el volumen de SQL Server, que cuesta el
    doble por GB que el de MySQL/PG."""
    monkeypatch.setattr(rds_resolver, "catalogo", lambda region: FLAVORS)
    items = [BillItem(kind="rds_storage", label="RDS storage", engine="mysql", size=100, source_cost=10.0),
             BillItem(kind="rds_storage", label="RDS PostgreSQL Multi-AZ storage", size=100, source_cost=10.0)]
    (mysql, pg), _, _ = build_quote_lines(items, "la-south-2")
    assert mysql.spec == "rds.mysql.volume.cloudssd"
    assert pg.spec == "rds.pg.volume.cloudssd.ha"


def test_multi_az_en_el_label_alcanza_para_ha(monkeypatch):
    monkeypatch.setattr(rds_resolver, "catalogo", lambda region: FLAVORS)
    items = [BillItem(kind="rds", label="Amazon RDS for SQL Server Multi-AZ",
                      vcpus=4, ram_gb=16, source_cost=1500.0)]
    (rds,), _, _ = build_quote_lines(items, "la-south-2")
    assert rds.spec == "rds.mssql.spec.n1.se.xlarge.4.ha"


def test_un_codigo_de_catalogo_explicito_se_respeta(monkeypatch):
    monkeypatch.setattr(rds_resolver, "catalogo", lambda region: FLAVORS)
    items = [BillItem(kind="rds", label="RDS", spec="rds.mssql.spec.x1.ee.xlarge.4",
                      engine="sqlserver", vcpus=1, ram_gb=1, source_cost=1.0)]
    (rds,), _, _ = build_quote_lines(items, "la-south-2")
    assert rds.spec == "rds.mssql.spec.x1.ee.xlarge.4"


def test_sin_flavor_la_linea_queda_sin_precio_con_el_motivo_en_la_nota(monkeypatch):
    """PostgreSQL no tiene catálogo: la línea sigue en cotizables (para que la
    reconciliación la cuente) pero con un spec que no ratea y el motivo
    escrito, en vez de un "sin precio" mudo."""
    monkeypatch.setattr(rds_resolver, "catalogo", lambda region: FLAVORS)
    items = [BillItem(kind="rds", label="RDS PostgreSQL", vcpus=4, ram_gb=16,
                      note="prod", source_cost=900.0)]
    (rds,), _, _ = build_quote_lines(items, "la-south-2")
    assert rds.spec == "rds" and rds.amount is None
    assert rds.note == "prod · sin precios de RDS for PostgreSQL en el catálogo de la-south-2 (hay: SQL Server)"


# --- catálogo local ------------------------------------------------------------


def test_load_rds_flavors_trae_vcpu_ram_y_precio(tmp_path):
    """`load_flavors` excluye perf_type='rds' a propósito (el resolver de ECS
    no tiene que ver una base como servidor); éste es el camino del resolver
    de RDS y trae el precio, que es lo que decide."""
    db = tmp_path / "cat.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(bss_catalog._SCHEMA)
    conn.execute("INSERT INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
                 ("rds.mssql.spec.n1.se.xlarge.4", "la-south-2", 4, 16.0, "rds", "x86_64"))
    conn.execute("INSERT INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
                 ("rds.mssql.spec.x1.se.large.4", "la-south-2", 2, 8.0, "rds", "x86_64"))
    conn.execute("INSERT INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
                 ("s6.large.2", "la-south-2", 2, 4.0, "s6", "x86_64"))
    conn.execute("INSERT INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 ("rds.mssql.spec.n1.se.xlarge.4", "la-south-2", 0.9, "USD", "on_demand",
                  "hws.service.type.rds", "hws.resource.type.rds.instance", "2026-09-21"))
    conn.commit()
    conn.close()

    rows = sorted(bss_catalog.load_rds_flavors(db_path=db, region="la-south-2"))
    assert rows == [("rds.mssql.spec.n1.se.xlarge.4", 4, 16.0, 0.9),
                    ("rds.mssql.spec.x1.se.large.4", 2, 8.0, None)]
    assert bss_catalog.load_rds_flavors(db_path=db, region="sa-brazil-1") == []
    assert all(f.name.startswith("s6") for f in bss_catalog.load_flavors(db_path=db, region="la-south-2"))


# --- la tool del chat pasa los campos nuevos ----------------------------------


async def test_cotizar_factura_le_pasa_motor_ha_edicion_y_licencia_al_cotizador(monkeypatch):
    """Los campos del schema tienen que llegar al BillItem: si el plumbing los
    pierde, el modelo manda ha=true y la cotización sale sin standby igual."""
    from app import cloud_bill
    from app.agent import local_tools

    visto = {}

    def falso_quote_items(items, region, *a, **kw):
        visto["items"] = items
        raise cloud_bill.QuoteError("corto acá: sólo importa qué llegó")

    monkeypatch.setattr(cloud_bill, "quote_items", falso_quote_items)
    r = await local_tools.ejecutar("cotizar_factura", {
        "region": "la-south-2",
        "items": [{"kind": "rds", "label": "RDS SQL Server EE Multi-AZ", "engine": "sqlserver",
                   "edition": "enterprise", "ha": True, "license": "byol",
                   "vcpus": 8, "ram_gb": 32, "source_cost": 3000.0}],
    })
    assert r == {"ok": False, "error": "corto acá: sólo importa qué llegó"}
    (it,) = visto["items"]
    assert (it.engine, it.edition, it.ha, it.license) == ("sqlserver", "enterprise", True, "byol")
    assert (it.vcpus, it.ram_gb) == (8, 32.0)
