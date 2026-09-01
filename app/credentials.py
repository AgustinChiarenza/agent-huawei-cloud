"""
Credenciales de Huawei Cloud (AK/SK + región) inyectadas desde el login del front.

El flujo es:
  1. El usuario hace login en la UI con su Access Key / Secret Key / región.
  2. El front POSTea a /api/auth/login, que llama a `set_credentials`.
  3. `set_credentials` las guarda en memoria (singleton de sesión) Y las vuelca
     a `os.environ` como TF_VAR_access_key / TF_VAR_secret_key / HUAWEI_DEFAULT_REGION.
  4. Cuando `terraform_executor` levanta el subprocess `terraform plan/apply`,
     este hereda el env del proceso padre (create_subprocess_exec con env=None),
     así que Terraform lee las credenciales de TF_VAR_* sin que aparezcan nunca
     en el código .tf ni en terraform.tfvars.

El reconciliador de terraform_executor stripea access_key/secret_key de
terraform.tfvars justamente para que TF_VAR_* (env) sea la única fuente y el
agente no las pise con código.

Es una PoC single-user: el store es un singleton de módulo. No se persisten a
disco por seguridad; si el backend reinicia, hay que volver a loguearse.
"""

import os
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Región por defecto si el usuario no provee una en el login.
DEFAULT_REGION = os.getenv("HUAWEI_DEFAULT_REGION", "la-south-2")


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    region: str

    def masked(self) -> dict:
        """Vista segura para devolver al front (máscara tipo HPUA****GHYS)."""
        return {
            "configured": True,
            "access_key": _mask(self.access_key),
            "secret_key": _mask(self.secret_key),
            "region": self.region,
        }


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


# Singleton de sesión (None = no logueado).
_current: Credentials | None = None


def set_credentials(access_key: str, secret_key: str, region: str | None = None) -> Credentials:
    """Guarda las credenciales en memoria y las vuelca a os.environ para el subprocess de Terraform."""
    global _current
    access_key = (access_key or "").strip()
    secret_key = (secret_key or "").strip()
    region = (region or "").strip() or DEFAULT_REGION

    if not access_key or not secret_key:
        raise ValueError("Access Key y Secret Key son obligatorios")

    creds = Credentials(access_key=access_key, secret_key=secret_key, region=region)
    _current = creds

    # Vuelca a env para que el subprocess `terraform` las herede (TF_VAR_*).
    os.environ["TF_VAR_access_key"] = access_key
    os.environ["TF_VAR_secret_key"] = secret_key
    os.environ["HUAWEI_DEFAULT_REGION"] = region

    logger.info("Credenciales Huawei Cloud seteadas (region=%s, ak=%s)", region, _mask(access_key))
    return creds


def get_credentials() -> Credentials | None:
    return _current


def is_configured() -> bool:
    return _current is not None


def status() -> dict:
    if _current is None:
        return {"configured": False, "region": DEFAULT_REGION}
    return _current.masked()


def clear() -> None:
    """Logout: limpia el store y las env vars."""
    global _current
    _current = None
    os.environ.pop("TF_VAR_access_key", None)
    os.environ.pop("TF_VAR_secret_key", None)
    # No borramos HUAWEI_DEFAULT_REGION (puede estar en .env original).
    logger.info("Credenciales Huawei Cloud limpiadas (logout)")


def _require_login() -> None:
    """Login obligatorio: arrancamos SIN credenciales.

    El usuario debe cargar AK/SK desde el login del front en cada entrada.
    Si el .env (o el env del contenedor) trae TF_VAR_access_key/secret_key,
    los sacamos de os.environ para que el subprocess de terraform NO autentique
    sin un login explícito. Así `terraform plan` falla con auth error hasta que
    el usuario se loguee, que es lo pedido.
    """
    global _current
    _current = None
    for k in ("TF_VAR_access_key", "TF_VAR_secret_key"):
        os.environ.pop(k, None)
    logger.info("Login obligatorio: arrancando sin credenciales (TF_VAR_* limpiadas del env)")


_require_login()

