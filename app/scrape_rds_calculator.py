"""Carga los flavors y precios de RDS (MySQL, PostgreSQL, SQL Server) desde la
calculadora pública de Huawei al catálogo local.

BSS Intl no ratea RDS en la-south-2 ("The billing item does not exist") y la
planilla oficial sólo cubre SQL Server. La calculadora pública —GET sin
auth, la misma que ya usamos para WAF, DCS, etc.— trae RDS entero por región:
cada spec con motor, vCPU/RAM y precio on-demand por hora, y los volúmenes
por motor. Con esto el resolver de RDS (`rds_resolver.py`) puede elegir un
flavor de MySQL o PostgreSQL igual que hoy elige uno de SQL Server.

Uso:
    python -m app.scrape_rds_calculator --region la-south-2
    python -m app.scrape_rds_calculator --region la-south-2 --region sa-brazil-1
    python -m app.scrape_rds_calculator --all   # las regiones de import_rds_excel.REGION_MAP

Convive con `import_rds_excel.py`: los códigos de la planilla
(`rds.mssql.spec.n1…`) y los de la calculadora (`rds.mssql.se.c3…`) son
productos distintos, ambos reales; el resolver elige el más barato entre
todos. Las claves de `prices`/`flavors` son (spec, región), así que
re-correr cualquiera de los dos sólo pisa lo suyo.
"""
from __future__ import annotations

import argparse
import logging
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BASE = "https://portal-intl.huaweicloud.com/api/calculator/rest/cbc/portalcalculatornodeservice/v4/api"
_HEADERS = {
    "Accept": "application/json",
    "Referer": "https://www.huaweicloud.com/intl/en-us/pricing/calculator.html",
    "User-Agent": "Mozilla/5.0 (Huawei Cloud Copilot; catalogo RDS)",
}

_SVC_RDS = "hws.service.type.rds"
_RT_VM = "hws.resource.type.rds.vm"
_RT_STORAGE = "hws.resource.type.rdsstorage"

# "16BSSUNIT.pluralUnit.23" → 16. La calculadora concatena el número con la
# clave de traducción de la unidad; el número va siempre adelante.
_NUM = re.compile(r"^\s*(\d+(?:\.\d+)?)")


def _numero(valor: Any) -> float | None:
    m = _NUM.match(str(valor or ""))
    return float(m.group(1)) if m else None


def _on_demand(entry: dict) -> dict | None:
    """El plan ONDEMAND del spec. Los MONTHLY/YEARLY son prepagos: el
    cotizador ratea on-demand del catálogo y el prepago lo deriva."""
    for p in entry.get("planList") or []:
        if p.get("billingMode") == "ONDEMAND" and p.get("amount") is not None:
            return p
    return None


def parse_vm(entry: dict) -> dict | None:
    """Un spec de instancia → {spec, vcpus, ram_gb, hourly_price}. None si le
    falta algo: un flavor sin vCPU/RAM no sirve para resolver y uno sin
    precio on-demand no sirve para cotizar."""
    spec = entry.get("resourceSpecCode")
    plan = _on_demand(entry)
    vcpus = _numero(entry.get("cpu"))
    ram = _numero(entry.get("mem"))
    if not spec or plan is None or not vcpus or not ram:
        return None
    # El `mem` viene en GB ("64BSSUNIT…"); `productSpecSysDesc` lo confirma en
    # MB. Si difieren, gana el MB del desc, que es el dato de BSS.
    m = re.search(r"Memory:(\d+)MB", entry.get("productSpecSysDesc") or "")
    if m:
        ram = int(m.group(1)) / 1024.0
    return {"spec": spec, "vcpus": int(vcpus), "ram_gb": float(ram),
            "hourly_price": float(plan["amount"])}


def parse_volume(entry: dict) -> dict | None:
    """Un spec de volumen → {spec, hourly_price} por GB. Los de throughput e
    IOPS (GPSSD2) se cobran aparte y por otra unidad: no son storage por GB
    y se dejan afuera para no cotizarlos como tal."""
    spec = entry.get("resourceSpecCode")
    plan = _on_demand(entry)
    if not spec or plan is None or (plan.get("usageFactor") or "Duration") != "Duration":
        return None
    return {"spec": spec, "hourly_price": float(plan["amount"])}


def fetch_product_info(region: str, client: Any = None) -> dict:
    """GET productInfo de RDS para la región. `client` (tests) es cualquier
    objeto con `.get(url, params=, headers=)` que devuelva `.json()`."""
    import httpx

    params = {"sign": "cbc", "language": "en-us", "urlPath": "rds", "region": region}
    if client is None:
        with httpx.Client(timeout=60.0) as c:
            r = c.get(f"{_BASE}/productInfo", params=params, headers=_HEADERS)
            r.raise_for_status()
            return r.json()
    r = client.get(f"{_BASE}/productInfo", params=params, headers=_HEADERS)
    r.raise_for_status()
    return r.json()


def parse_product_info(data: dict) -> tuple[list[dict], list[dict]]:
    """(instancias, volúmenes) del payload. El mismo código aparece varias
    veces (una por versión de motor) con el mismo precio: se dedupe por spec."""
    product = data.get("product") or {}
    vms: dict[str, dict] = {}
    for e in product.get("rds_rds.vm") or []:
        p = parse_vm(e)
        if p:
            vms.setdefault(p["spec"], p)
    vols: dict[str, dict] = {}
    for e in product.get("rds_rds.volume") or []:
        p = parse_volume(e)
        if p:
            vols.setdefault(p["spec"], p)
    return list(vms.values()), list(vols.values())


def guardar(region: str, instancias: list[dict], volumenes: list[dict],
            db_path: str | Path | None = None) -> dict:
    """Escribe instancias (prices + flavors) y volúmenes (prices) en el catálogo."""
    from .bss_catalog import _DEFAULT_DB, _SCHEMA

    db = Path(db_path) if db_path else _DEFAULT_DB
    db.parent.mkdir(parents=True, exist_ok=True)
    scraped_at = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(_SCHEMA)
        for i in instancias:
            conn.execute(
                "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (i["spec"], region, i["hourly_price"], "USD", "on_demand",
                 _SVC_RDS, _RT_VM, scraped_at),
            )
            conn.execute(
                "INSERT OR REPLACE INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
                (i["spec"], region, i["vcpus"], i["ram_gb"], "rds", "x86_64"),
            )
        for v in volumenes:
            conn.execute(
                "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (v["spec"], region, v["hourly_price"], "USD", "on_demand",
                 _SVC_RDS, _RT_STORAGE, scraped_at),
            )
        conn.commit()
    finally:
        conn.close()
    return {"region": region, "instances": len(instancias), "volumes": len(volumenes)}


def scrape_region(region: str, db_path: str | Path | None = None, client: Any = None) -> dict:
    data = fetch_product_info(region, client=client)
    instancias, volumenes = parse_product_info(data)
    if not instancias:
        raise ValueError(f"la calculadora no devolvió specs de RDS para {region}")
    return guardar(region, instancias, volumenes, db_path=db_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="RDS desde la calculadora pública al catálogo local")
    parser.add_argument("--region", action="append", default=[], help="Región (repetible)")
    parser.add_argument("--all", action="store_true",
                        help="Todas las regiones mapeadas en import_rds_excel.REGION_MAP")
    parser.add_argument("--db", default=None, help="Ruta del SQLite (default: el catálogo de la app)")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    regiones = list(args.region)
    if args.all:
        from .import_rds_excel import REGION_MAP
        regiones.extend(c for c in REGION_MAP.values() if c not in regiones)
    if not regiones:
        parser.error("indicá --region o --all")

    fallos = 0
    for region in regiones:
        try:
            r = scrape_region(region, db_path=args.db)
            print(f"{region}: {r['instances']} instancias, {r['volumes']} volúmenes")
        except Exception as e:  # noqa: BLE001 — una región caída no frena a las demás
            fallos += 1
            print(f"{region}: ERROR {e}")
    return 1 if fallos else 0


if __name__ == "__main__":
    sys.exit(main())
