"""Comando de management para scrapear el catálogo de BSS + ECS.

Uso:
    python -m app.scrape_bss --region la-south-2
    python -m app.scrape_bss --region la-south-2 --db /tmp/catalog.db

Carga las credenciales del operador desde la DB, las setea en el contexto,
scrapea todos los servicios/resource_types/specs/precios/flavors de la región
y los guarda en SQLite.
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description="Scrapear catálogo de BSS + ECS")
    parser.add_argument("--region", default="la-south-2", help="Región a scrapear")
    parser.add_argument("--db", default=None, help="Ruta del SQLite (default: data/bss_catalog.db)")
    parser.add_argument("--verbose", "-v", action="store_true", help="Log detallado")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Cargar credenciales del operador desde la DB.
    from . import credential_store, credentials
    from .database import SessionLocal

    with SessionLocal() as db:
        creds = credential_store.load_operator_creds(db)
    if creds is None:
        print("ERROR: no hay credenciales de Huawei Cloud en la DB.")
        print("Conectá tu cuenta desde el chat o el endpoint /api/credentials primero.")
        return 1

    credentials.set_request_creds(creds)
    print(f"Credenciales cargadas (region={creds.region}, ak={creds.access_key[:6]}...)")

    # Scrapear.
    from .bss_catalog import catalog_stats, save_catalog, scrape_region

    t0 = time.monotonic()
    print(f"Scrapeando catálogo para {args.region}...")
    catalog = scrape_region(args.region)
    elapsed = time.monotonic() - t0

    print(f"Scrape completado en {elapsed:.1f}s:")
    print(f"  Servicios:      {len(catalog['services'])}")
    print(f"  Resource types: {len(catalog['resource_types'])}")
    print(f"  Specs:          {len(catalog['specs'])}")
    print(f"  Precios:        {len(catalog['prices'])}")
    print(f"  Flavors:        {len(catalog['flavors'])}")

    # Guardar.
    path = save_catalog(catalog, args.db)
    print(f"\nCatálogo guardado en: {path}")

    # Estadísticas.
    stats = catalog_stats(args.db)
    if stats.get("regions"):
        print(f"Regiones cubiertas: {', '.join(stats['regions'])}")
    print("\nPor tabla:")
    for table in ("services", "resource_types", "specs", "prices", "flavors"):
        print(f"  {table:20} {stats.get(table, 0)}")

    # Resumen por servicio.
    import sqlite3

    from .bss_catalog import _DEFAULT_DB
    db_path = args.db or str(_DEFAULT_DB)
    conn = sqlite3.connect(db_path)
    try:
        print(f"\nPrecios por servicio en {args.region}:")
        rows = conn.execute(
            "SELECT service_type_code, COUNT(*) as n, "
            "ROUND(MIN(hourly_price), 4) as min, "
            "ROUND(MAX(hourly_price), 4) as max "
            "FROM prices WHERE region = ? AND service_type_code != '' "
            "GROUP BY service_type_code ORDER BY n DESC",
            (args.region,),
        ).fetchall()
        for svc, n, min_p, max_p in rows:
            print(f"  {svc:30} {n:5} precios  ({min_p} – {max_p} /h)")
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
