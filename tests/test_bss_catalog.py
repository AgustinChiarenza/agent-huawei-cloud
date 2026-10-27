"""Tests del scraper de catálogo de BSS + ECS.

Verifica que el schema de SQLite se crea bien, que save/load es roundtrip,
y que catalog_available distingue entre DB con y sin datos.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

from app.bss_catalog import (
    catalog_available,
    catalog_stats,
    load_flavors,
    load_prices,
    load_resource_types,
    save_catalog,
)


def _sample_catalog():
    """Catálogo mínimo para tests."""
    return {
        "region": "la-south-2",
        "scraped_at": "2026-09-11T00:00:00+00:00",
        "services": [
            {"service_type_code": "hws.service.type.ec2", "service_type_name": "ECS"},
            {"service_type_code": "hws.service.type.ebs", "service_type_name": "EVS"},
        ],
        "resource_types": [
            {"service_type_code": "hws.service.type.ec2",
             "resource_type_code": "hws.resource.type.vm", "resource_type_name": "VM"},
            {"service_type_code": "hws.service.type.ebs",
             "resource_type_code": "hws.resource.type.volume", "resource_type_name": "Volume"},
        ],
        "specs": [
            {"service_type_code": "hws.service.type.ec2",
             "resource_type_code": "hws.resource.type.vm",
             "resource_spec": "s6.large.2.linux", "resource_spec_name": "s6.large.2",
             "region": "la-south-2", "charge_mode": "onDemand"},
            {"service_type_code": "hws.service.type.ebs",
             "resource_type_code": "hws.resource.type.volume",
             "resource_spec": "GPSSD", "resource_spec_name": "General Purpose SSD",
             "region": "la-south-2", "charge_mode": "onDemand"},
        ],
        "prices": [
            {"resource_spec": "s6.large.2.linux", "service_type_code": "hws.service.type.ec2",
             "resource_type_code": "hws.resource.type.vm",
             "region": "la-south-2", "hourly_price": 0.054, "currency": "USD",
             "billing_mode": "on_demand"},
            {"resource_spec": "GPSSD", "service_type_code": "hws.service.type.ebs",
             "resource_type_code": "hws.resource.type.volume",
             "region": "la-south-2", "hourly_price": 0.0001, "currency": "USD",
             "billing_mode": "on_demand"},
            # Los dos RDS están para que se vea el caso que rompía: misma
            # familia, resource_type distinto según el spec.
            {"resource_spec": "rds.mysql.n1.large.2.ha",
             "service_type_code": "hws.service.type.rds",
             "resource_type_code": "hws.resource.type.rds.vm",
             "region": "la-south-2", "hourly_price": 0.21, "currency": "USD",
             "billing_mode": "on_demand"},
            {"resource_spec": "rds.mssql.spec.n1.web.large.2",
             "service_type_code": "hws.service.type.rds",
             "resource_type_code": "hws.resource.type.rds.instance",
             "region": "la-south-2", "hourly_price": 0.34, "currency": "USD",
             "billing_mode": "on_demand"},
        ],
        "flavors": [
            {"flavor_name": "s6.large.2", "region": "la-south-2",
             "vcpus": 2, "ram_gb": 4.0, "perf_type": "normal", "arch": "x86_64"},
            {"flavor_name": "t7.large.2", "region": "la-south-2",
             "vcpus": 2, "ram_gb": 4.0, "perf_type": "entry_smb", "arch": "x86_64"},
        ],
    }


def test_save_crea_las_5_tablas():
    """El schema del SQLite tiene las 5 tablas esperadas."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        import sqlite3
        conn = sqlite3.connect(path)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        conn.close()
        assert tables == {"services", "resource_types", "specs", "prices", "flavors"}
    finally:
        os.unlink(path)


def test_save_load_prices_roundtrip():
    """Guardar precios y leerlos de vuelta da lo mismo."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        prices = load_prices(path, "la-south-2")
        assert "s6.large.2.linux" in prices
        assert prices["s6.large.2.linux"] == (0.054, "USD")
        assert prices["GPSSD"] == (0.0001, "USD")
    finally:
        os.unlink(path)


def test_load_prices_region_vacia():
    """Una región sin precios en la DB no da error ni trae los specs de otra
    región. Sí trae _KNOWN_PRICES: desde c9afbd6 load_prices los merguea
    siempre, porque son precios de la calculadora pública, no de la región."""
    from app.bss_catalog import _KNOWN_PRICES

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        prices = load_prices(path, "us-east-1")
        assert "s6.large.2.linux" not in prices and "GPSSD" not in prices
        assert set(prices) == {kp["resource_spec"] for kp in _KNOWN_PRICES}
    finally:
        os.unlink(path)


def test_load_flavors_roundtrip():
    """Guardar flavors y leerlos de vuelta da FlavorSpec con los datos correctos."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        flavors = load_flavors(path, "la-south-2")
        assert len(flavors) == 2
        # FlavorSpec tiene name, vcpus, ram_gb, perf_type, arch
        s6 = next(f for f in flavors if f.name == "s6.large.2")
        assert s6.vcpus == 2
        assert s6.ram_gb == 4.0
        assert s6.perf_type == "normal"
        assert s6.arch == "x86_64"
        t7 = next(f for f in flavors if f.name == "t7.large.2")
        assert t7.perf_type == "entry_smb"
    finally:
        os.unlink(path)


def test_catalog_available_true_con_datos():
    """Con flavors y precios en la DB, catalog_available es True."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        assert catalog_available(path, "la-south-2") is True
    finally:
        os.unlink(path)


def test_catalog_available_false_sin_datos():
    """Sin DB o sin datos para la región, catalog_available es False."""
    # Sin archivo
    assert catalog_available("/tmp/no-existe.db", "la-south-2") is False

    # Con DB pero región sin datos
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        assert catalog_available(path, "us-east-1") is False
    finally:
        os.unlink(path)


def test_catalog_stats():
    """catalog_stats devuelve conteos correctos."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        stats = catalog_stats(path)
        assert stats["exists"] is True
        assert stats["services"] == 2
        assert stats["resource_types"] == 2
        assert stats["specs"] == 2
        assert stats["prices"] == len(_sample_catalog()["prices"])
        assert stats["flavors"] == 2
        assert "la-south-2" in stats["regions"]
    finally:
        os.unlink(path)


def test_save_no_duplica_reemplaza():
    """Guardar dos veces el mismo catálogo no duplica — reemplaza."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        cat = _sample_catalog()
        save_catalog(cat, path)
        save_catalog(cat, path)  # segunda vez
        import sqlite3
        conn = sqlite3.connect(path)
        n = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        conn.close()
        assert n == len(_sample_catalog()["prices"])  # no se duplicó
    finally:
        os.unlink(path)


# --- OBS prices (BSS no las ratea, se cargan directo) -----------------------


def test_known_prices_tiene_obs_storage_y_egress():
    """_KNOWN_PRICES tiene los dos productos de OBS: storage y egress.

    BSS no devuelve specs rateables para OBS en la-south-2. Sin estos precios
    el cotizador deja OBS como passthrough y el storage de S3 nunca se cotiza.
    """
    from app.bss_catalog import _KNOWN_PRICES

    specs = {p["resource_spec"] for p in _KNOWN_PRICES}
    assert "STANDARD" in specs  # storage
    assert "internet" in specs  # egress

    storage = next(p for p in _KNOWN_PRICES if p["resource_spec"] == "STANDARD")
    assert storage["service_type_code"] == "hws.service.type.obs"
    assert storage["resource_type_code"] == "hws.resource.type.bucket"
    # $0.02/GB/mes (confirmado por el usuario, 3262844) → hourly = 0.02/730
    assert abs(storage["hourly_price"] - 0.02 / 730) < 1e-10

    egress = next(p for p in _KNOWN_PRICES if p["resource_spec"] == "internet")
    assert egress["resource_type_code"] == "hws.resource.type.bandwidth"
    # $0.05/GB → hourly = 0.05/730
    assert abs(egress["hourly_price"] - 0.05 / 730) < 1e-10


def test_obs_prices_se_cargan_al_guardar_catalogo():
    """Cuando el catálogo incluye precios de OBS, load_prices los encuentra.

    scrape_region agrega _KNOWN_PRICES a la lista de prices antes de devolver.
    Este test verifica que el roundtrip save→load funciona para OBS.
    """
    from app.bss_catalog import _KNOWN_PRICES

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        cat = _sample_catalog()
        # Simular lo que hace scrape_region: agregar _KNOWN_PRICES.
        for kp in _KNOWN_PRICES:
            cat["prices"].append({**kp, "region": "la-south-2"})
        save_catalog(cat, path)

        prices = load_prices(path, "la-south-2")
        assert "STANDARD" in prices
        assert abs(prices["STANDARD"][0] - 0.02 / 730) < 1e-10
        assert "internet" in prices
        assert abs(prices["internet"][0] - 0.05 / 730) < 1e-10
    finally:
        os.unlink(path)


def test_rate_catalog_db_windows_falla_a_linux(tmp_path, monkeypatch):
    """Un flavor .windows se pricea desde el catálogo aunque la DB sólo tenga .linux.

    El catálogo se scrapea con sufijo .linux (compute only). Windows es el mismo
    compute + una licencia separada, así que el precio horario es el mismo.
    Sin este fallback, las ECS Windows caen a passthrough aunque el flavor exista.
    """
    import app.bss_catalog as bc
    from app.quote_pricing import QuoteLine, _rate_from_catalog_db

    db = tmp_path / "test.db"
    cat = _sample_catalog()
    save_catalog(cat, str(db))
    monkeypatch.setattr(bc, "_DEFAULT_DB", db)

    # La DB tiene s6.large.2.linux pero no s6.large.2.windows.
    ln_win = QuoteLine(kind="ecs", spec="s6.large.2.windows",
                       region="la-south-2", qty=1)
    rest = _rate_from_catalog_db([ln_win], "la-south-2")
    assert len(rest) == 0  # se priceó, no quedó como restante
    assert ln_win.amount is not None
    assert ln_win.source == "catalog_db"


def test_una_cotizacion_rateada_desde_el_catalogo_local_no_se_rotula_bss(tmp_path, monkeypatch):
    """`_rate_from_catalog_db` ratea sin llamar a BSS y `rate_on_demand` devolvía
    ok=True, así que `price_package` dejaba `source="bss"`: el Excel y la UI
    decían "BSS rating (account price, contract discount applied)" para una
    cotización que no pasó por BSS. En la DB viva pasaba en 3 de 9."""
    import app.bss_catalog as bc
    from app import quote_export
    from app.quote_pricing import QuoteLine, price_package

    db = tmp_path / "test.db"
    save_catalog(_sample_catalog(), str(db))
    monkeypatch.setattr(bc, "_DEFAULT_DB", db)

    lns = [QuoteLine(kind="ecs", spec="s6.large.2.linux", region="la-south-2", qty=1, label="ECS"),
           QuoteLine(kind="evs", spec="GPSSD", region="la-south-2", qty=1, size=40, label="EVS")]
    r = price_package(lns, region="la-south-2", allow_bss=True)
    assert all(ln.source == "catalog_db" for ln in r.lines)
    assert r.source == "catalog_db"
    assert "catalog_db" in quote_export._SOURCE_LABEL  # el pie del Excel lo sabe rotular


# --- resource_type por spec -------------------------------------------------


def test_el_resource_type_sale_del_spec_y_no_de_la_familia(tmp_path):
    """`PRODUCTS["rds"]` declaraba `hws.resource.type.rds`, que no existe en BSS.
    Los reales son dos y dependen del spec: `rds.mysql.*` va por `.rds.vm` y
    `rds.mssql.spec.*` por `.rds.instance`. Con un solo resource_type por
    familia, una de las dos siempre volvía 400 "Can not find product" y se
    quedaba sin precio."""
    db = tmp_path / "test.db"
    save_catalog(_sample_catalog(), str(db))
    tipos = load_resource_types(str(db), region="la-south-2")
    assert tipos["rds.mysql.n1.large.2.ha"] == "hws.resource.type.rds.vm"
    assert tipos["rds.mssql.spec.n1.web.large.2"] == "hws.resource.type.rds.instance"


def test_los_specs_conocidos_sin_db_igual_traen_su_resource_type(tmp_path):
    """Los servicios que BSS no ratea viven sólo en `_KNOWN_PRICES`. Si el mapa
    no los mergeara, quedarían sin resource_type justo cuando sí hay
    credenciales y se intenta ratear en vivo."""
    tipos = load_resource_types(str(tmp_path / "no-existe.db"), region="la-south-2")
    assert tipos  # no vuelve vacío por no haber DB
    assert tipos["waf.cloud.professional"] == "hws.resource.type.waf"


def test_un_spec_que_el_catalogo_no_conoce_no_inventa_resource_type(tmp_path):
    """Tiene que devolver None para que el caller caiga al default de PRODUCTS,
    en vez de que el llamador reciba algo que parezca válido."""
    db = tmp_path / "test.db"
    save_catalog(_sample_catalog(), str(db))
    tipos = load_resource_types(str(db), region="la-south-2")
    assert tipos.get("spec.que.no.existe") is None


def test_los_cuatro_tiers_del_nat_tienen_precio():
    """El catálogo tenía sólo `natgateway_small`, así que un NAT mediano o
    grande no se podía cotizar. Los precios salen de la calculadora dividido
    24, porque el NAT público publica el precio por día."""
    from app.bss_catalog import _KNOWN_PRICES

    nat = {p["resource_spec"]: p["hourly_price"] for p in _KNOWN_PRICES
           if p["resource_type_code"] == "hws.resource.type.natgateway"}
    assert set(nat) == {"natgateway_small", "natgateway_middle",
                        "natgateway_large", "natgateway_xlarge"}
    # 2.438/24 es exactamente lo que BSS ratea para small: la conversión está
    # verificada contra el rating real, no estimada.
    assert nat["natgateway_small"] == 2.438 / 24
    # Y los tamaños tienen que quedar ordenados: un middle más caro que un
    # large sería un número mal copiado.
    assert (nat["natgateway_small"] < nat["natgateway_middle"]
            < nat["natgateway_large"] < nat["natgateway_xlarge"])


def test_los_tiers_del_nat_estan_en_specs_y_en_precios():
    """Un spec con precio pero sin entrada en `_KNOWN_SPECS` no lo encuentra el
    resolver; al revés, queda sin ratear."""
    from app.bss_catalog import _KNOWN_PRICES, _KNOWN_SPECS

    specs = {s["resource_spec"] for s in _KNOWN_SPECS
             if s["resource_type_code"] == "hws.resource.type.natgateway"}
    precios = {p["resource_spec"] for p in _KNOWN_PRICES
               if p["resource_type_code"] == "hws.resource.type.natgateway"}
    assert specs == precios
