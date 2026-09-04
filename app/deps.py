"""Dependencias FastAPI compartidas por los routers.

Viven acá y no en `main` para que los routers (`app/routes/*`) puedan usarlas sin
importar el módulo que los monta — eso sería un ciclo.
"""
from __future__ import annotations

import asyncio

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from . import credential_store, credentials
from .auth import current_user
from .database import get_db
from .models import Conversation, User


async def run_sync(fn, *args, **kwargs):
    """Corre una función sync (los SDK de Huawei lo son) fuera del event loop.

    `asyncio.to_thread` copia el contexto, así que las creds del request viajan
    al thread — a diferencia de un ThreadPoolExecutor crudo (ver
    `credentials.bind_creds`).
    """
    return await asyncio.to_thread(fn, *args, **kwargs)


def require_cloud_creds(
    user: User = Depends(current_user), db: Session = Depends(get_db)
) -> credentials.Credentials:
    """Carga las creds Huawei del usuario (cifradas en DB), las publica en el
    ContextVar del request y las devuelve. 424 si el usuario no conectó Huawei.
    Respeta el header `X-Credential-Id` (multi-cuenta) seteado por el middleware."""
    cred_id = credentials.get_request_credential_id()
    if cred_id is not None:
        creds = credential_store.load_credential_by_id(db, user.id, cred_id)
    else:
        creds = credential_store.load_credentials(db, user.id)
    if creds is None:
        raise HTTPException(
            status_code=424,
            detail="No hay credenciales de Huawei Cloud conectadas. Conectá tu AK/SK primero.",
        )
    credentials.set_request_creds(creds)
    return creds


def require_owned_conversation(db: Session, conversation_id: int, user_id: int) -> Conversation:
    """Verifica que `conversation_id` pertenezca a `user_id`. 404 si no existe o es
    ajena (defensa IDOR: los endpoints de TF operan sobre el work dir del conv_id,
    así que sin este check un usuario podría correr terraform sobre conversaciones
    ajenas)."""
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    return conv
