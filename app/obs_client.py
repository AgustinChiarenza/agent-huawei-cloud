"""
Capa de acceso a las APIs de Huawei Cloud para observabilidad en tiempo real.

Construye clientes del Huawei Cloud Python SDK (CES, ECS, RDS, ELB, VPC, IAM)
usando el AK/SK + región del login (ver `credentials.py`). No persiste nada:
cada llamada vive contra la API live de la cuenta del usuario.

Diseño:
  - `require_creds()` → lee el singleton de `credentials` y arranca si falta.
  - `project_id(region)` → resuelve el project_id vía IAM Keystone (cacheado en
    memoria por (cuenta, región); el SDK lo necesita para casi todos los
    servicios). La dimensión de cuenta es OBLIGATORIA: sin ella el primer
    tenant que resuelve una región le presta su project_id a todos los demás.
  - `client(service)` → devuelve un cliente SDK listo para usar, por servicio.

Es deliberadamente defensivo: si un servicio no aplica en una región o el SDK
no tiene el módulo de región, cae a un endpoint construido por patrón.
"""

from __future__ import annotations

import hashlib
import importlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from huaweicloudsdkcore.auth.credentials import BasicCredentials
from huaweicloudsdkcore.exceptions.exceptions import SdkError
from huaweicloudsdkcore.region.region import Region

from . import credentials

logger = logging.getLogger(__name__)


class ObsError(Exception):
    """Error de observabilidad (creds faltantes, API caída, región inválida)."""


class RegionCaida(ObsError):
    """La región no responde y el breaker la tiene abierta: no se le pega hasta
    que venza `_REGION_CAIDA_TTL`. Ver `marcar_region_caida`."""


# --- Mapeo de servicios SDK -------------------------------------------------
# (region_module, region_class, client_module, client_class)
# IAM es global pero acepta endpoint regional para keystone_list_projects.
_SERVICES: dict[str, tuple[str, str, str, str]] = {
    "ces": ("huaweicloudsdkces.v1.region.ces_region", "CesRegion",
            "huaweicloudsdkces.v1.ces_client", "CesClient"),
    "ecs": ("huaweicloudsdkecs.v2.region.ecs_region", "EcsRegion",
            "huaweicloudsdkecs.v2.ecs_client", "EcsClient"),
    "rds": ("huaweicloudsdkrds.v3.region.rds_region", "RdsRegion",
            "huaweicloudsdkrds.v3.rds_client", "RdsClient"),
    "elb": ("huaweicloudsdkelb.v3.region.elb_region", "ElbRegion",
            "huaweicloudsdkelb.v3.elb_client", "ElbClient"),
    "vpc": ("huaweicloudsdkvpc.v2.region.vpc_region", "VpcRegion",
            "huaweicloudsdkvpc.v2.vpc_client", "VpcClient"),
    "iam": ("huaweicloudsdkiam.v3.region.iam_region", "IamRegion",
            "huaweicloudsdkiam.v3.iam_client", "IamClient"),
    # RMS = Resource Management Service: lista TODA la cuenta con tags/region.
    # Es global (no necesita project_id) → tratado como iam en client().
    "rms": ("huaweicloudsdkrms.v1.region.rms_region", "RmsRegion",
            "huaweicloudsdkrms.v1.rms_client", "RmsClient"),
    "cce": ("huaweicloudsdkcce.v3.region.cce_region", "CceRegion",
            "huaweicloudsdkcce.v3.cce_client", "CceClient"),
    "evs": ("huaweicloudsdkevs.v2.region.evs_region", "EvsRegion",
            "huaweicloudsdkevs.v2.evs_client", "EvsClient"),
    "dcs": ("huaweicloudsdkdcs.v2.region.dcs_region", "DcsRegion",
            "huaweicloudsdkdcs.v2.dcs_client", "DcsClient"),
    "nat": ("huaweicloudsdknat.v2.region.nat_region", "NatRegion",
            "huaweicloudsdknat.v2.nat_client", "NatClient"),
    "cts": ("huaweicloudsdkcts.v3.region.cts_region", "CtsRegion",
            "huaweicloudsdkcts.v3.cts_client", "CtsClient"),
}

# Endpoints públicos por servicio (fallback si no hay constante de región).
_ENDPOINT_TPL: dict[str, str] = {
    "ces": "https://ces.{region}.myhuaweicloud.com",
    "ecs": "https://ecs.{region}.myhuaweicloud.com",
    "rds": "https://rds.{region}.myhuaweicloud.com",
    "elb": "https://elb.{region}.myhuaweicloud.com",
    "vpc": "https://vpc.{region}.myhuaweicloud.com",
    "iam": "https://iam.{region}.myhuaweicloud.com",
    "rms": "https://rms.myhuaweicloud.com",  # RMS es global (sin región en la URL)
    "cce": "https://cce.{region}.myhuaweicloud.com",
    "evs": "https://evs.{region}.myhuaweicloud.com",
    "dcs": "https://dcs.{region}.myhuaweicloud.com",
    "nat": "https://nat.{region}.myhuaweicloud.com",
    "cts": "https://cts.{region}.myhuaweicloud.com",
}


@dataclass(frozen=True)
class Creds:
    ak: str
    sk: str
    region: str


def require_creds() -> Creds:
    """Devuelve las credenciales activas (request-scoped o singleton legacy) o lanza ObsError."""
    c = credentials.resolve_creds()
    if c is None:
        raise ObsError("No hay credenciales. Iniciá sesión con AK/SK primero.")
    return Creds(ak=c.access_key, sk=c.secret_key, region=c.region)


def _resolve_region(service: str, region: str) -> Region:
    """Resuelve un objeto Region del SDK, con fallback a endpoint por patrón."""
    region_mod, region_cls, _, _ = _SERVICES[service]
    try:
        mod = importlib.import_module(region_mod)
        cls = getattr(mod, region_cls)
        return cls.value_of(region)
    except Exception:  # noqa: BLE001 — fallback
        endpoint = _ENDPOINT_TPL[service].format(region=region)
        return Region(id=region, endpoint=endpoint)


def _ak_fingerprint(ak: str) -> str:
    """Huella estable y no reversible de una AK. Se usa como dimensión de cuenta
    en las keys de cache: nunca guardamos la AK en claro en una key."""
    return hashlib.sha256(ak.encode("utf-8")).hexdigest()[:16]


def account_fingerprint() -> str:
    """Huella de la cuenta Huawei activa en este request. Cualquier cache que
    guarde datos derivados de la cuenta (project_id, billing) DEBE incluirla en
    su key, o los datos se filtran entre tenants."""
    return _ak_fingerprint(require_creds().ak)


# Cache de project_id keyed por (huella de cuenta, región). Antes era un
# lru_cache keyed sólo por región → cross-tenant leak.
_project_id_cache: dict[tuple[str, str], str] = {}


def project_id(region: str) -> str:
    """Resuelve el project_id de la región para la cuenta activa (cacheado)."""
    return _project_id_for(require_creds(), region)


# Un lock por (cuenta, región) para resolver el project_id. En un inventario
# frío los 8 listers de una región construyen su cliente a la vez, los 8 fallan
# el cache y los 8 pegan a IAM: 7 llamadas de más por región. Y cada una cuesta
# DOS round-trips, no uno — `_resolve_project_id` construye un cliente de IAM
# con `BasicCredentials` sin project_id, y el SDK resuelve el suyo con otro
# keystone_list_projects al construir (su cache es por (ak, región) pero mira
# el dict afuera de su lock, así que tampoco colapsa las concurrentes).
# Con el lock el primero resuelve y los otros 7 leen el cache.
_project_id_locks: dict[tuple[str, str], threading.Lock] = {}
_project_id_locks_guard = threading.Lock()


def _lock_project_id(key: tuple[str, str]) -> threading.Lock:
    lock = _project_id_locks.get(key)
    if lock is not None:
        return lock
    with _project_id_locks_guard:
        return _project_id_locks.setdefault(key, threading.Lock())


def _project_id_for(creds: Creds, region: str) -> str:
    key = (_ak_fingerprint(creds.ak), region)
    hit = _project_id_cache.get(key)
    if hit is not None:
        return hit
    with _lock_project_id(key):
        # Doble chequeo: el que tenía el lock pudo haberlo resuelto mientras
        # esperábamos.
        hit = _project_id_cache.get(key)
        if hit is not None:
            return hit
        # O pudo haber fallado y abierto el breaker. Sin esto el lock
        # EMPEORA una región muerta: en vez de fallar los 8 en paralelo,
        # cada uno espera su turno para repetir la misma llamada muerta.
        if region_caida(region, key[0]):
            raise RegionCaida(f"La región {region} no responde; se la saltea por ahora.")
        pid = _resolve_project_id(creds, region)
        _project_id_cache[key] = pid
        return pid


# --- Timeout del SDK y breaker por región -----------------------------------
# El SDK trae (60, 120): 60 s para conectar y 120 s por lectura. Con eso, una
# región que acepta la conexión y no contesta (af-south-1 lo hizo durante días)
# cuelga cada lister dos minutos, y el inventario multi-región tarda minutos en
# vez de segundos. Los list_* que usamos contestan en 1-3 s; 30 s de lectura es
# holgado. Se puede tocar con HUAWEI_SDK_TIMEOUT="conectar,leer" (segundos).
_TIMEOUT_DEFAULT = (10.0, 30.0)


def sdk_timeout() -> tuple[float, float]:
    crudo = os.getenv("HUAWEI_SDK_TIMEOUT", "")
    try:
        conectar, leer = (float(x) for x in crudo.split(","))
        if conectar > 0 and leer > 0:
            return (conectar, leer)
    except ValueError:
        pass
    if crudo:
        logger.warning("HUAWEI_SDK_TIMEOUT=%r inválido, uso %s", crudo, _TIMEOUT_DEFAULT)
    return _TIMEOUT_DEFAULT


def _http_config() -> Any:
    from huaweicloudsdkcore.http.http_config import HttpConfig

    cfg = HttpConfig.get_default_config()
    cfg.timeout = sdk_timeout()
    return cfg


# Regiones que dejaron de responder, keyed por (cuenta, región) → cuándo vence.
# Cuando un lister se come un timeout en una región, los otros siete no tienen
# por qué esperar el suyo: `client()` corta en seco mientras el breaker esté
# abierto. El TTL es corto porque es un breaker, no una lista negra: si la región
# vuelve, en un minuto se la mira otra vez.
_regiones_caidas: dict[tuple[str, str], float] = {}
_REGION_CAIDA_TTL = float(os.getenv("HUAWEI_REGION_CAIDA_TTL", "60"))


# El resolver interno de Docker (127.0.0.11) descarta consultas UDP cuando el
# fan-out le mete decenas de lookups a la vez, y el SDK lo reporta como
# ConnectionException con "Failed to resolve" / "No address associated with
# hostname". Es un problema local y transitorio: en un loop tranquilo resuelve
# 40/40. Hay que distinguirlo de "la región no contesta", porque tratarlo igual
# abría el breaker de una región sana por 60 s.
_MARCAS_DNS = (
    "failed to resolve",
    "no address associated with hostname",
    "nameresolutionerror",
    "name or service not known",
    "temporary failure in name resolution",
)


def es_error_de_dns(e: BaseException) -> bool:
    """True si el error es no haber podido resolver el nombre (no que el otro
    lado no conteste). Mira la cadena de causas: el SDK envuelve el gaierror."""
    import socket

    vistos = 0
    cur: BaseException | None = e
    while cur is not None and vistos < 10:
        if isinstance(cur, socket.gaierror):
            return True
        texto = str(cur).lower()
        if any(m in texto for m in _MARCAS_DNS):
            return True
        cur = cur.__cause__ or cur.__context__
        vistos += 1
    return False


def es_error_de_red(e: BaseException) -> bool:
    """Timeouts y conexiones rechazadas: lo que dice "la región no responde",
    a diferencia de un 403 (que dice "esta API no, pero la región sí").

    Un fallo de DNS NO cuenta: no es la región, es el resolver de acá, y marcar
    la región por eso la saca del inventario 60 s por un blip local."""
    from huaweicloudsdkcore.exceptions.exceptions import (
        ConnectionException,
        RequestTimeoutException,
    )
    from requests.exceptions import ConnectionError as ReqConnectionError
    from requests.exceptions import Timeout as ReqTimeout

    if es_error_de_dns(e):
        return False
    return isinstance(e, (ConnectionException, RequestTimeoutException,
                          ReqConnectionError, ReqTimeout))


# Reintentos ante fallo de resolución. Cortos: si el resolver descartó el
# paquete, el siguiente intento suele salir. No es un retry general — sólo DNS.
_DNS_ESPERAS = (0.25, 1.0, 2.5)


def con_reintento_dns(fn, que: str = ""):
    """Ejecuta `fn`, reintentando sólo si falló por resolución de nombre."""
    for espera in (*_DNS_ESPERAS, None):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 — se re-lanza si no es DNS
            if espera is None or not es_error_de_dns(e):
                raise
            logger.warning("DNS no resolvió%s, reintento en %.2fs: %s",
                           f" ({que})" if que else "", espera, e)
            time.sleep(espera)
    raise AssertionError("inalcanzable")  # pragma: no cover


def marcar_region_caida(region: str, motivo: object = "") -> None:
    """Abre el breaker de `region` para la cuenta activa durante `_REGION_CAIDA_TTL`."""
    key = (account_fingerprint(), region)
    if key not in _regiones_caidas or _regiones_caidas[key] < time.monotonic():
        logger.warning("región %s no responde, la salteo %.0f s: %s",
                       region, _REGION_CAIDA_TTL, motivo)
    _regiones_caidas[key] = time.monotonic() + _REGION_CAIDA_TTL


def region_caida(region: str, cuenta: str | None = None) -> bool:
    """¿Está abierto el breaker de `region`? `cuenta` es la huella de
    `account_fingerprint`; sin ella se usa la de las credenciales activas."""
    key = (cuenta or account_fingerprint(), region)
    vence = _regiones_caidas.get(key)
    if vence is None:
        return False
    if vence < time.monotonic():
        _regiones_caidas.pop(key, None)
        return False
    return True


# Regiones de la cuenta, descubiertas por IAM. Cacheadas por cuenta: la lista no
# cambia entre requests y la llamada es un round-trip que no vale repetir.
_regiones_cache: dict[str, tuple[float, list[str]]] = {}
_REGIONES_TTL = 900.0


# Una región de Huawei tiene forma `xx-zona-N` (la-south-2, sa-argentina-1,
# eu-west-101). IAM devuelve además proyectos que no son regiones — "MOS" es el
# caso típico — y meterlos en el fan-out son 8 listers que fallan por nada.
_RE_REGION = re.compile(r"^[a-z]{2,3}-[a-z]+-\d+$")


def _regiones_por_rms(creds: Creds) -> list[str]:
    """Regiones donde la cuenta tiene recursos DE VERDAD, según RMS.

    RMS es global: una sola llamada devuelve recursos de toda la cuenta, cada uno
    con su `region_id`. Es mejor fuente que IAM, que lista las regiones donde la
    cuenta *podría* operar (16 en una cuenta común, la mayoría vacías).
    """
    from huaweicloudsdkrms.v1 import ListAllResourcesRequest

    cli = _build_client("rms", creds)
    vistas: list[str] = []
    marker = None
    for _ in range(5):  # muestreo: 1000 recursos alcanzan para saber qué regiones hay
        resp = cli.list_all_resources(ListAllResourcesRequest(limit=200, marker=marker))
        for r in getattr(resp, "resources", None) or []:
            rid = getattr(r, "region_id", None)
            if rid and rid not in vistas:
                vistas.append(rid)
        page_info = getattr(resp, "page_info", None)
        marker = getattr(page_info, "next_marker", None) if page_info else None
        if not marker:
            break
    return [r for r in vistas if _RE_REGION.match(r)]


def _regiones_por_iam(creds: Creds) -> list[str]:
    """Regiones donde la cuenta tiene proyecto habilitado. Fallback de RMS:
    incluye regiones vacías, pero funciona sin permiso de RMS."""
    from huaweicloudsdkiam.v3 import KeystoneListProjectsRequest

    client = _build_client("iam", creds, with_project=False)
    resp = client.keystone_list_projects(KeystoneListProjectsRequest())
    nombres = {getattr(p, "name", "") for p in (getattr(resp, "projects", None) or [])}
    # IAM devuelve también sub-proyectos con sufijo (region_xxx) y entradas que
    # no son regiones (MOS).
    return sorted(n for n in nombres if _RE_REGION.match(n or ""))


def regiones_de_la_cuenta() -> list[str]:
    """Regiones sobre las que se arma el inventario.

    Primero RMS (dónde hay recursos), después IAM (dónde podría haberlos) y por
    último la del login: mejor una que ninguna. Es lo que permite mirar toda la
    cuenta en vez de sólo la región del login — un cliente con infra en tres
    regiones veía un tercio de la suya.
    """
    creds = require_creds()
    cuenta = _ak_fingerprint(creds.ak)
    hit = _regiones_cache.get(cuenta)
    ahora = time.monotonic()
    if hit and ahora - hit[0] < _REGIONES_TTL:
        return hit[1]

    regiones: list[str] = []
    for fuente, fn in (("RMS", _regiones_por_rms), ("IAM", _regiones_por_iam)):
        try:
            regiones = fn(creds)
        except Exception as e:  # noqa: BLE001
            logger.warning("regiones vía %s falló: %s", fuente, e)
            continue
        if regiones:
            logger.info("regiones de la cuenta (vía %s): %s", fuente, ", ".join(regiones))
            break
    if not regiones:
        regiones = [creds.region]

    # La región del login primero: es la que el usuario espera ver arriba, y es
    # la que sobrevive al tope de `HUAWEI_MAX_REGIONES`.
    if creds.region in regiones:
        regiones.remove(creds.region)
    regiones.insert(0, creds.region)

    _regiones_cache[cuenta] = (ahora, regiones)
    return regiones


def _resolve_project_id(creds: Creds, region: str) -> str:
    client = _build_client("iam", creds, with_project=False)
    from huaweicloudsdkiam.v3 import KeystoneListProjectsRequest
    try:
        resp = client.keystone_list_projects(KeystoneListProjectsRequest(name=region))
    except SdkError as e:
        raise ObsError(f"No se pudo listar proyectos IAM: {e.error_msg if hasattr(e, 'error_msg') else e}") from e
    projects = getattr(resp, "projects", None) or []
    for p in projects:
        if getattr(p, "name", None) == region and getattr(p, "id", None):
            logger.info("project_id resuelto para %s", region)
            return p.id
    if projects and getattr(projects[0], "id", None):
        return projects[0].id
    raise ObsError(f"No se encontró project_id para la región {region}")


# Servicios globales: un solo endpoint para toda la cuenta y credenciales de
# dominio, no de proyecto. El SDK lo valida y rechaza BasicCredentials con
# "credential type error, supported credential type is GlobalCredentials".
# (BSS también es global pero tiene su propio builder, `bss_client`.)
_GLOBAL_SERVICES = frozenset({"rms"})


def _build_client(service: str, creds: Creds, with_project: bool = True) -> Any:
    region_obj = _resolve_region(service, creds.region)
    if service in _GLOBAL_SERVICES:
        return _build_global_client(service, creds, region_obj)
    bc = BasicCredentials(ak=creds.ak, sk=creds.sk)
    if with_project:
        bc = BasicCredentials(ak=creds.ak, sk=creds.sk, project_id=_project_id_for(creds, creds.region))
    _, _, client_mod, client_cls = _SERVICES[service]
    mod = importlib.import_module(client_mod)
    Client = getattr(mod, client_cls)
    return (Client.new_builder().with_credentials(bc).with_region(region_obj)
            .with_http_config(_http_config()).build())


def _build_global_client(service: str, creds: Creds, region_obj: Any) -> Any:
    """Cliente de un servicio global (RMS). Ver `_GLOBAL_SERVICES`."""
    from huaweicloudsdkcore.auth.credentials import GlobalCredentials

    _, _, client_mod, client_cls = _SERVICES[service]
    Client = getattr(importlib.import_module(client_mod), client_cls)
    gc = GlobalCredentials(ak=creds.ak, sk=creds.sk)
    return (Client.new_builder().with_credentials(gc).with_region(region_obj)
            .with_http_config(_http_config()).build())


def client(service: str) -> Any:
    """Devuelve un cliente SDK del servicio pedido, autenticado con el login."""
    if service not in _SERVICES:
        raise ObsError(f"Servicio no soportado: {service}")
    creds = require_creds()
    # Antes de construir nada: construir ya pega a IAM por el project_id, y si
    # la región está caída ese round-trip también se cuelga.
    if service not in _GLOBAL_SERVICES and region_caida(creds.region, _ak_fingerprint(creds.ak)):
        raise RegionCaida(f"La región {creds.region} no responde; se la saltea por ahora.")
    # iam y rms son globales: no requieren project_id.
    # Construir ya pega a la red (project_id), así que va con reintento de DNS.
    return con_reintento_dns(
        lambda: _build_client(service, creds, with_project=service not in ("iam", "rms")),
        que=f"{service} {creds.region}",
    )


def reset_cache(account: str | None = None) -> None:
    """Invalida el cache de project_id (p. ej. tras logout/relogin).

    `account`: huella de cuenta (ver `account_fingerprint`). None → intenta usar
    la cuenta activa del request y sólo borra sus entradas; si no hay creds
    resolubles, limpia todo (peor caso: cache frío, nunca datos ajenos).
    """
    if account is None:
        try:
            account = account_fingerprint()
        except ObsError:
            _project_id_cache.clear()
            _project_id_locks.clear()
            _regiones_caidas.clear()
            _bss_clients.clear()
            _bss_domain_ids.clear()
            return
    for key in [k for k in _project_id_cache if k[0] == account]:
        _project_id_cache.pop(key, None)
    # Sacar un lock que otro thread tiene agarrado es inocuo: él se queda con
    # su referencia y el que venga después crea uno nuevo. Peor caso, dos
    # resoluciones en paralelo — que es exactamente lo que pasaba antes.
    for key in [k for k in _project_id_locks if k[0] == account]:
        _project_id_locks.pop(key, None)
    for key in [k for k in _regiones_caidas if k[0] == account]:
        _regiones_caidas.pop(key, None)
    _regiones_cache.pop(account, None)
    _bss_clients.pop(account, None)
    _bss_domain_ids.pop(account, None)


# Cliente de BSS cacheado por cuenta. `GlobalCredentials` sin domain_id lo
# resuelve solo con una llamada a IAM CADA VEZ que se construye un cliente, y
# bss_client() se llama en 7 lugares: eran 7 round-trips y 7 lookups de DNS por
# nada. El cliente del SDK está hecho para reusarse (el código ya comparte uno
# entre los 8 threads que paginan BSS).
_bss_clients: dict[str, Any] = {}
_bss_domain_ids: dict[str, str] = {}
_bss_lock = threading.Lock()


def bss_client() -> Any:
    """Cliente de BSS Intl (billing) — servicio global, usa GlobalCredentials.
    Cacheado por cuenta. Requiere huaweicloudsdkbssintl instalado.
    Lanza ObsError si falta el SDK o no hay creds."""
    try:
        from huaweicloudsdkbssintl.v2 import BssintlClient
        from huaweicloudsdkbssintl.v2.region.bssintl_region import BssintlRegion
        from huaweicloudsdkcore.auth.credentials import GlobalCredentials
    except ImportError as e:
        raise ObsError(f"SDK de BSS no instalado: {e}")
    creds = require_creds()
    cuenta = _ak_fingerprint(creds.ak)
    hit = _bss_clients.get(cuenta)
    if hit is not None:
        return hit

    with _bss_lock:
        hit = _bss_clients.get(cuenta)
        if hit is not None:
            return hit

        def _construir():
            # El domain_id resuelto se reusa: es lo que evita la llamada a IAM.
            bc = GlobalCredentials(ak=creds.ak, sk=creds.sk,
                                   domain_id=_bss_domain_ids.get(cuenta))
            region_obj = BssintlRegion.value_of("ap-southeast-1")  # BSS es global
            cli = (BssintlClient.new_builder().with_credentials(bc)
                   .with_region(region_obj).with_http_config(_http_config()).build())
            did = getattr(bc, "domain_id", None)
            if did:
                _bss_domain_ids[cuenta] = did
            return cli

        cli = con_reintento_dns(_construir, que="bss")
        _bss_clients[cuenta] = cli
        return cli
