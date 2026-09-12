"""
Validación de región ANTES de tocar BSS o Terraform.

El modelo, obligado por el schema de las tools, inventa regiones: `sa-east-1`
(que es de AWS), `sa-brazil-1` mezclada con `la-south-2` en la misma cotización,
o "Santiago" como código. Cada una de esas terminaba en una llamada a BSS que
respondía 400 con un mensaje críptico, o en un `terraform init` de 40 segundos
que fallaba en el provider. Acá se corta antes, con un mensaje que trae la
región correcta cuando se puede adivinar.

La lista de regiones válidas sale de los registros estáticos del SDK (es lo
que el SDK sabe firmar), unida a las que la cuenta conectada tiene habilitadas
(RMS/IAM, ya cacheadas en `obs_client`). Si la cuenta trae una región que el
SDK no lista —pasa con regiones nuevas— igual se acepta: la cuenta manda.
"""
from __future__ import annotations

import difflib
import logging
import re

logger = logging.getLogger(__name__)

# Regiones internacionales conocidas, por si el SDK no está o está viejo. El
# registro del SDK las trae a todas y más; esto es la red de seguridad.
_REGIONES_BASE: frozenset[str] = frozenset({
    "la-south-2",        # LA-Santiago
    "sa-brazil-1",       # LA-Sao Paulo1
    "na-mexico-1",       # LA-Mexico City1
    "la-north-2",        # LA-Mexico City2
    "ap-southeast-1",    # CN-Hong Kong
    "ap-southeast-2",    # AP-Bangkok
    "ap-southeast-3",    # AP-Singapore
    "ap-southeast-4",    # AP-Jakarta
    "af-south-1",        # AF-Johannesburg
    "af-north-1",        # AF-Cairo
    "me-east-1",         # ME-Riyadh
    "tr-west-1",         # TR-Istanbul
    "eu-west-101",       # EU-Dublin
    "eu-west-0",         # EU-Paris
    "ru-moscow-1",       # RU-Moscow
    "cn-north-4",        # CN North-Beijing4
    "cn-east-3",         # CN East-Shanghai1
    "cn-south-1",        # CN South-Guangzhou
})

# Nombres de ciudad → código. Es lo que el usuario escribe ("cotizame en
# Santiago") y lo que el modelo a veces pasa tal cual en `region`.
_CIUDADES: dict[str, str] = {
    "santiago": "la-south-2", "chile": "la-south-2",
    "sao paulo": "sa-brazil-1", "são paulo": "sa-brazil-1", "brasil": "sa-brazil-1",
    "brazil": "sa-brazil-1",
    "mexico": "na-mexico-1", "méxico": "na-mexico-1", "mexico city": "na-mexico-1",
    "hong kong": "ap-southeast-1",
    "bangkok": "ap-southeast-2",
    "singapore": "ap-southeast-3", "singapur": "ap-southeast-3",
    "jakarta": "ap-southeast-4",
    "johannesburg": "af-south-1", "johannesburgo": "af-south-1",
    "cairo": "af-north-1", "el cairo": "af-north-1",
    "riyadh": "me-east-1", "riad": "me-east-1",
    "istanbul": "tr-west-1", "estambul": "tr-west-1",
    "dublin": "eu-west-101", "dublín": "eu-west-101",
    "paris": "eu-west-0", "parís": "eu-west-0",
    "moscow": "ru-moscow-1", "moscú": "ru-moscow-1",
    "beijing": "cn-north-4", "shanghai": "cn-east-3", "guangzhou": "cn-south-1",
}

# Códigos de OTRAS nubes que el modelo confunde con los de Huawei. El error
# tiene que decir "eso es AWS" y no "región inválida" a secas, porque el
# usuario que migra desde AWS ve el código de su factura y no sabe que no aplica.
_CODIGOS_AJENOS: dict[str, str] = {
    "sa-east-1": "sa-brazil-1",        # AWS São Paulo
    "us-east-1": "", "us-east-2": "", "us-west-1": "", "us-west-2": "",
    "eu-west-1": "eu-west-101",        # AWS Irlanda → Dublin
    "eu-central-1": "",
    "ap-south-1": "",                  # AWS Mumbai (Huawei no tiene)
    "ap-northeast-1": "", "ap-northeast-2": "",
    "ap-east-1": "ap-southeast-1",     # AWS Hong Kong
    "me-south-1": "me-east-1",         # AWS Bahréin → Riad
    # `af-south-1` existe en las dos nubes: no va acá, pasa como válida.
}

_RE_CODIGO = re.compile(r"^[a-z]{2}-[a-z]+-\d{1,3}$")


class RegionInvalida(ValueError):
    """Región que no existe en Huawei Cloud. `sugerencias` trae las candidatas."""

    def __init__(self, region: str, sugerencias: list[str], motivo: str = ""):
        self.region = region
        self.sugerencias = sugerencias
        self.motivo = motivo
        super().__init__(self._mensaje())

    def _mensaje(self) -> str:
        msg = f"Región inválida: `{self.region}`."
        if self.motivo:
            msg += f" {self.motivo}"
        if self.sugerencias:
            msg += " ¿Quisiste decir " + " / ".join(f"`{s}`" for s in self.sugerencias) + "?"
        else:
            msg += " Usá un código de región de Huawei Cloud (p. ej. `la-south-2` para Santiago)."
        return msg


def _regiones_del_sdk() -> set[str]:
    """Códigos que los SDK de ECS/EVS/VPC saben firmar. Import perezoso: en
    tests sin SDK no hay que romper, y la unión de varios servicios cubre las
    regiones que un SDK lista y otro todavía no."""
    out: set[str] = set()
    for mod, cls in (
        ("huaweicloudsdkecs.v2.region.ecs_region", "EcsRegion"),
        ("huaweicloudsdkevs.v2.region.evs_region", "EvsRegion"),
        ("huaweicloudsdkvpc.v2.region.vpc_region", "VpcRegion"),
    ):
        try:
            m = __import__(mod, fromlist=[cls])
            out.update(getattr(m, cls).static_fields.keys())
        except Exception:  # noqa: BLE001 — sin ese SDK se sigue con los demás
            continue
    return out


_cache_sdk: set[str] | None = None


def regiones_conocidas() -> set[str]:
    """Base + SDK. Se calcula una vez: los registros del SDK no cambian en runtime."""
    global _cache_sdk
    if _cache_sdk is None:
        _cache_sdk = set(_REGIONES_BASE) | _regiones_del_sdk()
    return set(_cache_sdk)


def _regiones_de_la_cuenta() -> set[str]:
    """Las que la cuenta conectada tiene habilitadas. Sin cuenta, vacío: la
    validación no depende de estar logueado."""
    try:
        from . import obs_client

        return set(obs_client.regiones_de_la_cuenta())
    except Exception:  # noqa: BLE001 — sin creds o sin red: no aporta, no rompe
        return set()


def normalizar(region: str) -> str:
    """Código en minúsculas y sin espacios. `"LA-South-2 "` → `"la-south-2"`."""
    return (region or "").strip().lower()


def sugerencias(region: str) -> list[str]:
    """Candidatas para una región que no existe, en orden de confianza:
    ciudad nombrada > código de otra nube con equivalente > parecido textual."""
    r = normalizar(region)
    if not r:
        return []
    if r in _CIUDADES:
        return [_CIUDADES[r]]
    for ciudad, codigo in _CIUDADES.items():
        if ciudad in r:
            return [codigo]
    ajeno = _CODIGOS_AJENOS.get(r)
    if ajeno:
        return [ajeno]
    return difflib.get_close_matches(r, sorted(regiones_conocidas()), n=3, cutoff=0.6)


def validar(region: str) -> str:
    """Devuelve el código normalizado o levanta `RegionInvalida`.

    Orden: cuenta conectada (manda, aunque el SDK no la liste) > SDK/base >
    error con sugerencias. Los códigos de otras nubes se detectan aparte para
    que el mensaje explique por qué no aplican.
    """
    r = normalizar(region)
    if not r:
        raise RegionInvalida(region, [], "No se indicó región.")
    if r in _regiones_de_la_cuenta() or r in regiones_conocidas():
        return r
    if r in _CODIGOS_AJENOS:
        equiv = _CODIGOS_AJENOS[r]
        raise RegionInvalida(
            region, [equiv] if equiv else [],
            "Ese código es de otra nube (AWS), no de Huawei Cloud.",
        )
    motivo = "" if _RE_CODIGO.match(r) else "No tiene forma de código de región."
    raise RegionInvalida(region, sugerencias(region), motivo)


def es_valida(region: str) -> bool:
    try:
        validar(region)
    except RegionInvalida:
        return False
    return True


# El provider de Terraform lleva la región como `region = "xx-yyy-N"`. Se busca
# en cualquier .tf: en el provider, en `variable "region"` o hardcodeada.
_RE_REGION_HCL = re.compile(r'\bregion\s*=\s*"([^"]+)"')
# …o como default de `variable "region"`, que es como la generan los módulos.
_RE_VAR_REGION_HCL = re.compile(r'variable\s+"region"\s*\{[^}]*?default\s*=\s*"([^"]+)"', re.S)


def regiones_en_hcl(files: dict[str, str]) -> set[str]:
    """Regiones literales que aparecen en un set de archivos .tf. Las que son
    referencias (`var.region`) no se ven acá y las resuelve Terraform."""
    out: set[str] = set()
    for contenido in files.values():
        for rx in (_RE_REGION_HCL, _RE_VAR_REGION_HCL):
            for m in rx.finditer(contenido or ""):
                out.add(m.group(1))
    return out


def validar_hcl(files: dict[str, str]) -> list[str]:
    """Errores de región en un set de .tf. Lista vacía = todo bien."""
    errores: list[str] = []
    for r in sorted(regiones_en_hcl(files)):
        try:
            validar(r)
        except RegionInvalida as e:
            errores.append(str(e))
    return errores
