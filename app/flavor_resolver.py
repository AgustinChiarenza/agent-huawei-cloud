"""De "2 GB y 4 vCPU" al flavor de ECS que conviene.

Quien cotiza no habla en códigos: dice "3 máquinas de 4 vCPU con 2 GB". El
código de flavor (`s6.large.2`, `x0.4u.2g`) es una convención de Huawei que no
tiene por qué saberse, y adivinar los vCPU/RAM parseando el nombre es
justamente eso: adivinar. Los specs salen de la API de ECS, que los declara.

La regla es "el más barato que cumpla", pero aplicada sin criterio cotiza mal.
Medido contra la cuenta real en la-south-2 para 2 vCPU / 4 GB:

    t7.large.2    0.0096/h      entry_smb    <- 5.6x mas barato que s6
    t6.large.2    0.038/h       entry
    x0.2u.4g      0.046/h       advanced_smb
    s6.large.2    0.054/h       normal
    c6.large.2    0.076/h       computingv3

El más barato es `t7`, y no sirve: la familia `t` es burstable —una fracción de
vCPU con créditos, no 4 vCPU dedicadas— así que cotizarla como equivalente da un
número que no se puede sostener frente al cliente. Por eso "más barato" se busca
DENTRO de las familias de cómputo general dedicado, y lo demás se ofrece aparte,
dicho: barato y con la salvedad escrita, no barato y callado.

La clasificación sale de `ecsperformancetype` (os_extra_specs de la API), no de
la letra del nombre.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

logger = logging.getLogger(__name__)

# --- Clasificación de familias (ecsperformancetype de la API de ECS) --------
# Cómputo general: acá se busca el más barato. Incluye Flexus (advanced_smb)
# porque el usuario estandarizó en x0 — es la familia default para cotizar.
PERF_GENERAL = {"normal", "computingv3", "computingv3_c6ne", "advanced_smb"}

# Dedicadas pero especializadas: sirven si el pedido las pide (mucha RAM, mucho
# I/O). Se ofrecen como alternativa, nunca como elección por defecto.
PERF_ESPECIALIZADA = {"highmem", "highio"}

# vCPU no dedicada (T flavors). No se cotiza: el usuario pidió solo Flexus (x0).
PERF_BURSTABLE = {"entry", "entry_smb"}

# Con GPU adosada. Queda FUERA de las estrategias normales a propósito: nadie
# que pide 4 vCPU y 16 GB quiere pagar una T4 que no va a usar. Sólo entra si el
# que cotiza lo pide explícito con `gpu=True`, y entonces es el único set que se
# considera —un pedido de GPU resuelto con cómputo general no es equivalencia,
# es otra máquina—. Antes no existía: una g4dn.xlarge de AWS (4 vCPU, 16 GB,
# NVIDIA T4) caía en x0.4u.16g y se cotizaba a USD 75.92/mes en vez de los
# USD 383.98 de la g6.xlarge.4, sin que nada avisara que la GPU no estaba.
PERF_GPU = {"gpu"}

# En inglés porque estas frases se muestran tal cual: en la UI, en la respuesta
# del chat y en la planilla de Excel. El resto del módulo comenta en castellano.
_MOTIVO = {
    "entry": "burstable — the vCPU is not dedicated, so it performs differently",
    "entry_smb": "burstable — the vCPU is not dedicated, so it performs differently",
    "advanced_smb": "SMB line, not dedicated general computing",
    "highmem": "memory optimised",
    "highio": "I/O optimised",
    "gpu": "GPU attached",
    "saphana": "certified for SAP HANA",
    "kunpeng_computing": "Kunpeng (ARM) processor",
}

_TTL_SEGUNDOS = 900.0
_cache: dict[str, tuple[float, list[FlavorSpec]]] = {}
_cache_lock = Lock()


@dataclass(frozen=True)
class FlavorSpec:
    name: str
    vcpus: int
    ram_gb: float
    perf_type: str | None = None
    arch: str = "x86_64"

    @property
    def family(self) -> str:
        return self.name.split(".")[0]

    @property
    def generacion(self) -> int:
        """El número de la familia: s6 -> 6, c7n -> 7, x0 -> 0.

        Sirve para desempatar: a igual precio conviene la generación más nueva,
        que corre sobre CPU más moderna. `s3.large.2` y `s6.large.2` valen los
        dos 0.054/h en la-south-2, y elegir s3 por orden alfabético sería
        entregar hardware viejo al mismo precio.
        """
        import re as _re

        m = _re.match(r"^[a-z]+(\d+)", self.family)
        return int(m.group(1)) if m else 0

    @property
    def es_general(self) -> bool:
        return self.perf_type in PERF_GENERAL

    @property
    def salvedad(self) -> str | None:
        """Por qué este flavor no es una elección directa. None si sí lo es."""
        if self.es_general:
            return None
        return _MOTIVO.get(self.perf_type or "", "specialised family")


@dataclass
class Candidato:
    flavor: FlavorSpec
    hourly: float | None = None
    currency: str | None = None
    error: str | None = None


@dataclass
class Resolucion:
    elegido: Candidato | None = None
    alternativas: list[Candidato] = field(default_factory=list)
    descartados: list[Candidato] = field(default_factory=list)
    exacto: bool = True
    notas: list[str] = field(default_factory=list)
    # Bug 3: cuando el origen es burstable, el burstable es el elegido y el
    # dedicado va acá como alternativa explícita (upgrade con vCPU dedicada).
    alternativa_dedicada: Candidato | None = None


class FlavorError(ValueError):
    """No se pudo resolver el flavor — se responde 400, no 500."""


def _ecs_client(region: str) -> Any:
    # La cuenta se chequea ANTES de importar el SDK: "no hay credenciales" es un
    # error del pedido y tiene que contestar 400 igual, esté o no el SDK.
    from . import credentials, obs_client

    creds = credentials.resolve_creds()
    if creds is None:
        raise FlavorError(
            "Resolving a flavor from vCPU/RAM needs Huawei credentials: the "
            "specs come from the ECS API. Give an explicit flavor instead, or "
            "connect an account."
        )
    from huaweicloudsdkcore.auth.credentials import BasicCredentials
    from huaweicloudsdkecs.v2 import EcsClient
    from huaweicloudsdkecs.v2.region.ecs_region import EcsRegion

    cred = BasicCredentials(creds.access_key, creds.secret_key,
                            obs_client.project_id(region))
    return (EcsClient.new_builder().with_credentials(cred)
            .with_region(EcsRegion.value_of(region)).build())


def _perf_type(f: Any) -> str | None:
    extra = getattr(f, "os_extra_specs", None)
    d = extra.to_dict() if hasattr(extra, "to_dict") else dict(extra or {})
    return d.get("ecsperformancetype")


def _arch(f: Any) -> str:
    """Arquitectura del flavor: x86_64 o aarch64 (Kunpeng/ARM).

    Viene de os_extra_specs. Si no está, se infiere del nombre: las familias
    ac/ai/ah son ARM (Kunpeng), el resto x86.
    """
    extra = getattr(f, "os_extra_specs", None)
    d = extra.to_dict() if hasattr(extra, "to_dict") else dict(extra or {})
    cpuarch = d.get("cpuarch") or d.get("hw:cpuarchitecture") or ""
    if cpuarch:
        return "aarch64" if "arm" in cpuarch.lower() or "aarch" in cpuarch.lower() else "x86_64"
    # Inferencia por nombre. Las familias Kunpeng (ARM) de Huawei empiezan con
    # `k` (kc1, kc2, km1, ki1, kg2, kai1s). `ac7`/`ac8` son "General
    # computing-plus" con AMD EPYC — x86. Clasificarlas como ARM hacía que el
    # Excel le dijera al cliente que su servidor x86 iba a un ARM.
    name = (getattr(f, "name", "") or "").lower()
    family = name.split(".")[0] if name else ""
    if family.startswith("k"):
        return "aarch64"
    return "x86_64"


def list_flavors(region: str, client: Any = None) -> list[FlavorSpec]:
    """Flavors de la región con sus vCPU/RAM reales. Cacheado por TTL.

    La lista no cambia seguido y son ~470 entradas por región: pedirla en cada
    cotización sería una llamada de más por cada pregunta del agente.

    Si hay catálogo local (data/bss_catalog.db), lee de ahí — sin llamar a la
    API de ECS. Fallback a la API si la DB no existe o está vacía.
    """
    ahora = time.monotonic()
    with _cache_lock:
        hit = _cache.get(region)
        if hit and ahora - hit[0] < _TTL_SEGUNDOS:
            return hit[1]

    # Intentar leer del catálogo local primero.
    try:
        from . import bss_catalog
        if bss_catalog.catalog_available(region=region):
            out = bss_catalog.load_flavors(region=region)
            if out:
                logger.info("Flavors desde DB local (%d)", len(out))
                with _cache_lock:
                    _cache[region] = (ahora, out)
                return out
    except Exception as e:  # noqa: BLE001 — si la DB falla, fallback a la API
        logger.debug("catalog DB no disponible: %s", e)

    c = client or _ecs_client(region)

    from huaweicloudsdkecs.v2 import ListFlavorsRequest

    resp = c.list_flavors(ListFlavorsRequest())
    out: list[FlavorSpec] = []
    for f in getattr(resp, "flavors", None) or []:
        try:
            out.append(FlavorSpec(name=f.name, vcpus=int(f.vcpus),
                                  ram_gb=int(f.ram) / 1024.0,
                                  perf_type=_perf_type(f),
                                  arch=_arch(f)))
        except (TypeError, ValueError):
            continue
    with _cache_lock:
        _cache[region] = (ahora, out)
    return out


def _cumple(f: FlavorSpec, vcpus: int, ram_gb: float, exacto: bool) -> bool:
    if exacto:
        return f.vcpus == vcpus and abs(f.ram_gb - ram_gb) < 0.01
    return f.vcpus >= vcpus and f.ram_gb >= ram_gb - 0.01


def _precios(nombres: list[str], region: str, os_type: str,
             client: Any = None) -> dict[str, tuple[float | None, str | None, str | None]]:
    """Precio horario de cada candidato: {nombre: (hourly, moneda, error)}.

    Va por `rate_on_demand`, así que hereda el rateo línea por línea: un flavor
    que la región no venda queda con su motivo y no tumba a los demás.
    """
    from .quote_pricing import QuoteLine, rate_on_demand
    from .quote_service import OS_SUFFIX

    sufijo = OS_SUFFIX.get(os_type, ".linux")
    lines = [QuoteLine(kind="ecs", spec=f"{n}{sufijo}", region=region, qty=1)
             for n in nombres]
    rate_on_demand(lines, region, client=client)
    return {n: (ln.unit_price, ln.currency, ln.error)
            for n, ln in zip(nombres, lines, strict=True)}


def resolve(region: str, vcpus: int, ram_gb: float, os_type: str = "linux",
            client: Any = None, ecs_client: Any = None,
            max_alternativas: int = 3,
            source_burstable: bool = False,
            gpu: bool = False) -> Resolucion:
    """El flavor más barato que cumpla vCPU y RAM, comparando entre todos los pasos.

    Se prueban cuatro criterios (exacto/cubre × general/especializada) y se
    juntan los candidatos de todos: el más barato que cumple puede venir de un
    paso posterior. Caso real (la-south-2, 16 vCPU / 122 GB): "cubre, general"
    da ac8.8xlarge.4 (32 vCPU, USD 759) y "cubre, especializada" da
    m6.4xlarge.8 (16 vCPU, USD 660) — antes se cortaba en el primero y entregaba
    32 vCPU al 13% más caro. Ahora se comparan y gana m6.

    Cada candidato recuerda de qué paso vino, para poder escribir la salvedad
    que corresponde (si fue exacto o si sobredimensiona, si es general o
    especializada).

    Bug 3: si `source_burstable=True`, el origen ES burstable (t2/t3/t4g/flex).
    Reemplazarlo por vCPU dedicada es un upgrade encubierto, no equivalencia.
    El burstable es el elegido y el dedicado va como `alternativa_dedicada`.

    Las burstable (`entry`, `entry_smb`) que no son elegidas van a
    `descartados` con el motivo, para que quien cotiza sepa que existen.

    `gpu=True` restringe la búsqueda a las familias con GPU y no cae a cómputo
    general si no hay ninguna que cumpla: tira `FlavorError`. Entregar un flavor
    sin GPU para un pedido con GPU es cambiar la máquina, y el precio sale un
    quinto, así que el error es más barato que el silencio. En el catálogo
    actual las familias GPU existen sólo en la-south-2, de modo que el pedido
    también fija la región.
    """
    if vcpus <= 0 or ram_gb <= 0:
        raise FlavorError("vCPU and RAM must be greater than 0")

    todos = list_flavors(region, client=ecs_client)
    if not todos:
        raise FlavorError(f"the ECS API returned no flavors for {region}")

    no_burstable = [f for f in todos if f.perf_type not in PERF_BURSTABLE]
    res = Resolucion()

    if gpu:
        # Un solo set y sin fallback: si no hay GPU que cumpla, el llamador se
        # tiene que enterar. Igual se prueba exacto antes que "cubre", para no
        # entregar una T4 de 32 vCPU cuando alcanza la de 8.
        ESTRATEGIAS = [(True, PERF_GPU), (False, PERF_GPU)]
    else:
        ESTRATEGIAS = [
            (True, PERF_GENERAL),
            (True, PERF_GENERAL | PERF_ESPECIALIZADA),
            (False, PERF_GENERAL),
            (False, PERF_GENERAL | PERF_ESPECIALIZADA),
        ]

    # Juntar candidatos de TODOS los pasos, no sólo del primero que da algo.
    # Cada candidato recuerda de qué paso vino (es_exacto) para poder escribir
    # la salvedad que corresponde al ganador. Un flavor puede aparecer en varios
    # pasos; gana el paso de mayor prioridad (el primero en ESTRATEGIAS), que es
    # el que tiene la información más precisa sobre por qué se lo consideró.
    vistos: dict[str, tuple[FlavorSpec, bool]] = {}
    for es_exacto, permitidas in ESTRATEGIAS:
        cand = [f for f in no_burstable
                if f.perf_type in permitidas and _cumple(f, vcpus, ram_gb, es_exacto)]
        if not cand:
            continue
        if not es_exacto:
            # El mas chico que alcanza: primero vCPU, despues RAM.
            menor = min((f.vcpus, f.ram_gb) for f in cand)
            cand = [f for f in cand if (f.vcpus, f.ram_gb) == menor]
        for f in cand:
            if f.name not in vistos:
                vistos[f.name] = (f, es_exacto)

    if gpu and not vistos:
        # Cortamos acá y no en el chequeo de abajo: ese mira si hay alguna
        # burstable que cumpla y, si la hay, deja seguir. Para un pedido con GPU
        # eso terminaba en el error de "no pudo precificar", que manda a mirar
        # BSS cuando el problema es que la región no tiene GPU.
        raise FlavorError(
            f"no GPU flavor in {region} with at least {vcpus} vCPU "
            f"and {ram_gb:g} GB"
        )

    if not vistos and not [f for f in todos
                           if f.perf_type in PERF_BURSTABLE and _cumple(f, vcpus, ram_gb, False)]:
        raise FlavorError(
            f"no flavor in {region} with at least {vcpus} vCPU "
            f"and {ram_gb:g} GB"
        )

    elegidos = [v[0] for v in vistos.values()]
    # Las burstable que cumplen — siempre las buscamos, para tener la opción.
    # Con `gpu` no: una burstable no es alternativa de una GPU ni como opción a
    # mirar, y ofrecerla como "más barata" invita a elegir otra máquina.
    descartables = [] if gpu else [
        f for f in todos
        if f.perf_type in PERF_BURSTABLE and _cumple(f, vcpus, ram_gb, False)]

    precios = _precios([f.name for f in elegidos + descartables], region, os_type,
                       client=client)

    def con_precio(fs: list[FlavorSpec]) -> list[Candidato]:
        out = [Candidato(flavor=f, hourly=precios[f.name][0],
                         currency=precios[f.name][1],
                         error=precios[f.name][2]) for f in fs]
        return sorted(out, key=lambda c: (c.hourly is None, c.hourly or 0.0,
                                          -c.flavor.generacion, c.flavor.name))

    ganadores = [c for c in con_precio(elegidos) if c.hourly is not None]
    burstable_cands = [c for c in con_precio(descartables) if c.hourly is not None]

    # Bug 3: si el origen es burstable, el burstable es el elegido y el
    # dedicado va como alternativa_dedicada (upgrade con vCPU dedicada).
    if source_burstable and burstable_cands:
        res.elegido = burstable_cands[0]
        # exacto sólo si el burstable matchea exacto los vCPU/RAM pedidos.
        # Un t3.medium (2 vCPU, 4 GB) cubre un pedido de 1 vCPU 2 GB pero no
        # es exacto — marcarlo como exacto es mentir y confunde al usuario.
        f = res.elegido.flavor
        res.exacto = (f.vcpus == vcpus and abs(f.ram_gb - ram_gb) < 0.01)
        res.notas.append(
            f"Source instance is burstable — quoted the burstable equivalent "
            f"{res.elegido.flavor.name} ({res.elegido.hourly}/h). A dedicated "
            f"vCPU option is offered as an upgrade alternative."
        )
        if ganadores:
            res.alternativa_dedicada = ganadores[0]
            if res.elegido.hourly is not None and ganadores[0].hourly is not None:
                from .quote_pricing import HOURS_PER_MONTH
                diff = round((ganadores[0].hourly - res.elegido.hourly) * HOURS_PER_MONTH, 2)
                res.notas.append(
                    f"Dedicated upgrade: {ganadores[0].flavor.name} at "
                    f"{ganadores[0].hourly}/h (+{diff}/month)."
                )
        res.alternativas = burstable_cands[1:1 + max_alternativas]
        res.descartados = ganadores[1:1 + max_alternativas]
        return res

    if not ganadores:
        raise FlavorError(
            f"no candidate flavor for {vcpus} vCPU / {ram_gb:g} GB in {region} "
            f"could be priced by BSS"
        )
    res.elegido = ganadores[0]
    res.alternativas = ganadores[1:1 + max_alternativas]

    # La salvedad y el flag exacto vienen del paso que aportó al ganador.
    _, exacto_g = vistos[res.elegido.flavor.name]
    res.exacto = exacto_g
    # Nota: por qué se eligió este flavor y no el ideal. La salvedad del flavor
    # (SMB, highmem, etc.) ya va aparte en el Excel; acá va el motivo de la
    # selección: si no hubo exacto, si se sobredimensiona, si se eligió
    # especializada siendo más barata que la general.
    hay_general_exacto = any(v[1] and v[0].es_general for v in vistos.values())
    hay_general_cubre = any(not v[1] and v[0].es_general for v in vistos.values())
    if not exacto_g and res.elegido.flavor.es_general:
        res.notas.append(
            f"No exact match for {vcpus} vCPU / {ram_gb:g} GB in {region}; "
            f"quoted the smallest general-computing one that covers it."
        )
    elif not exacto_g:
        if hay_general_cubre:
            res.notas.append(
                f"No exact match for {vcpus} vCPU / {ram_gb:g} GB in {region}; "
                f"quoted a specialised family that covers it and is cheaper "
                f"than the general-computing option."
            )
        else:
            res.notas.append(
                f"No general-computing flavor covers {vcpus} vCPU / "
                f"{ram_gb:g} GB in {region}; quoted the smallest specialised "
                f"one that does."
            )
    elif not res.elegido.flavor.es_general:
        if hay_general_exacto:
            res.notas.append(
                f"Chose a specialised family for {vcpus} vCPU / {ram_gb:g} GB "
                f"in {region}: cheaper than the general-computing option."
            )
        else:
            res.notas.append(
                f"No general-computing flavor has exactly {vcpus} vCPU / "
                f"{ram_gb:g} GB in {region} — that CPU/RAM ratio only exists "
                f"in specialised families."
            )
    # Si el elegido sobredimensiona (más vCPU o más RAM que lo pedido), que quede
    # dicho: es la diferencia entre "cotizá 32 vCPU" y "cotizá 32 vCPU porque no
    # hay 16".
    if res.elegido.flavor.vcpus > vcpus or res.elegido.flavor.ram_gb > ram_gb + 0.01:
        res.notas.append(
            f"asked {vcpus} vCPU / {ram_gb:g} GB — quoted "
            f"{res.elegido.flavor.vcpus} vCPU / {res.elegido.flavor.ram_gb:g} GB"
        )

    res.descartados = burstable_cands[:max_alternativas]
    for c in res.descartados:
        if c.hourly is not None and res.elegido.hourly is not None \
                and c.hourly < res.elegido.hourly:
            res.notas.append(
                f"{c.flavor.name} is cheaper ({c.hourly} vs {res.elegido.hourly}/h) "
                f"but was not chosen: {c.flavor.salvedad}."
            )
    return res


def _breve(c: Candidato) -> dict:
    d: dict[str, Any] = {"flavor": c.flavor.name, "vcpus": c.flavor.vcpus,
                         "ram_gb": round(c.flavor.ram_gb, 2), "hourly": c.hourly}
    if c.currency:
        d["currency"] = c.currency
    if c.flavor.salvedad:
        d["salvedad"] = c.flavor.salvedad
    return d


def resumen(r: Resolucion) -> dict:
    """Cómo se eligió el flavor, en un dict serializable.

    Esto lo leen tres consumidores distintos (la ruta HTTP, la herramienta del
    agente y el cotizador de flota) y cada uno tenía su propia copia del
    serializador, con claves que se fueron separando. Una sola versión para que
    `anotar_flavor` y quien lea `flavor_choice` encuentren siempre las mismas
    claves. Las claves van en castellano porque el modelo del agente las lee
    como parte de su respuesta; la API HTTP las traduce con `en_ingles`.

    Se llama después de comprobar que hay un `elegido`: sin él no hay nada
    que contar (los tres consumidores ya respondieron con error).
    """
    return {
        "elegido": _breve(r.elegido),
        "alternativas": [_breve(c) for c in r.alternativas],
        "descartados_por_familia": [_breve(c) for c in r.descartados],
        "coincidencia_exacta": r.exacto,
        "notas": list(r.notas),
    }


# quote.js lee chosen/alternatives/rejected/exact/notes y, por candidato, caveat.
_CLAVES_EN = {"elegido": "chosen", "alternativas": "alternatives",
              "descartados_por_familia": "rejected", "coincidencia_exacta": "exact",
              "notas": "notes"}


def en_ingles(eleccion: dict) -> dict:
    """La misma elección con las claves que espera el front (ver `_CLAVES_EN`)."""
    def cand(d: dict) -> dict:
        return {("caveat" if k == "salvedad" else k): v for k, v in d.items()}

    out: dict[str, Any] = {}
    for k, v in eleccion.items():
        k_en = _CLAVES_EN.get(k, k)
        if k == "elegido":
            out[k_en] = cand(v)
        elif k in ("alternativas", "descartados_por_familia"):
            out[k_en] = [cand(c) for c in v]
        else:
            out[k_en] = v
    return out
