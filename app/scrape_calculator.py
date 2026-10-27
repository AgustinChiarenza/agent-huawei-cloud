"""Carga servicios cotizables desde la calculadora pública de Huawei al catálogo.

Generaliza `scrape_rds_calculator.py` a una tabla: cada servicio declara su
`urlPath`, su par (cloudServiceType, resourceType) y, si tiene, el
resource_type del volumen. El parseo y la escritura son los mismos para todos.

**El criterio de inclusión.** El cotizador guarda `unit_price` como precio
**por hora** y deriva el mensual con `HOURS_PER_MONTH`, así que un servicio
sólo entra si su plan se factura por duración (`usageFactor` en
`duration`/`period`). Verificado contra `s6.large.2.linux`, que la calculadora
da en 0.054 con factor `duration` y que BSS factura a 0.054 **por hora** (el
`usageMeasureId=6` de la respuesta dice "segundo" y describe la granularidad de
facturación, no la unidad del precio: no sirve para convertir).

**El censo (2026-10-23, la-south-2):** el menú tiene 105 urlPaths y 50 traen
algún plan ONDEMAND por duración, que dan 39 pares (cloudServiceType,
resourceType) que `PRODUCTS` no cubría. De esos 39 entraron 13.

Los que quedaron afuera, con el motivo, para no re-derivarlo:

*Ya los cubre otro kind, con otro urlPath o otro resource_type:*

- `rds|rds.volume` (35 specs): son los mismos specs que ya tenemos bajo
  `hws.resource.type.rdsstorage`, y ese par **sí** tiene filas rateadas por
  BSS, así que el que vale es el nuestro.
- `sfs|sfs.turbo` (10): `sfs.turbo.standard` aparece bajo los dos urlPaths
  (`sfs` y `sfsturbo`) con precios casi iguales (0.000128 vs 0.000124444).
  Nuestro `sfs` ya apunta al segundo.
- `dlg|dayu.cdm`: la variante empaquetada en DataArts del CDM que ya cotizamos.
- `vpc|vpnconnection` (`vpn.001`): spec viejo; nuestro `vpn.s1` existe y
  resuelve por el par que ya tiene `vpn_gateway`.

*La unidad del precio no se pudo determinar — cotizarlos daría un número
inventado:*

- `dms|dms.storage`: $0.024/h, y el plan MONTHLY del mismo spec son $17
  (0.024 × 730 = 17.5, o sea que el horario es correcto). Lo que no se pudo
  establecer es **de qué** son: a $0.024/GB-h serían 39x nuestro `css_storage`,
  así que el precio es por bloque de storage y el tamaño del bloque no está en
  la respuesta.
- `kms|csms.storage`: `productSpecSysDesc` dice `SecretCount`, pero $0.013333/h
  son $9.73 por secreto por mes y el precio de lista de CSMS es ~$0.32.
- CCI (Fargate): factor `duration` pero 7.8e-06 por vCPU — no se pudo
  determinar si es por segundo o por hora, y la diferencia es de 3600x.
- `cfw|cfw.exp.trafficflow`: factor `megabyte`. Nuestro `cfw` apunta a
  `hws.resource.type.cfw`, que no existe, así que hoy no cotiza. **Corregir el
  resource_type sin modelar la unidad sería peor que dejarlo roto**: pasaría de
  no dar precio a dar uno por MB multiplicado por 730.
- `vod|vod.duration`: mismo caso, factor `video_duration` (por minuto de video).
- GES (Neptune): por millón de aristas. IoTDA (IoT Core): por día. MPC
  (MediaConvert): por minuto de video. AAD (Shield Advanced): por Mbps-mes.
  UCS: por vCPU-hora. ROMA Connect: por RCU-hora. Cloud Connect, Edge Security
  y WSA: percentil 95 de ancho de banda. SecMaster: mezcla por sub-producto.
- `cen|gcbw` (242 specs) y `cen|bwp`: paquetes de ancho de banda entre pares de
  regiones (`helinger_shanghai2_au`). Facturan por duración, pero la línea es
  un par origen-destino, no un recurso que una migración de AWS pida.

*Precio 0 en la calculadora:* `roma|roma.platform`, `ugo|ugo.task`,
`sa|secmaster.typical`.

*El precio no es por hora aunque el factor diga `duration`:* el NAT **público**
(`natgateway|natgateway_*`) manda el precio por **día** — $2.438 para
`natgateway_small`, cuando BSS ratea ese mismo spec a $0.10158333/h, que es
2.438/24 exacto. `_horario_coherente` lo rechaza solo (relación 31x contra su
plan mensual), así que no está en `SERVICIOS` a propósito: sus cuatro tiers
viven en `_KNOWN_PRICES` con la conversión hecha. El NAT **privado** sí es
horario y se scrapea normal.

Sumar los de unidad distinta requiere que `QuoteLine` sepa expresar "precio
por X", que hoy no sabe.

Uso:
    python -m app.scrape_calculator --region la-south-2
    python -m app.scrape_calculator --region la-south-2 --kind taurusdb --kind css
    python -m app.scrape_calculator --all
"""
from __future__ import annotations

import argparse
import logging
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BASE = ("https://portal-intl.huaweicloud.com/api/calculator/rest/cbc/"
         "portalcalculatornodeservice/v4/api")
_HEADERS = {
    "Accept": "application/json",
    "Referer": "https://www.huaweicloud.com/intl/en-us/pricing/calculator.html",
    "User-Agent": "Mozilla/5.0 (Huawei Cloud Copilot; catalogo)",
}

# "16BSSUNIT.pluralUnit.23" → 16. La calculadora concatena el número con la
# clave de traducción de la unidad; el número va siempre adelante.
_NUM = re.compile(r"^\s*(\d+(?:\.\d+)?)")

# Los únicos factores de uso cuyo `amount` es un precio por hora. Ver el
# docstring del módulo: con cualquier otro, multiplicar por 730 miente.
_FACTORES_HORARIOS = {"duration", "period"}


@dataclass(frozen=True)
class Servicio:
    """Un servicio de la calculadora y cómo mapea a nuestro catálogo.

    `kind` es la clave de `quote_pricing.PRODUCTS`. `instance_type` y
    `volume_type` son los resource_type que la calculadora le asigna: se
    filtran por ese campo en vez de por la clave del dict `product`, porque esa
    clave concatena prefijos que cambian de un servicio a otro.
    """

    kind: str
    url_path: str
    service_type: str
    # Vacío en los servicios de los que sólo cargamos el volumen: la instancia
    # ya está en el catálogo desde el scrape de BSS y pisarla con el precio de
    # lista de la calculadora cambiaría cotizaciones que hoy funcionan.
    instance_type: str = ""
    volume_type: str = ""
    # Etiqueta para la tabla `flavors`, que el resolver usa para no mezclar
    # flavors de ECS con los de una base administrada.
    perf_type: str = ""
    # False para los servicios que no se dimensionan por vCPU/RAM. Enterprise
    # Switch, por ejemplo, se dimensiona por ancho de banda y pps: pedirle
    # vCPU lo descartaba entero, y meterlo en `flavors` con ceros haría que el
    # resolver lo ofreciera como si fuera una máquina.
    con_flavor: bool = True


# Verificado contra la calculadora el 2026-10-23 en la-south-2: los ocho usan
# factor de duración y devuelven specs con precio on-demand.
SERVICIOS: dict[str, Servicio] = {
    # TaurusDB (Aurora MySQL de AWS): instancia + volumen.
    "taurusdb": Servicio(
        "taurusdb", "taurusdb", "hws.service.type.taurus",
        "hws.resource.type.taurus.vm", "hws.resource.type.taurus.volume",
        perf_type="taurusdb"),
    # RDS for MariaDB (RDS MariaDB de AWS).
    "mariadb": Servicio(
        "mariadb", "rdsformariadb", "hws.service.type.rdsformariadb",
        "hws.resource.type.rdsformariadb.vm",
        "hws.resource.type.rdsformariadb.volume", perf_type="mariadb"),
    # Cloud Search (OpenSearch de AWS). Ya estaba en PRODUCTS pero con el
    # servicio equivocado (`cloudsearch`) y un spec que no existe, así que
    # nunca pudo cotizar: acá entran los 11 specs reales.
    "css": Servicio(
        "css", "search", "hws.service.type.ess",
        "hws.resource.type.ess.vm", "hws.resource.type.ess.volume",
        perf_type="css"),
    # MRS (EMR de AWS). Mismo caso que css: el servicio es `bigdata`.
    "mrs": Servicio(
        "mrs", "mrs", "hws.service.type.bigdata",
        "hws.resource.type.bigdata", perf_type="mrs"),
    # Enterprise Switch: instancia por hora, sin volumen.
    "esw": Servicio(
        "esw", "esw", "hws.service.type.esw",
        "hws.resource.type.esw.instance", con_flavor=False),

    # --- Lote 2 (2026-10-23): servicios nuevos --------------------------------
    # DWS (Redshift de AWS). El más grande del lote: 30 specs con vCPU/RAM. La
    # memoria viene en MB en `productSpecSysDesc` (131072MB = 128GB), que es el
    # camino que ya tenía `parse_instancia`.
    "dws": Servicio(
        "dws", "dws", "hws.service.type.dws",
        "hws.resource.type.dws.vm", "hws.resource.type.dws.volume",
        perf_type="dws"),
    # Workspace (WorkSpaces de AWS). Ya estaba en PRODUCTS con el par correcto,
    # pero sin un solo spec en el catálogo y con un default que era un spec de
    # volumen: acá entran los 6 escritorios reales.
    "workspace": Servicio(
        "workspace", "workspace", "hws.service.type.vdi",
        "hws.resource.type.workspace.desktop",
        "hws.resource.type.workspace.volume", perf_type="workspace"),
    # RDS Proxy (RDS Proxy de AWS): se dimensiona por vCPU/RAM como una
    # instancia, así que va con flavor.
    "rds_proxy": Servicio(
        "rds_proxy", "rds", "hws.service.type.rds",
        "hws.resource.type.rds.proxy", perf_type="rds_proxy"),
    # CSE (Cloud Service Engine) — registro/configuración de microservicios,
    # equivalente a Cloud Map. Se vende por tamaño de motor, no por vCPU.
    "cse": Servicio(
        "cse", "cse", "hws.service.type.cse",
        "hws.resource.type.cse.engine", con_flavor=False),
    # NAT privado: producto aparte del NAT público, que ya cotizábamos. Mismo
    # cloudServiceType, resource_type distinto.
    "nat_private": Servicio(
        "nat_private", "nat", "hws.service.type.natgateway",
        "hws.resource.type.privatenat", con_flavor=False),
    # MAS (Multi-Active) — se dimensiona por conexión, no por vCPU.
    "mas": Servicio(
        "mas", "mas", "hws.service.type.mas",
        "hws.resource.type.mas.dcg", con_flavor=False),
    # APIG dedicado: el resource_type de PRODUCTS era `.apig`, que no existe.
    # Los specs son los tiers (BASIC/PROFESSIONAL/ENTERPRISE/PLATINUM).
    "apig": Servicio(
        "apig", "apig", "hws.service.type.apig",
        "hws.resource.type.apig.instance", con_flavor=False),
    # WAF dedicado: mismo caso, apuntaba a `.waf` (que es el de cloud mode).
    "waf_dedicated": Servicio(
        "waf_dedicated", "waf", "hws.service.type.waf",
        "hws.resource.type.waf.instance", con_flavor=False),
    # Global Accelerator: la instancia del acelerador. Nuestro kind `ga` es el
    # tráfico — son los dos productos de GA, como la EIP (IP + ancho de banda).
    "ga_accelerator": Servicio(
        "ga_accelerator", "ga", "hws.service.type.ga",
        "hws.resource.type.accelerator", con_flavor=False),

    # CCE (EKS de AWS). El catálogo tenía 4 tiers de los 12 que ofrece la
    # calculadora, y para los 4 que están los precios coinciden **exacto**
    # (s1.small 0.12, s1.medium 0.23, s2.medium 0.68, s2.large 1.33), así que
    # scrapearlo agrega los que faltan sin pisar nada con otro número.
    "cce": Servicio(
        "cce", "cce", "hws.service.type.cce",
        "hws.resource.type.cce.cluster", con_flavor=False),

    # --- Lote 2: sólo el volumen -----------------------------------------------
    # Estos cinco cargan únicamente storage: la instancia ya está en el catálogo
    # desde BSS y es el precio que la cuenta paga, no el de lista.
    "dds_storage": Servicio(
        "dds_storage", "dds", "hws.service.type.dds",
        volume_type="hws.resource.type.dds.volume"),
    "gaussdb_storage": Servicio(
        "gaussdb_storage", "gaussdb", "hws.service.type.gaussdb",
        volume_type="hws.resource.type.gaussdb.volume"),
    "geminidb_storage": Servicio(
        "geminidb_storage", "nosql", "hws.service.type.nosql",
        volume_type="hws.resource.type.nosql.volume"),
    "modelarts_storage": Servicio(
        "modelarts_storage", "modelarts", "hws.service.type.modelarts",
        volume_type="hws.resource.type.modelarts.volume"),
    # Snapshot de EVS (snapshot de EBS). $6.51e-05/GB-h ≈ $0.0475/GB-mes, que
    # es lo que confirma que el precio es por GB y no por snapshot.
    "evs_snapshot": Servicio(
        "evs_snapshot", "evs", "hws.service.type.ebs",
        volume_type="hws.resource.type.snapshot"),
}


def _numero(valor: Any) -> float | None:
    m = _NUM.match(str(valor or ""))
    return float(m.group(1)) if m else None


def _mensual(entry: dict) -> float | None:
    """El plan MONTHLY de un período, que sirve para validar el on-demand."""
    for p in entry.get("planList") or []:
        if (p.get("billingMode") == "MONTHLY"
                and p.get("periodNum") in (1, None) and p.get("amount")):
            return float(p["amount"])
    return None


def _horario_coherente(amount: float, mensual: float | None) -> bool:
    """¿`amount` puede ser un precio por hora, comparado con el plan mensual?

    Existe porque el factor `duration` **no** garantiza que el precio sea por
    hora: el NAT público lo declara con factor `duration` y manda el precio por
    **día** ($2.438, cuando BSS ratea el mismo spec a $0.10158333/h — 2.438/24
    exacto). Scrapearlo como horario mete un error de 24x que ninguna prueba
    offline detecta, porque el número entra al catálogo y sale de ahí igual.

    El pay-per-use sale más caro que el prepago mensual, y esa relación es
    estable: medida en los 19 servicios ya cargados, `amount * 730 / mensual`
    cae entre 1.00 y 2.31 (el grueso en 1.521). Un precio por día daría 24x eso
    y uno por segundo, 3600x. La banda [0.5, 5.0] deja pasar todo lo legítimo
    con margen y voltea los errores de orden de magnitud; el NAT público da
    31.06 y queda afuera.

    Sin plan mensual no hay con qué comparar y se acepta: es el caso de
    rds_proxy, cse, nat_private, apig, waf_dedicated, ga_accelerator y el
    snapshot de EVS, todos verificados a mano contra su precio de lista.
    """
    if not mensual:
        return True
    return 0.5 <= (amount * 730.0) / mensual <= 5.0


def _on_demand(entry: dict) -> dict | None:
    """El plan ONDEMAND facturado por duración. Los MONTHLY/YEARLY son prepagos
    (el cotizador los deriva) y los de otra unidad no son precio por hora."""
    mensual = _mensual(entry)
    for p in entry.get("planList") or []:
        if p.get("billingMode") != "ONDEMAND" or p.get("amount") is None:
            continue
        factor = str(p.get("usageFactor") or "duration").lower()
        if factor not in _FACTORES_HORARIOS:
            continue
        if not _horario_coherente(float(p["amount"]), mensual):
            logger.warning(
                "%s: $%s no parece un precio por hora (el plan mensual es $%s, "
                "relación %.1fx) — spec descartado",
                entry.get("resourceSpecCode"), p["amount"], mensual,
                float(p["amount"]) * 730.0 / mensual)
            continue
        return p
    return None


def _arquitectura(entry: dict) -> str:
    """x86_64 / aarch64 desde el campo de la calculadora. Hace falta para que el
    resolver no ofrezca un flavor ARM donde el origen era x86."""
    arch = str(entry.get("CPU Architecture") or "").lower()
    if "arm" in arch or "aarch" in arch or "kunpeng" in arch:
        return "aarch64"
    return "x86_64"


def parse_instancia(entry: dict, con_flavor: bool = True) -> dict | None:
    """Un spec de instancia → {spec, vcpus, ram_gb, arch, hourly_price}.

    Devuelve None si no tiene precio on-demand por duración, y —cuando el
    servicio se dimensiona por vCPU/RAM— también si le falta alguno de los dos:
    un flavor sin vCPU/RAM no sirve para resolver.

    La calculadora no es consistente con la capitalización: TaurusDB manda
    `cpu`/`mem` y RDS for MariaDB manda `CPU`/`Memory`. Leer sólo una de las
    dos formas descartaba los 72 specs de MariaDB en silencio.
    """
    spec = entry.get("resourceSpecCode")
    plan = _on_demand(entry)
    if not spec or plan is None:
        return None
    vcpus = _numero(entry.get("cpu") or entry.get("CPU"))
    ram = _numero(entry.get("mem") or entry.get("Memory"))
    if con_flavor and (not vcpus or not ram):
        return None
    # El campo de memoria viene en GB ("32BSSUNIT…") pero `productSpecSysDesc`
    # lo confirma en MB. Si difieren gana el MB del desc, que es el dato de BSS.
    m = re.search(r"\b(?:mem|memory):(\d+)MB", entry.get("productSpecSysDesc") or "",
                  re.IGNORECASE)
    if m:
        ram = int(m.group(1)) / 1024.0
    return {"spec": spec,
            "vcpus": int(vcpus) if vcpus else None,
            "ram_gb": float(ram) if ram else None,
            "arch": _arquitectura(entry), "hourly_price": float(plan["amount"])}


def parse_volumen(entry: dict) -> dict | None:
    """Un spec de volumen → {spec, hourly_price} por GB-hora."""
    spec = entry.get("resourceSpecCode")
    plan = _on_demand(entry)
    if not spec or plan is None:
        return None
    return {"spec": spec, "hourly_price": float(plan["amount"])}


def fetch_product_info(url_path: str, region: str, client: Any = None) -> dict:
    """GET productInfo. `client` (tests) es cualquier objeto con
    `.get(url, params=, headers=)` que devuelva algo con `.json()`."""
    import httpx

    params = {"sign": "cbc", "language": "en-us", "urlPath": url_path,
              "region": region}
    if client is None:
        with httpx.Client(timeout=60.0) as c:
            r = c.get(f"{_BASE}/productInfo", params=params, headers=_HEADERS)
            r.raise_for_status()
            return r.json()
    r = client.get(f"{_BASE}/productInfo", params=params, headers=_HEADERS)
    r.raise_for_status()
    return r.json()


def _entradas(data: dict) -> list[dict]:
    """Todas las entradas de `product`, sin importar bajo qué clave están.

    La clave concatena prefijos que cambian por servicio
    (`taurus_taurus.vm`, `cci_container.instance`): filtrar por
    `resourceType` es estable y no hay que mantener la lista de claves.
    """
    out = []
    for valor in (data.get("product") or {}).values():
        if isinstance(valor, list):
            out.extend(e for e in valor if isinstance(e, dict))
    return out


def parse_product_info(data: dict, svc: Servicio) -> tuple[list[dict], list[dict]]:
    """(instancias, volúmenes) del payload.

    Un mismo spec aparece varias veces —una por versión de motor— con el mismo
    precio: se dedupe por spec, quedándose con la primera aparición.
    """
    instancias: dict[str, dict] = {}
    volumenes: dict[str, dict] = {}
    for e in _entradas(data):
        rt = e.get("resourceType")
        if svc.instance_type and rt == svc.instance_type:
            p = parse_instancia(e, con_flavor=svc.con_flavor)
            if p:
                instancias.setdefault(p["spec"], p)
        elif svc.volume_type and rt == svc.volume_type:
            p = parse_volumen(e)
            if p:
                volumenes.setdefault(p["spec"], p)
    return list(instancias.values()), list(volumenes.values())


def guardar(region: str, svc: Servicio, instancias: list[dict],
            volumenes: list[dict], db_path: str | Path | None = None) -> dict:
    """Escribe instancias (prices + flavors) y volúmenes (prices) al catálogo.

    La clave de `prices` y `flavors` es (spec, región), así que re-correr el
    scraper pisa lo suyo y no toca lo que cargaron los otros importadores.
    """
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
                 svc.service_type, svc.instance_type, scraped_at),
            )
            if svc.con_flavor:
                conn.execute(
                    "INSERT OR REPLACE INTO flavors VALUES (?, ?, ?, ?, ?, ?)",
                    (i["spec"], region, i["vcpus"], i["ram_gb"],
                     svc.perf_type or svc.kind, i["arch"]),
                )
        for v in volumenes:
            conn.execute(
                "INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (v["spec"], region, v["hourly_price"], "USD", "on_demand",
                 svc.service_type, svc.volume_type, scraped_at),
            )
        conn.commit()
    finally:
        conn.close()
    return {"kind": svc.kind, "region": region,
            "instances": len(instancias), "volumes": len(volumenes)}


def scrape_servicio(svc: Servicio, region: str,
                    db_path: str | Path | None = None,
                    client: Any = None) -> dict:
    data = fetch_product_info(svc.url_path, region, client=client)
    instancias, volumenes = parse_product_info(data, svc)
    if not instancias and not volumenes:
        raise ValueError(
            f"la calculadora no devolvió specs on-demand de {svc.kind} para {region}")
    return guardar(region, svc, instancias, volumenes, db_path=db_path)


def scrape_region(region: str, kinds: list[str] | None = None,
                  db_path: str | Path | None = None,
                  client: Any = None) -> list[dict]:
    """Scrapea los servicios pedidos (todos si `kinds` es None).

    Un servicio que falla no frena a los demás: la calculadora no ofrece todos
    los servicios en todas las regiones y una región parcial sigue sirviendo.
    """
    out = []
    for kind in (kinds or list(SERVICIOS)):
        svc = SERVICIOS.get(kind)
        if svc is None:
            out.append({"kind": kind, "region": region,
                        "error": "servicio no declarado en SERVICIOS"})
            continue
        try:
            out.append(scrape_servicio(svc, region, db_path=db_path, client=client))
        except Exception as e:  # noqa: BLE001 — un servicio caído no frena al resto
            logger.warning("%s/%s: %s", region, kind, e)
            out.append({"kind": kind, "region": region, "error": str(e)})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Servicios de la calculadora pública al catálogo local")
    parser.add_argument("--region", action="append", default=[],
                        help="Región (repetible)")
    parser.add_argument("--kind", action="append", default=[],
                        help=f"Servicio (repetible). Default: todos "
                             f"({', '.join(SERVICIOS)})")
    parser.add_argument("--all", action="store_true",
                        help="Todas las regiones de import_rds_excel.REGION_MAP")
    parser.add_argument("--db", default=None,
                        help="Ruta del SQLite (default: el catálogo de la app)")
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
        for r in scrape_region(region, kinds=args.kind or None, db_path=args.db):
            if r.get("error"):
                fallos += 1
                print(f"{region}/{r['kind']}: ERROR {r['error']}")
            else:
                print(f"{region}/{r['kind']}: {r['instances']} instancias, "
                      f"{r['volumes']} volúmenes")
    return 1 if fallos else 0


if __name__ == "__main__":
    sys.exit(main())
