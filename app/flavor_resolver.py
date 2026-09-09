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
from typing import Any

logger = logging.getLogger(__name__)

# --- Clasificación de familias (ecsperformancetype de la API de ECS) --------
# Cómputo general con vCPU dedicada: acá se busca el más barato.
PERF_GENERAL = {"normal", "computingv3", "computingv3_c6ne"}

# Dedicadas pero especializadas: sirven si el pedido las pide (mucha RAM, mucho
# I/O). Se ofrecen como alternativa, nunca como elección por defecto.
PERF_ESPECIALIZADA = {"highmem", "highio", "advanced_smb"}

# vCPU no dedicada. Nunca se elige sola: el precio no es comparable.
PERF_BURSTABLE = {"entry", "entry_smb"}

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
_cache: dict[str, tuple[float, list["FlavorSpec"]]] = {}


@dataclass(frozen=True)
class FlavorSpec:
    name: str
    vcpus: int
    ram_gb: float
    perf_type: str | None = None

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


def list_flavors(region: str, client: Any = None) -> list[FlavorSpec]:
    """Flavors de la región con sus vCPU/RAM reales. Cacheado por TTL.

    La lista no cambia seguido y son ~470 entradas por región: pedirla en cada
    cotización sería una llamada de más por cada pregunta del agente.
    """
    ahora = time.monotonic()
    hit = _cache.get(region)
    if hit and ahora - hit[0] < _TTL_SEGUNDOS:
        return hit[1]

    c = client or _ecs_client(region)

    from huaweicloudsdkecs.v2 import ListFlavorsRequest

    resp = c.list_flavors(ListFlavorsRequest())
    out: list[FlavorSpec] = []
    for f in getattr(resp, "flavors", None) or []:
        try:
            out.append(FlavorSpec(name=f.name, vcpus=int(f.vcpus),
                                  ram_gb=int(f.ram) / 1024.0,
                                  perf_type=_perf_type(f)))
        except (TypeError, ValueError):
            continue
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
            max_alternativas: int = 3) -> Resolucion:
    """El flavor más barato que cumpla vCPU y RAM, cediendo de a un paso.

    Se prueban criterios en orden y se corta en el primero que da algo. El orden
    importa porque cada paso afloja una condicion distinta, y cual se aflojo hay
    que poder decirlo:

      1. exacto, computo general        <- lo ideal
      2. exacto, familia especializada  <- 4 vCPU con 2 GB solo existe en la
                                           linea SMB: ninguna familia s/c baja
                                           de 1 GB por vCPU
      3. cubre lo pedido, computo general
      4. cubre lo pedido, especializada

    Las burstable (`entry`, `entry_smb`) no entran en ningun paso: su vCPU no es
    dedicada, asi que su precio no es comparable. Aparecen en `descartados` con
    el motivo, para que quien cotiza sepa que existen y decida.
    """
    if vcpus <= 0 or ram_gb <= 0:
        raise FlavorError("vCPU and RAM must be greater than 0")

    todos = list_flavors(region, client=ecs_client)
    if not todos:
        raise FlavorError(f"the ECS API returned no flavors for {region}")

    no_burstable = [f for f in todos if f.perf_type not in PERF_BURSTABLE]
    res = Resolucion()

    ESTRATEGIAS = [
        (True, PERF_GENERAL, None),
        (True, PERF_GENERAL | PERF_ESPECIALIZADA,
         "No general-computing flavor has exactly {v} vCPU / {r:g} GB in {reg} — "
         "that CPU/RAM ratio only exists in specialised families."),
        (False, PERF_GENERAL,
         "No flavor has exactly {v} vCPU / {r:g} GB in {reg}; quoted the smallest "
         "general-computing one that covers it."),
        (False, PERF_GENERAL | PERF_ESPECIALIZADA,
         "No general-computing flavor covers {v} vCPU / {r:g} GB in {reg}; quoted "
         "the smallest specialised one that does."),
    ]

    elegidos: list[FlavorSpec] = []
    nota: str | None = None
    exacto = True
    for es_exacto, permitidas, aviso in ESTRATEGIAS:
        cand = [f for f in no_burstable
                if f.perf_type in permitidas and _cumple(f, vcpus, ram_gb, es_exacto)]
        if not cand:
            continue
        if not es_exacto:
            # El mas chico que alcanza: primero vCPU, despues RAM.
            menor = min((f.vcpus, f.ram_gb) for f in cand)
            cand = [f for f in cand if (f.vcpus, f.ram_gb) == menor]
        elegidos, nota, exacto = cand, aviso, es_exacto
        break

    if not elegidos:
        raise FlavorError(
            f"no flavor in {region} with dedicated vCPU has at least {vcpus} vCPU "
            f"and {ram_gb:g} GB"
        )
    res.exacto = exacto
    if nota:
        res.notas.append(nota.format(v=vcpus, r=ram_gb, reg=region))

    # Se cotizan juntos los elegidos y lo descartado por familia, para poder
    # mostrar contra que compitio el ganador.
    descartables = [f for f in todos
                    if f not in elegidos and _cumple(f, vcpus, ram_gb, exacto)]
    precios = _precios([f.name for f in elegidos + descartables], region, os_type,
                       client=client)

    def con_precio(fs: list[FlavorSpec]) -> list[Candidato]:
        out = [Candidato(flavor=f, hourly=precios[f.name][0],
                         currency=precios[f.name][1],
                         error=precios[f.name][2]) for f in fs]
        return sorted(out, key=lambda c: (c.hourly is None, c.hourly or 0.0,
                                          -c.flavor.generacion, c.flavor.name))

    ganadores = [c for c in con_precio(elegidos) if c.hourly is not None]
    if not ganadores:
        raise FlavorError(
            f"no candidate flavor for {vcpus} vCPU / {ram_gb:g} GB in {region} "
            f"could be priced by BSS"
        )
    res.elegido = ganadores[0]
    res.alternativas = ganadores[1:1 + max_alternativas]

    res.descartados = [c for c in con_precio(descartables) if c.hourly is not None
                       ][:max_alternativas]
    for c in res.descartados:
        if c.hourly is not None and res.elegido.hourly is not None \
                and c.hourly < res.elegido.hourly:
            res.notas.append(
                f"{c.flavor.name} is cheaper ({c.hourly} vs {res.elegido.hourly}/h) "
                f"but was not chosen: {c.flavor.salvedad}."
            )
    return res
