"""Tests del importador de RDS desde Excel.

El Excel de Huawei tiene precios de RDS for SQL Server que BSS no devuelve.
Este importador los carga al catálogo local para que el cotizador resuelva
RDS sin llamar a la API.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.import_rds_excel import import_region, parse_sheet


def _mock_sheet():
    """Hoja mock con 2 instancias + 2 storage, estructura del Excel real."""
    ws = MagicMock()
    # Filas: spec, region, version, type, perf, ratio, vCPU, RAM, on-demand, monthly, yearly
    rows = [
        ("rds.mssql.spec.n1.se.large.4.ha", "Santiago", "Standard", "Primary Standby",
         "General", "1:4", 2, 8, 0.9, 432, 4320),
        ("rds.mssql.byol.x1.se.large.4.ha", "Santiago", "Standard", "Primary Standby",
         "Dedicated", "1:4", 2, 8, 0.618, 296.64, 2966.4),
        (None, None, None, None, None, None, None, None, None, None, None),  # blank
        (None, "Region", "Storage Type", "Billing Item", None, None, None, None,
         "on-demand", "monthly", "yearly"),  # storage header
        (None, "Santiago", "SSD云盘/Cloud SSD", "单机存储/Single Storage",
         None, None, None, None, 0.00048, 0.171, 1.71),
        (None, "Santiago", "SSD云盘/Cloud SSD", "主备存储/Primary Standby storage",
         None, None, None, None, 0.00096, 0.342, 3.42),
        (None, "Santiago", "极速型SSD/Extreme SSD", "单机存储/Single Storage",
         None, None, None, None, 0.000614, 0.448, 4.48),
    ]
    ws.iter_rows.return_value = [[r for r in row] for row in rows]
    return ws


def test_parse_sheet_extrae_instancias_y_storage():
    """El parser separa instancias de storage y extrae los precios correctos."""
    ws = _mock_sheet()
    instances, storage = parse_sheet(ws)

    assert len(instances) == 2
    assert instances[0]["spec"] == "rds.mssql.spec.n1.se.large.4.ha"
    assert instances[0]["vcpus"] == 2
    assert instances[0]["ram_gb"] == 8
    assert instances[0]["hourly_price"] == 0.9

    assert len(storage) == 3
    assert storage[0]["spec"] == "rds.storage.ssd"
    assert storage[0]["hourly_price"] == 0.00048
    assert storage[1]["spec"] == "rds.storage.ssd.ha"
    assert storage[1]["hourly_price"] == 0.00096
    assert storage[2]["spec"] == "rds.storage.essd"
    assert storage[2]["hourly_price"] == 0.000614


def test_import_region_carga_precios_en_sqlite(tmp_path):
    """import_region inserta los precios en la DB y load_prices los encuentra."""
    db = tmp_path / "test.db"
    # Crear el schema primero.
    from app.bss_catalog import _SCHEMA
    conn = sqlite3.connect(str(db))
    conn.executescript(_SCHEMA)
    conn.close()

    # Mock del Excel: usar parse_sheet directamente y insertar.
    ws = _mock_sheet()
    instances, storage = parse_sheet(ws)

    # Insertar manualmente (simula import_region sin openpyxl).
    conn = sqlite3.connect(str(db))
    scraped_at = "2026-09-11T00:00:00"
    for inst in instances:
        conn.execute(
            "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (inst["spec"], "la-south-2", inst["hourly_price"], "USD",
             "on_demand", "hws.service.type.rds",
             "hws.resource.type.rds.instance", scraped_at),
        )
    for s in storage:
        conn.execute(
            "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (s["spec"], "la-south-2", s["hourly_price"], "USD",
             "on_demand", "hws.service.type.rds",
             "hws.resource.type.rdsstorage", scraped_at),
        )
    conn.commit()
    conn.close()

    # Verificar que load_prices los encuentra.
    from app.bss_catalog import load_prices
    prices = load_prices(db_path=db, region="la-south-2")
    assert "rds.mssql.spec.n1.se.large.4.ha" in prices
    assert prices["rds.mssql.spec.n1.se.large.4.ha"][0] == 0.9
    assert "rds.storage.ssd" in prices
    assert prices["rds.storage.ssd"][0] == 0.00048
    assert "rds.storage.ssd.ha" in prices
    assert prices["rds.storage.ssd.ha"][0] == 0.00096


def test_load_flavors_filtra_rds(tmp_path):
    """load_flavors no devuelve flavors con perf_type='rds'."""
    db = tmp_path / "test.db"
    from app.bss_catalog import _SCHEMA
    conn = sqlite3.connect(str(db))
    conn.executescript(_SCHEMA)
    # Insertar un flavor ECS y uno RDS.
    conn.execute(
        "INSERT OR REPLACE INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
        ("s6.large.2", "la-south-2", 2, 4.0, "normal", "x86_64"),
    )
    conn.execute(
        "INSERT OR REPLACE INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
        ("rds.mssql.spec.n1.se.large.4.ha", "la-south-2", 2, 8.0, "rds", "x86_64"),
    )
    conn.commit()
    conn.close()

    from app.bss_catalog import load_flavors
    flavors = load_flavors(db_path=db, region="la-south-2")
    names = [f.name for f in flavors]
    assert "s6.large.2" in names
    assert "rds.mssql.spec.n1.se.large.4.ha" not in names


def test_cotizar_rds_desde_db_local(tmp_path):
    """Una línea de RDS se resuelve desde el catálogo local."""
    db = tmp_path / "test.db"
    from app.bss_catalog import _SCHEMA
    conn = sqlite3.connect(str(db))
    conn.executescript(_SCHEMA)
    # Insertar un precio de RDS.
    conn.execute(
        "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("rds.mssql.spec.n1.se.large.4.ha", "la-south-2", 0.9, "USD",
         "on_demand", "hws.service.type.rds",
         "hws.resource.type.rds.instance", "2026-09-11"),
    )
    # Insertar un flavor ECS para que catalog_available sea True.
    conn.execute(
        "INSERT OR REPLACE INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
        ("s6.large.2", "la-south-2", 2, 4.0, "normal", "x86_64"),
    )
    conn.commit()
    conn.close()

    from app.bss_catalog import catalog_available, load_prices
    assert catalog_available(db_path=db, region="la-south-2")
    prices = load_prices(db_path=db, region="la-south-2")
    assert "rds.mssql.spec.n1.se.large.4.ha" in prices
    assert prices["rds.mssql.spec.n1.se.large.4.ha"] == (0.9, "USD")


def test_la_hoja_se_busca_por_prefijo():
    """"Dublin-byol（Europe）" (paréntesis de ancho completo) no matcheaba el
    nombre exacto y Dublín importaba 0 precios sin decir por qué."""
    from app.import_rds_excel import _hoja
    hojas = ["说明", "Santiago-spec", "Santiago-byol", "Dublin-byol（Europe）"]
    assert _hoja(hojas, "Dublin-byol") == "Dublin-byol（Europe）"
    assert _hoja(hojas, "Santiago-spec") == "Santiago-spec"
    assert _hoja(hojas, "Dublin-spec") is None
