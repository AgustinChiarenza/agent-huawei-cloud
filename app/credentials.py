"""
Credenciales de Huawei Cloud (AK/SK + región).

Dos fuentes:

1. **Per-request (multi-usuario)**: cada ruta protegida carga las creds del
   usuario desde `credential_store` (cifradas en DB) y las publica en
   `request_creds_ctx` (ContextVar). Los consumidores (`obs_client`,
   `terraform_executor`) leen de ahí. Vive solo durante el request.

2. **Singleton legacy**: `set_credentials`/`get_credentials` para el loop
   proactivo (`insights_loop`) que corre fuera de un request HTTP. La Fase 6 lo
   reemplaza por un loop per-user.

**Importante**: nunca se vuelcan AK/SK a `os.environ` del proceso. El subprocess
de Terraform recibe un `env` explícito por request (ver `terraform_executor`).
"""

import os
import logging
from contextvars import ContextVar
from dataclasses import dataclass

logger = logging.getLogger(__name__)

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


# --- Creds por request (multi-usuario) ---
request_creds_ctx: ContextVar["Credentials | None"] = ContextVar("request_creds", default=None)
# Credential id seleccionado por request (header X-Credential-Id). None → usar la activa.
request_credential_id_ctx: ContextVar[int | None] = ContextVar("request_credential_id", default=None)


def set_request_creds(creds: Credentials | None) -> None:
    request_creds_ctx.set(creds)


def set_request_credential_id(cred_id: int | None) -> None:
    request_credential_id_ctx.set(cred_id)


def get_request_credential_id() -> int | None:
    return request_credential_id_ctx.get()


def get_request_creds() -> Credentials | None:
    return request_creds_ctx.get()


def resolve_creds() -> Credentials | None:
    """Resuelve creds activas: request-scoped si hay, sino singleton legacy."""
    c = request_creds_ctx.get()
    if c is not None:
        return c
    return _current


# --- Singleton legacy (loop proactivo hasta Fase 6) ---
_current: Credentials | None = None


def set_credentials(access_key: str, secret_key: str, region: str | None = None) -> Credentials:
    """Guarda creds en el singleton legacy (loop proactivo). No toca os.environ."""
    global _current
    access_key = (access_key or "").strip()
    secret_key = (secret_key or "").strip()
    region = (region or "").strip() or DEFAULT_REGION
    if not access_key or not secret_key:
        raise ValueError("Access Key y Secret Key son obligatorios")
    _current = Credentials(access_key=access_key, secret_key=secret_key, region=region)
    logger.info("Creds legacy seteadas (region=%s, ak=%s)", region, _mask(access_key))
    return _current


def get_credentials() -> Credentials | None:
    return _current


def is_configured() -> bool:
    return resolve_creds() is not None


def clear() -> None:
    """Logout legacy: limpia el singleton y el ContextVar."""
    global _current
    _current = None
    request_creds_ctx.set(None)
    logger.info("Creds limpiadas (logout)")


def status() -> dict:
    c = resolve_creds()
    if c is None:
        return {"configured": False, "region": DEFAULT_REGION}
    return c.masked()


def _init_credentials() -> None:
    """Auto-login legacy desde .env (TF_VAR_*). Solo para el loop proactivo.
    No reescribe os.environ. Si el operador las puso en .env, viven ahí (su decisión)."""
    global _current
    ak = os.environ.get("TF_VAR_access_key", "").strip()
    sk = os.environ.get("TF_VAR_secret_key", "").strip()
    region = os.environ.get("HUAWEI_DEFAULT_REGION", "").strip() or DEFAULT_REGION
    if ak and sk:
        _current = Credentials(access_key=ak, secret_key=sk, region=region)
        logger.info("Auto-login legacy desde .env (region=%s, ak=%s)", region, _mask(ak))
    else:
        _current = None
        logger.info("Sin TF_VAR_* en env: arrancando sin creds legacy (login manual)")


_init_credentials()
