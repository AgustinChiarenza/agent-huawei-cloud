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
    """Una región sin precios devuelve dict vacío, no error."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    try:
        save_catalog(_sample_catalog(), path)
        prices = load_prices(path, "us-east-1")
        assert prices == {}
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
        assert stats["prices"] == 2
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
        assert n == 2  # no se duplicó
    finally:
        os.unlink(path)
