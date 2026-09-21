"""Elige el flavor de RDS de Huawei para un pedido "motor + vCPU + RAM".

El cotizador de bills recibía `kind=rds` con vcpus y ram_gb pero no tenía
con qué resolverlos: el modelo tenía que adivinar un código como
`rds.mssql.spec.x1.se.xlarge.4.ha` (no lo hace) o la línea quedaba sin
precio. El catálogo local ya tiene los flavors de RDS for SQL Server con
vCPU/RAM y precio (importados de la planilla oficial, ver
`import_rds_excel.py`); acá se los elige con el mismo criterio que para ECS:
el más barato que cumpla, y se explica por qué.

Gramática del código de BSS. Varía por fuente y motor, pero los segmentos
son siempre los mismos y se reconocen por su forma, no por su posición:

    rds.mssql.spec.n1.se.xlarge.4.ha      planilla oficial de SQL Server
    rds.mssql.se.c3.xlarge.4              calculadora pública, SQL Server
    rds.mssql.2014.se.c3.xlarge.4.ha      ídem, versión fijada
    rds.mysql.n1.4xlarge.4.ha             calculadora, MySQL / PostgreSQL
    rds.pg.x1.2xlarge.4.rr

    spec/byol  licencia incluida (default) / bring-your-own-license
    web/se/ee  edición Web / Standard / Enterprise (sólo SQL Server)
    x1/n1/c6…  familia: x1 dedicado, n1 uso general, c*/m*/s* generaciones
               anteriores (mismo vCPU/RAM, distinto precio)
    ha         primario + standby (Multi-AZ de AWS); rr = read replica

Los vCPU/RAM no se deducen del código: vienen del catálogo, que los tiene
de la planilla o de la calculadora. Un motor sin catálogo en la región se
dice explícito en vez de devolver una línea sin precio que parece un olvido.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Nombres que el modelo (o el bill) usa para cada motor → segmento del código.
_MOTORES: dict[str, str] = {
    "mssql": "mssql", "sqlserver": "mssql", "sql server": "mssql", "sql-server": "mssql",
    "sql_server": "mssql", "mysql": "mysql", "postgresql": "pg", "postgres": "pg",
    "pg": "pg", "mariadb": "mariadb",
}
_MOTOR_LABEL = {"mssql": "SQL Server", "mysql": "MySQL", "pg": "PostgreSQL", "mariadb": "MariaDB"}

# Ediciones de SQL Server. Standard es el default: Web tiene restricción de
# licencia (sólo cargas web públicas) y Enterprise duplica el precio; si el
# bill no dice cuál, Standard es lo que un cliente espera ver cotizado.
_EDICIONES: dict[str, str] = {
    "web": "web", "standard": "se", "se": "se", "std": "se",
    "enterprise": "ee", "ee": "ee", "ent": "ee", "express": "web", "ex": "web",
}
_EDICION_DEFAULT = "se"
_EDICION_LABEL = {"web": "Web", "se": "Standard", "ee": "Enterprise"}

_LICENCIAS: dict[str, str] = {
    "included": "spec", "spec": "spec", "incluida": "spec", "license-included": "spec",
    "li": "spec", "byol": "byol",
}


@dataclass(frozen=True)
class RdsFlavor:
    """Un flavor de RDS del catálogo, con el código ya desarmado."""
    name: str
    engine: str          # mssql, mysql, pg…
    license: str         # spec | byol
    tier: str            # x1 | n1 | c6 | …
    edition: str         # web | se | ee ("" en motores sin edición)
    vcpus: int
    ram_gb: float
    ha: bool
    replica: bool
    hourly: float | None  # None si el catálogo tiene el flavor pero no el precio
    version: str = ""    # "2014" cuando el código fija la versión del motor


_SIZE_RE = re.compile(r"^(\d+x|x)?large$|^medium$|^small$")
_VERSION_RE = re.compile(r"^\d{4}$")


@dataclass
class EleccionRds:
    flavor: RdsFlavor | None
    motivo: str = ""              # por qué no se pudo, cuando flavor es None
    notas: list[str] = field(default_factory=list)


def parse_flavor(name: str, vcpus: int, ram_gb: float, hourly: float | None) -> RdsFlavor | None:
    """`rds.mssql.spec.x1.se.xlarge.4.ha` → RdsFlavor. None si no es un código
    de instancia (el storage es `rds.storage.*` o `rds.<motor>.volume.*`)."""
    partes = name.split(".")
    if len(partes) < 4 or partes[0] != "rds" or "storage" in partes or "volume" in partes:
        return None
    engine, resto = partes[1], partes[2:]
    ha = replica = False
    if resto and resto[-1] in ("ha", "rr"):
        ha, replica = resto[-1] == "ha", resto[-1] == "rr"
        resto = resto[:-1]
    license = "byol" if "byol" in resto else "spec"
    edition = next((t for t in resto if t in ("web", "se", "ee")), "")
    version = next((t for t in resto if _VERSION_RE.match(t)), "")
    # La familia es el segmento que queda antes del tamaño una vez sacados
    # licencia, edición y versión; el ratio ("4" en xlarge.4) es numérico.
    tier = next((t for t in resto
                 if t not in ("spec", "byol", "web", "se", "ee") and not _VERSION_RE.match(t)
                 and not _SIZE_RE.match(t) and not t.isdigit()), "")
    return RdsFlavor(
        name=name, engine=engine, license=license, tier=tier, edition=edition,
        vcpus=int(vcpus), ram_gb=float(ram_gb), ha=ha, replica=replica, hourly=hourly,
        version=version,
    )


def catalogo(region: str) -> list[RdsFlavor]:
    """Flavors de RDS de la región, desde el catálogo local."""
    from . import bss_catalog

    out = []
    for name, vcpus, ram_gb, hourly in bss_catalog.load_rds_flavors(region=region):
        f = parse_flavor(name, vcpus, ram_gb, hourly)
        if f is not None:
            out.append(f)
    return out


def motor(valor: str | None) -> str | None:
    """Normaliza el motor. None si no se reconoce."""
    return _MOTORES.get((valor or "").strip().lower()) or None


def motor_desde_texto(texto: str) -> str | None:
    """Motor mencionado en un label de bill ("RDS PostgreSQL Multi-AZ")."""
    t = (texto or "").lower()
    for alias, seg in _MOTORES.items():
        if len(alias) > 2 and alias in t:
            return seg
    return None


def resolve(region: str, engine: str | None, vcpus: int | None, ram_gb: float | None,
            edition: str | None = None, ha: bool = False, license: str | None = None,
            flavors: list[RdsFlavor] | None = None) -> EleccionRds:
    """El flavor más barato que cumpla vCPU y RAM para ese motor.

    `flavors` permite inyectar el catálogo (tests); sin él se lee el de la
    región. Devuelve `EleccionRds` con `flavor=None` y un `motivo` legible
    cuando no hay con qué: el motivo termina en la nota de la línea del Excel,
    para que el lector vea POR QUÉ quedó sin precio.
    """
    seg = motor(engine)
    if seg is None:
        return EleccionRds(None, f"motor de RDS no reconocido: {engine!r} "
                                 "(esperado sqlserver, mysql o postgresql)")
    if vcpus is None or ram_gb is None:
        return EleccionRds(None, f"RDS {_MOTOR_LABEL.get(seg, seg)}: faltan vcpus y ram_gb")

    todos = catalogo(region) if flavors is None else flavors
    del_motor = [f for f in todos if f.engine == seg]
    if not del_motor:
        disponibles = sorted({_MOTOR_LABEL.get(f.engine, f.engine) for f in todos})
        return EleccionRds(None, f"sin precios de RDS for {_MOTOR_LABEL.get(seg, seg)} en el "
                                 f"catálogo de {region}"
                                 + (f" (hay: {', '.join(disponibles)})" if disponibles else ""))

    lic = _LICENCIAS.get((license or "").strip().lower(), "spec")
    ed = _EDICIONES.get((edition or "").strip().lower())
    notas: list[str] = []
    if seg == "mssql":
        if ed is None:
            ed = _EDICION_DEFAULT
            if edition:
                notas.append(f"edición {edition!r} no reconocida: se cotizó Standard")
            else:
                notas.append("edición no indicada: se cotizó Standard")
    else:
        ed = ""

    candidatos = [
        f for f in del_motor
        if f.license == lic and (not ed or f.edition == ed) and f.ha == ha and not f.replica
        and f.vcpus >= vcpus and f.ram_gb >= ram_gb
    ]
    if not candidatos:
        # Antes de decir "no hay", mirar si el tamaño existe con otra licencia
        # o edición: en Dublín SQL Server es sólo BYOL y "ningún flavor cumple
        # 4 vCPU" era falso además de inútil.
        parecidos = sorted({
            (f.license, f.edition) for f in del_motor
            if f.ha == ha and not f.replica and f.vcpus >= vcpus and f.ram_gb >= ram_gb
        })
        if parecidos:
            opciones = ", ".join(
                " ".join(x for x in (_EDICION_LABEL.get(e, e), "BYOL" if li == "byol" else "")
                         if x) or "licencia incluida"
                for li, e in parecidos)
            return EleccionRds(None, f"RDS {_MOTOR_LABEL.get(seg, seg)}"
                                     f"{' ' + _EDICION_LABEL[ed] if ed else ''}"
                                     f"{' BYOL' if lic == 'byol' else ' con licencia incluida'} "
                                     f"no está en {region}; para {vcpus} vCPU / {ram_gb:g} GB "
                                     f"hay: {opciones} (pasá edition/license)")
        tope = max(del_motor, key=lambda f: (f.vcpus, f.ram_gb))
        return EleccionRds(None, f"ningún flavor de RDS {_MOTOR_LABEL.get(seg, seg)}"
                                 f"{' ' + _EDICION_LABEL[ed] if ed else ''}"
                                 f"{' HA' if ha else ''}{' BYOL' if lic == 'byol' else ''} "
                                 f"cumple {vcpus} vCPU / {ram_gb:g} GB en {region} "
                                 f"(máximo del catálogo: {tope.vcpus} vCPU / {tope.ram_gb:g} GB)")

    # Sin precio conocido el flavor va último: preferimos cotizar con cifra.
    # A igual precio, el código sin versión fijada (sirve para cualquier
    # versión del motor) y después el nombre, para que la elección sea estable.
    elegido = min(candidatos, key=lambda f: (f.hourly if f.hourly is not None else float("inf"),
                                             f.vcpus, f.ram_gb, bool(f.version), f.name))
    if elegido.vcpus > vcpus or elegido.ram_gb > ram_gb:
        notas.append(f"pedido {vcpus} vCPU / {ram_gb:g} GB → {elegido.vcpus} vCPU / "
                     f"{elegido.ram_gb:g} GB (no hay un flavor exacto)")
    if elegido.tier != "x1":
        # Mismo vCPU/RAM en dedicado (x1) sale más caro; si el lector quiere
        # dedicado, la nota le dice cuánto.
        x1 = min((f for f in candidatos if f.tier == "x1" and f.vcpus == elegido.vcpus
                  and f.ram_gb == elegido.ram_gb and f.hourly is not None),
                 key=lambda f: f.hourly, default=None)
        if x1 is not None:
            notas.append(f"familia {elegido.tier}; dedicado {x1.name} sale {x1.hourly:.3f} USD/h")
    return EleccionRds(elegido, notas=notas)


# Storage por defecto según motor: el catálogo tiene un volumen por motor y
# el precio difiere (SQL Server paga el doble por GB que MySQL/PG). Cloud SSD
# es el tipo base en los tres; `.ha` lo duplica porque el standby lo replica.
_STORAGE_DEFAULT = {"mssql": "rds.storage.ssd", "mysql": "rds.mysql.volume.cloudssd",
                    "pg": "rds.pg.volume.cloudssd", "mariadb": "rds.storage.ssd"}


def storage_spec(engine: str | None, ha: bool) -> str:
    """Spec de storage por defecto para el motor (SQL Server si no se sabe)."""
    base = _STORAGE_DEFAULT.get(motor(engine) or "", "rds.storage.ssd")
    return f"{base}.ha" if ha else base
