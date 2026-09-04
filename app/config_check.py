"""Validación de secretos al arrancar.

Motivo: `.env.example` trae valores de ejemplo (`cambiar-en-produccion-...`) que
pasaban todas las validaciones. La única que había era "JWT_SECRET no vacío", así
que un deploy hecho con `cp .env.example .env` arrancaba **firmando los JWT con
una clave que está publicada en el repo** — cualquiera puede fabricarse un token
de cualquier usuario, admin incluido. Lo mismo con HWC_CRED_MASTER_KEY, que es la
que cifra las AK/SK de Huawei en la base.

Por eso esto corta el arranque en vez de avisar: un server que firma con una clave
pública no está "degradado", está abierto.

Escape hatch para desarrollo y tests: `HWC_ALLOW_INSECURE_SECRETS=1` baja los
errores a warnings. No usarlo en un server que alguien pueda alcanzar.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

ALLOW_INSECURE = os.getenv("HWC_ALLOW_INSECURE_SECRETS", "0") == "1"

# Mínimo para HS256: por debajo, la clave tiene menos entropía que el hash.
_MIN_JWT_LEN = 32

# Marcas de valor de ejemplo. No alcanza con mirar el largo: el placeholder de
# .env.example tiene 47 caracteres.
_PLACEHOLDER_MARKS = (
    "cambiar-en-produccion",
    "cambiar-en-produccion-fernet-key",
    "tu-api-key-aqui",
    "changeme",
    "change-me",
    "placeholder",
    "your-secret",
)


class InsecureConfig(RuntimeError):
    """Un secreto obligatorio falta, es de ejemplo o es demasiado débil."""


def _es_placeholder(value: str) -> bool:
    low = value.lower()
    return any(mark in low for mark in _PLACEHOLDER_MARKS)


def _revisar_jwt_secret(problemas: list[str]) -> None:
    value = os.getenv("JWT_SECRET", "").strip()
    como = 'python -c "import secrets; print(secrets.token_urlsafe(48))"'
    if not value:
        problemas.append(f"JWT_SECRET está vacío. Generalo con: {como}")
        return
    if _es_placeholder(value):
        problemas.append(
            f"JWT_SECRET es el valor de ejemplo de .env.example — está publicado en el "
            f"repo, así que cualquiera puede firmar tokens de cualquier usuario. "
            f"Generá uno con: {como}"
        )
        return
    if len(value) < _MIN_JWT_LEN:
        problemas.append(
            f"JWT_SECRET tiene {len(value)} caracteres; mínimo {_MIN_JWT_LEN} para HS256. "
            f"Generalo con: {como}"
        )


def _revisar_master_key(problemas: list[str]) -> None:
    value = os.getenv("HWC_CRED_MASTER_KEY", "").strip()
    como = (
        'python -c "from cryptography.fernet import Fernet; '
        'print(Fernet.generate_key().decode())"'
    )
    if not value:
        problemas.append(
            f"HWC_CRED_MASTER_KEY está vacío: sin ella no se pueden cifrar ni leer las "
            f"AK/SK de Huawei. Generala con: {como}"
        )
        return
    if _es_placeholder(value):
        problemas.append(
            f"HWC_CRED_MASTER_KEY es el valor de ejemplo de .env.example: las AK/SK "
            f"quedan cifradas con una clave pública. Generá una con: {como}"
        )
        return
    try:
        from cryptography.fernet import Fernet

        Fernet(value.encode("utf-8"))
    except Exception as e:  # noqa: BLE001
        problemas.append(
            f"HWC_CRED_MASTER_KEY no es una clave Fernet válida ({e}). Tienen que ser "
            f"32 bytes en base64 url-safe. Generala con: {como}"
        )


def revisar_secretos() -> list[str]:
    """Devuelve la lista de problemas encontrados (vacía si está todo bien)."""
    problemas: list[str] = []
    _revisar_jwt_secret(problemas)
    _revisar_master_key(problemas)
    return problemas


def validar_al_arrancar() -> None:
    """Corta el arranque si hay secretos inseguros. Llamar desde el lifespan."""
    problemas = revisar_secretos()
    if not problemas:
        return
    detalle = "\n".join(f"  - {p}" for p in problemas)
    if ALLOW_INSECURE:
        logger.warning(
            "Configuración insegura (HWC_ALLOW_INSECURE_SECRETS=1, se arranca igual):\n%s",
            detalle,
        )
        return
    raise InsecureConfig(
        "No se puede arrancar con esta configuración:\n"
        f"{detalle}\n"
        "  (Para desarrollo local podés saltear esto con HWC_ALLOW_INSECURE_SECRETS=1.)"
    )
