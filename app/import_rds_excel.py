"""Importa precios de RDS desde un Excel de Huawei al catálogo local (SQLite).

BSS no devuelve specs rateables para RDS en la-south-2 (el rating on-demand
responde "The billing item does not exist"). Pero Huawei publica una planilla
con los precios de RDS for SQL Server por región, incluyendo on-demand, mensual
y anual. Este script lee esa planilla y la carga en data/bss_catalog.db para
que el cotizador resuelva RDS desde la DB local, igual que ECS/EVS/EIP.

Uso:
    python -m app.import_rds_excel --region la-south-2
    python -m app.import_rds_excel --region la-south-2 --file /path/to/rds.xlsx

La planilla tiene una hoja por región y variante (-spec = licencia incluida,
-byol = bring your own license). Cada hoja tiene:
  - Filas de instancia: spec | region | version | type | perf | ratio | vCPU | RAM | on-demand | monthly | yearly
  - Filas de storage (después de una fila en blanco): | region | storage_type | billing_item | ... | on-demand/GB | monthly/GB | yearly/GB
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Mapeo de nombres de región en el Excel → códigos de Huawei Cloud.
# Sólo Santiago se usa por ahora. Los demás códigos son los del registro del
# SDK (`EcsRegion.static_fields`); las hojas cuya región no tiene código
# verificado (Buenos Aires, Lima, Manila, Kuala Lumpur) NO se mapean: un
# código inventado importaría precios a una región que no existe.
REGION_MAP: dict[str, str] = {
    "Santiago": "la-south-2",
    "Mexico City1": "na-mexico-1",
    "Mexico City2": "la-north-2",
    "Sao Paulo1": "sa-brazil-1",
    "Singapore": "ap-southeast-3",
    "Hong Kong": "ap-southeast-1",
    "Bangkok": "ap-southeast-2",
    "Jakarta": "ap-southeast-4",
    "Johannesburg": "af-south-1",
    "Riyadh": "me-east-1",
    "Cairo": "af-north-1",
    "Istanbul": "tr-west-1",
    "Dublin": "eu-west-101",
}

# Excel por defecto — relativo a la raíz del proyecto.
_DEFAULT_EXCEL = Path(__file__).resolve().parent.parent / "archivos" / "RDS for SQL  Server国际站报价指引-对外可见.xlsx"

# Códigos de BSS para RDS.
_SVC_RDS = "hws.service.type.rds"
_RT_INSTANCE = "hws.resource.type.rds.instance"
_RT_STORAGE = "hws.resource.type.rdsstorage"


def _excel_region_for(region_code: str) -> str | None:
    """Devuelve el nombre de región del Excel que mapea a nuestro código."""
    for excel_name, code in REGION_MAP.items():
        if code == region_code:
            return excel_name
    return None


def parse_sheet(ws: Any) -> tuple[list[dict], list[dict]]:
    """Parsea una hoja del Excel. Devuelve (instancias, storage).

    Cada instancia: {spec, vcpus, ram_gb, hourly_price, monthly_price, yearly_price}
    Cada storage: {spec, hourly_price, monthly_price, yearly_price}
    """
    instances: list[dict] = []
    storage: list[dict] = []
    in_storage = False

    for row in ws.iter_rows(min_row=2, values_only=True):
        spec = row[0] if len(row) > 0 else None

        # Detectar la sección de storage: fila en blanco seguida de header
        # con "Storage Type" en col 2.
        col2 = str(row[2]) if len(row) > 2 and row[2] else ""
        if "Storage Type" in col2 or "存储类型" in col2:
            in_storage = True
            continue

        if in_storage:
            # Storage: col 1 = region, col 2 = storage type, col 3 = billing item,
            # col 8 = on-demand USD/GB, col 9 = monthly, col 10 = yearly.
            storage_type = str(row[2]) if len(row) > 2 and row[2] else ""
            billing_item = str(row[3]) if len(row) > 3 and row[3] else ""
            hourly = _as_float(row[8]) if len(row) > 8 else None
            monthly = _as_float(row[9]) if len(row) > 9 else None
            yearly = _as_float(row[10]) if len(row) > 10 else None
            if not storage_type or hourly is None:
                continue
            spec_code = _storage_spec_code(storage_type, billing_item)
            if spec_code:
                storage.append({
                    "spec": spec_code,
                    "hourly_price": hourly,
                    "monthly_price": monthly,
                    "yearly_price": yearly,
                })
            continue

        # Instancia: col 0 = spec, col 6 = vCPU, col 7 = RAM,
        # col 8 = on-demand, col 9 = monthly, col 10 = yearly.
        if not spec or not str(spec).startswith("rds."):
            continue
        vcpus = int(row[6]) if len(row) > 6 and row[6] else 0
        ram_gb = float(row[7]) if len(row) > 7 and row[7] else 0.0
        hourly = _as_float(row[8]) if len(row) > 8 else None
        monthly = _as_float(row[9]) if len(row) > 9 else None
        yearly = _as_float(row[10]) if len(row) > 10 else None
        if hourly is None:
            continue
        instances.append({
            "spec": str(spec),
            "vcpus": vcpus,
            "ram_gb": ram_gb,
            "hourly_price": hourly,
            "monthly_price": monthly,
            "yearly_price": yearly,
        })

    return instances, storage


def _storage_spec_code(storage_type: str, billing_item: str) -> str | None:
    """Convierte el tipo de storage + billing item a un spec code."""
    is_ssd = "SSD" in storage_type and "Extreme" not in storage_type and "极速" not in storage_type
    is_essd = "Extreme" in storage_type or "极速" in storage_type
    is_ha = "Primary Standby" in billing_item or "主备" in billing_item

    if is_essd:
        return "rds.storage.essd.ha" if is_ha else "rds.storage.essd"
    if is_ssd:
        return "rds.storage.ssd.ha" if is_ha else "rds.storage.ssd"
    return None


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _hoja(nombres: list[str], prefijo: str) -> str | None:
    """La hoja cuyo nombre empieza con `prefijo` ("Dublin-byol" matchea
    "Dublin-byol（Europe）"). None si no hay."""
    return next((n for n in nombres if n.startswith(prefijo)), None)


def import_region(region: str, excel_path: Path | None = None,
                  db_path: str | Path | None = None) -> dict:
    """Importa los precios de RDS del Excel a la DB para una región.

    Devuelve un dict con: {instances, storage, flavors} counts.
    """
    import openpyxl

    from .bss_catalog import _DEFAULT_DB, _SCHEMA

    path = Path(excel_path) if excel_path else _DEFAULT_EXCEL
    if not path.exists():
        raise FileNotFoundError(f"Excel no encontrado: {path}")

    db = Path(db_path) if db_path else _DEFAULT_DB
    db.parent.mkdir(parents=True, exist_ok=True)

    excel_region = _excel_region_for(region)
    if not excel_region:
        raise ValueError(f"No hay mapeo de región para {region}")

    wb = openpyxl.load_workbook(str(path), data_only=True)
    scraped_at = datetime.now(UTC).isoformat()

    # Buscar hojas: {region}-spec y {region}-byol. Por prefijo: Dublín viene
    # como "Dublin-byol（Europe）" (paréntesis de ancho completo) y con el
    # nombre exacto importaba 0 precios sin decir por qué.
    sheet_names = [_hoja(wb.sheetnames, f"{excel_region}-spec"),
                   _hoja(wb.sheetnames, f"{excel_region}-byol")]
    total_instances = 0
    total_storage = 0
    total_flavors = 0

    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(_SCHEMA)

        for sheet_name in sheet_names:
            if sheet_name is None:
                logger.warning("Hoja de %s no encontrada en el Excel", excel_region)
                continue

            ws = wb[sheet_name]
            instances, storage = parse_sheet(ws)
            logger.info("%s: %d instancias, %d storage",
                        sheet_name, len(instances), len(storage))

            # Precios de instancia.
            for inst in instances:
                conn.execute(
                    "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (inst["spec"], region, inst["hourly_price"], "USD",
                     "on_demand", _SVC_RDS, _RT_INSTANCE, scraped_at),
                )
                # Flavor de RDS (para futuro resolver vCPU/RAM → spec).
                conn.execute(
                    "INSERT OR REPLACE INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
                    (inst["spec"], region, inst["vcpus"], inst["ram_gb"],
                     "rds", "x86_64"),
                )
                total_flavors += 1

            # Precios de storage.
            for s in storage:
                conn.execute(
                    "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (s["spec"], region, s["hourly_price"], "USD",
                     "on_demand", _SVC_RDS, _RT_STORAGE, scraped_at),
                )

            total_instances += len(instances)
            total_storage += len(storage)

        conn.commit()
    finally:
        conn.close()

    logger.info("Importado: %d instancias, %d storage, %d flavors",
                total_instances, total_storage, total_flavors)
    return {
        "instances": total_instances,
        "storage": total_storage,
        "flavors": total_flavors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Importar precios de RDS desde Excel")
    parser.add_argument("--region", default="la-south-2", help="Región a importar")
    parser.add_argument("--file", default=None, help="Ruta del Excel (default: archivos/)")
    parser.add_argument("--db", default=None, help="Ruta del SQLite (default: data/bss_catalog.db)")
    parser.add_argument("--verbose", "-v", action="store_true", help="Log detallado")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    excel_path = Path(args.file) if args.file else None
    try:
        result = import_region(args.region, excel_path, args.db)
    except (FileNotFoundError, ValueError) as e:
        print(f"ERROR: {e}")
        return 1

    print(f"Importación completada para {args.region}:")
    print(f"  Instancias: {result['instances']}")
    print(f"  Storage:    {result['storage']}")
    print(f"  Flavors:    {result['flavors']}")

    # Mostrar algunos specs importados.
    from .bss_catalog import _DEFAULT_DB
    db_path = args.db or str(_DEFAULT_DB)
    conn = sqlite3.connect(db_path)
    try:
        print(f"\nPrecios RDS en {args.region}:")
        rows = conn.execute(
            "SELECT resource_spec, hourly_price, resource_type_code "
            "FROM prices WHERE service_type_code = ? AND region = ? "
            "ORDER BY resource_type_code, resource_spec LIMIT 15",
            (_SVC_RDS, args.region),
        ).fetchall()
        for spec, price, rt in rows:
            print(f"  {spec:45} {price:10.6f} /h  ({rt})")
        total = conn.execute(
            "SELECT COUNT(*) FROM prices WHERE service_type_code = ? AND region = ?",
            (_SVC_RDS, args.region),
        ).fetchone()[0]
        print(f"  ... total: {total} precios")
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
