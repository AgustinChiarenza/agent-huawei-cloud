"""Almacén de credenciales Huawei Cloud (AK/SK) por usuario, cifradas en reposo.

Usa Fernet (AES-128-CBC + HMAC) con una master key de `HWC_CRED_MASTER_KEY` (env).
Las AK/SK se encriptan al guardar y se desencriptan solo en memoria para pasarlas
al subprocess de Terraform / clientes SDK. Nunca se loguean ni se vuelcan a
os.environ del proceso padre.

Multi-cuenta: un usuario puede tener N credenciales (alias + región). Una y sólo
una está `is_active` por usuario — la que se usa por defecto. Los endpoints pueden
overridear por request con header `X-Credential-Id` (ver main._cloud_creds_mw).
"""

import logging
import os

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from .credentials import DEFAULT_REGION, Credentials, _mask
from .models import HuaweiCredential

logger = logging.getLogger(__name__)

_MASTER_KEY = os.getenv("HWC_CRED_MASTER_KEY", "")
_fernet: Fernet | None = None


def _fernet_instance() -> Fernet:
    global _fernet
    if _fernet is None:
        if not _MASTER_KEY:
            raise RuntimeError(
                "HWC_CRED_MASTER_KEY no está seteado. Generarlo con: "
                "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )
        _fernet = Fernet(_MASTER_KEY.encode("utf-8"))
    return _fernet


def _encrypt(plain: str) -> str:
    return _fernet_instance().encrypt(plain.encode("utf-8")).decode("utf-8")


def _decrypt(token: str) -> str:
    return _fernet_instance().decrypt(token.encode("utf-8")).decode("utf-8")


def _to_credentials(row: HuaweiCredential) -> Credentials:
    return Credentials(
        access_key=_decrypt(row.access_key_enc),
        secret_key=_decrypt(row.secret_key_enc),
        region=row.region,
    )


def save_credentials(
    db: Session,
    user_id: int,
    access_key: str,
    secret_key: str,
    region: str | None = None,
    alias: str | None = None,
    credential_id: int | None = None,
    make_active: bool = False,
) -> Credentials:
    """Encripta y guarda (upsert) una credencial del usuario.

    - `credential_id` seteado → updatea esa cred existente.
    - Sino → crea una nueva. Si es la primera del usuario, queda `is_active`.
    - `alias` es un label libre ("prod", "dev", …).
    - `make_active=True` → marca esta cred como la activa (desactiva las demás).
    Devuelve la Credentials desencriptada.
    """
    access_key = (access_key or "").strip()
    secret_key = (secret_key or "").strip()
    region = (region or "").strip() or DEFAULT_REGION
    alias = (alias or "").strip() or None
    if not access_key or not secret_key:
        raise ValueError("Access Key y Secret Key son obligatorios")

    ak_enc, sk_enc = _encrypt(access_key), _encrypt(secret_key)

    row = None
    if credential_id is not None:
        row = (
            db.query(HuaweiCredential)
            .filter(HuaweiCredential.id == credential_id, HuaweiCredential.user_id == user_id)
            .first()
        )

    if row is None:
        # Nueva cred. Es la primera? → activa. Sino → inactiva hasta que se active.
        count = db.query(HuaweiCredential).filter(HuaweiCredential.user_id == user_id).count()
        row = HuaweiCredential(
            user_id=user_id,
            access_key_enc=ak_enc,
            secret_key_enc=sk_enc,
            region=region,
            alias=alias,
            is_active=(count == 0),
        )
        db.add(row)
    else:
        row.access_key_enc = ak_enc
        row.secret_key_enc = sk_enc
        row.region = region
        if alias is not None:
            row.alias = alias
    db.commit()
    db.refresh(row)

    if make_active:
        db.query(HuaweiCredential).filter(HuaweiCredential.user_id == user_id).update(
            {HuaweiCredential.is_active: False}, synchronize_session=False
        )
        row.is_active = True
        db.commit()

    logger.info(
        "Creds Huawei guardadas user_id=%d cred_id=%d (region=%s, alias=%s, ak=%s, active=%s)",
        user_id, row.id, region, alias, _mask(access_key), row.is_active,
    )
    return _to_credentials(row)


def list_credentials(db: Session, user_id: int) -> list[dict]:
    """Lista las creds del usuario (mascaradas) para el selector del topbar."""
    rows = (
        db.query(HuaweiCredential)
        .filter(HuaweiCredential.user_id == user_id)
        .order_by(HuaweiCredential.id)
        .all()
    )
    return [
        {
            "id": r.id,
            "alias": r.alias,
            "region": r.region,
            "is_active": bool(r.is_active),
            "access_key": _mask(_decrypt(r.access_key_enc)),
        }
        for r in rows
    ]


def load_credentials(db: Session, user_id: int) -> Credentials | None:
    """Devuelve la cred activa del usuario (o la primera si ninguna marcada), o None."""
    row = (
        db.query(HuaweiCredential)
        .filter(HuaweiCredential.user_id == user_id, HuaweiCredential.is_active == True)  # noqa: E712
        .first()
    )
    if row is None:
        row = (
            db.query(HuaweiCredential)
            .filter(HuaweiCredential.user_id == user_id)
            .order_by(HuaweiCredential.id)
            .first()
        )
    if row is None:
        return None
    try:
        return _to_credentials(row)
    except InvalidToken as e:
        logger.error("No se pudo desencriptar cred activa user_id=%d: %s", user_id, e)
        return None


def load_credential_by_id(db: Session, user_id: int, credential_id: int) -> Credentials | None:
    """Devuelve una cred específica del usuario (verifica ownership)."""
    row = (
        db.query(HuaweiCredential)
        .filter(HuaweiCredential.id == credential_id, HuaweiCredential.user_id == user_id)
        .first()
    )
    if row is None:
        return None
    try:
        return _to_credentials(row)
    except InvalidToken as e:
        logger.error("No se pudo desencriptar cred_id=%d user_id=%d: %s", credential_id, user_id, e)
        return None


def load_operator_creds(db: Session) -> Credentials | None:
    """Cred activa más reciente de cualquier usuario (modo operador).

    Usada por el exporter CES→Prometheus (`/api/obs/prometheus`), que Prometheus
    scrapea sin JWT: no hay usuario en el contexto, así que se usa la cred activa
    del operador. En multi-tenant estricto, setear HWC_EXPORTER_USER_ID para fijar
    un usuario. Devuelve None si no hay creds cargadas.
    """
    import os  # noqa: PLC0415

    uid_env = os.getenv("HWC_EXPORTER_USER_ID", "").strip()
    base = db.query(HuaweiCredential)
    if uid_env.isdigit():
        base = base.filter(HuaweiCredential.user_id == int(uid_env))
    # Preferir activa; si ninguna, caer a la más reciente (mismo criterio que
    # load_credentials: no todas las cuentas tienen is_active=True seteado).
    row = base.filter(HuaweiCredential.is_active == True).order_by(HuaweiCredential.updated_at.desc()).first()  # noqa: E712
    if row is None:
        row = base.order_by(HuaweiCredential.updated_at.desc()).first()
    if row is None:
        return None
    try:
        return _to_credentials(row)
    except InvalidToken as e:
        logger.error("No se pudo desencriptar cred operador (id=%d): %s", row.id, e)
        return None


def set_active_credential(db: Session, user_id: int, credential_id: int) -> bool:
    """Marca `credential_id` como la cred activa del usuario (desactiva las demás)."""
    row = (
        db.query(HuaweiCredential)
        .filter(HuaweiCredential.id == credential_id, HuaweiCredential.user_id == user_id)
        .first()
    )
    if row is None:
        return False
    db.query(HuaweiCredential).filter(HuaweiCredential.user_id == user_id).update(
        {HuaweiCredential.is_active: False}, synchronize_session=False
    )
    row.is_active = True
    db.commit()
    logger.info("Cred activa seteada user_id=%d cred_id=%d", user_id, credential_id)
    return True


def delete_credential_by_id(db: Session, user_id: int, credential_id: int) -> bool:
    """Borra una cred específica. Si era la activa, promueve otra a activa."""
    row = (
        db.query(HuaweiCredential)
        .filter(HuaweiCredential.id == credential_id, HuaweiCredential.user_id == user_id)
        .first()
    )
    if row is None:
        return False
    was_active = bool(row.is_active)
    db.delete(row)
    db.commit()
    if was_active:
        # Promover la primera restante a activa.
        nxt = (
            db.query(HuaweiCredential)
            .filter(HuaweiCredential.user_id == user_id)
            .order_by(HuaweiCredential.id)
            .first()
        )
        if nxt is not None:
            nxt.is_active = True
            db.commit()
    logger.info("Cred borrada user_id=%d cred_id=%d", user_id, credential_id)
    return True


def delete_credentials(db: Session, user_id: int) -> bool:
    """Borra TODAS las creds del usuario (disconnect Huawei). True si existían."""
    count = db.query(HuaweiCredential).filter(HuaweiCredential.user_id == user_id).delete()
    db.commit()
    if count:
        logger.info("Todas las creds borradas user_id=%d (%d)", user_id, count)
    return count > 0


def has_credentials(db: Session, user_id: int) -> bool:
    return db.query(HuaweiCredential).filter(HuaweiCredential.user_id == user_id).first() is not None


def status(db: Session, user_id: int) -> dict:
    """Vista mascarada de la cred activa (+ lista para el selector)."""
    creds = load_credentials(db, user_id)
    if creds is None:
        return {"configured": False, "region": DEFAULT_REGION, "credentials": list_credentials(db, user_id)}
    out = creds.masked()
    out["credentials"] = list_credentials(db, user_id)
    return out
