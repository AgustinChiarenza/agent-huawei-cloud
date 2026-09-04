"""
Capa de acceso a las APIs de Huawei Cloud para observabilidad en tiempo real.

Construye clientes del Huawei Cloud Python SDK (CES, ECS, RDS, ELB, VPC, IAM)
usando el AK/SK + región del login (ver `credentials.py`). No persiste nada:
cada llamada vive contra la API live de la cuenta del usuario.

Diseño:
  - `require_creds()` → lee el singleton de `credentials` y arranca si falta.
  - `project_id(region)` → resuelve el project_id vía IAM Keystone (cacheado en
    memoria por región; el SDK lo necesita para casi todos los servicios).
  - `client(service)` → devuelve un cliente SDK listo para usar, por servicio.

Es deliberadamente defensivo: si un servicio no aplica en una región o el SDK
no tiene el módulo de región, cae a un endpoint construido por patrón.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from huaweicloudsdkcore.auth.credentials import BasicCredentials
from huaweicloudsdkcore.region.region import Region
from huaweicloudsdkcore.exceptions.exceptions import SdkError

from . import credentials

logger = logging.getLogger(__name__)


class ObsError(Exception):
    """Error de observabilidad (creds faltantes, API caída, región inválida)."""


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


@lru_cache(maxsize=8)
def project_id(region: str) -> str:
    """Resuelve el project_id de la región vía IAM Keystone (cacheado)."""
    creds = require_creds()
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


def _build_client(service: str, creds: Creds, with_project: bool = True) -> Any:
    region_obj = _resolve_region(service, creds.region)
    bc = BasicCredentials(ak=creds.ak, sk=creds.sk)
    if with_project:
        bc = BasicCredentials(ak=creds.ak, sk=creds.sk, project_id=project_id(creds.region))
    _, _, client_mod, client_cls = _SERVICES[service]
    mod = importlib.import_module(client_mod)
    Client = getattr(mod, client_cls)
    return Client.new_builder().with_credentials(bc).with_region(region_obj).build()


def client(service: str) -> Any:
    """Devuelve un cliente SDK del servicio pedido, autenticado con el login."""
    if service not in _SERVICES:
        raise ObsError(f"Servicio no soportado: {service}")
    creds = require_creds()
    # iam y rms son globales: no requieren project_id.
    return _build_client(service, creds, with_project=service not in ("iam", "rms"))


def reset_cache() -> None:
    """Invalida el cache de project_id (p. ej. tras logout/relogin)."""
    project_id.cache_clear()


def bss_client() -> Any:
    """Cliente de BSS Intl (billing) — servicio global, usa GlobalCredentials.
    Requiere huaweicloudsdkbssintl instalado. Lanza ObsError si falta o no hay creds."""
    try:
        from huaweicloudsdkcore.auth.credentials import GlobalCredentials
        from huaweicloudsdkbssintl.v2 import BssintlClient
        from huaweicloudsdkbssintl.v2.region.bssintl_region import BssintlRegion
    except ImportError as e:
        raise ObsError(f"SDK de BSS no instalado: {e}")
    creds = require_creds()
    bc = GlobalCredentials(ak=creds.ak, sk=creds.sk)
    region_obj = BssintlRegion.value_of("ap-southeast-1")  # BSS es global
    return BssintlClient.new_builder().with_credentials(bc).with_region(region_obj).build()
