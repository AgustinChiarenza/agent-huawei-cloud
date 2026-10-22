"""Rutas del módulo de Landing Zone: organigrama y altas de OU, usuario y acceso.

Las lecturas **no exigen credenciales**: sin cuenta conectada (o sin landing
zone montado) devuelven el organigrama de demo con `source: "demo"`, para que la
pantalla se pueda abrir y entender igual. Las escrituras sí las exigen, porque
crean cosas de verdad en la organización.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import credential_store, credentials, landing_zone_service
from ..auth import current_user
from ..database import get_db
from ..deps import require_cloud_creds, run_sync
from ..landing_zone import LandingZoneError, SinAccesoAOrganizacion
from ..models import User

logger = logging.getLogger(__name__)
router = APIRouter()

# Región por defecto para pegarle a RGC. RGC vive en la home region del landing
# zone; mientras no haya ninguno montado, la que use la cuenta alcanza.
REGION_DEFAULT = "la-south-2"


class OuIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    parent_id: str = Field(..., min_length=1)
    region: str = REGION_DEFAULT


class UserIn(BaseModel):
    identity_store_id: str = Field(..., min_length=1)
    user_name: str = Field(..., min_length=2, max_length=128)
    email: str = Field(..., min_length=3)
    first_name: str = Field(..., min_length=1)
    last_name: str = Field(..., min_length=1)
    display_name: str = ""


class AccessIn(BaseModel):
    """Alta de acceso completa: permission set + políticas + asignación."""

    instance_id: str = Field(..., min_length=1)
    # El API corta el nombre en 32; lo validamos acá para fallar con un mensaje
    # claro en vez de con un 400 del lado de Huawei.
    permission_set_name: str = Field(..., min_length=1, max_length=32)
    policy_ids: list[str] = Field(default_factory=list)
    account_id: str = Field(..., min_length=1)
    principal_id: str = Field(..., min_length=1)
    principal_type: str = "USER"
    description: str = ""
    session_duration: str = "PT4H"


def _bind_creds_if_any(user: User, db: Session) -> bool:
    """Publica las creds si las hay, sin exigirlas (mismo criterio que quote)."""
    cred_id = credentials.get_request_credential_id()
    if cred_id is not None:
        creds = credential_store.load_credential_by_id(db, user.id, cred_id)
    else:
        creds = credential_store.load_credentials(db, user.id)
    if creds is not None:
        credentials.set_request_creds(creds)
    return credentials.is_configured()


@router.get("/api/lz/org")
async def get_org(
    region: str = REGION_DEFAULT,
    demo: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Organigrama: árbol de OUs con sus cuentas + lo que se sabe de Identity
    Center. Cae a demo si no hay credenciales o no hay landing zone."""
    tiene_creds = _bind_creds_if_any(user, db)
    try:
        return await run_sync(
            landing_zone_service.organigrama, region, demo or not tiene_creds
        )
    except LandingZoneError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.post("/api/lz/ou", status_code=201)
async def post_ou(
    body: OuIn,
    _creds=Depends(require_cloud_creds),
):
    try:
        return await run_sync(
            landing_zone_service.nueva_ou, body.region, body.name, body.parent_id
        )
    except SinAccesoAOrganizacion as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except LandingZoneError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.post("/api/lz/user", status_code=201)
async def post_user(
    body: UserIn,
    _creds=Depends(require_cloud_creds),
):
    try:
        return await run_sync(
            landing_zone_service.nuevo_usuario,
            body.identity_store_id,
            body.user_name,
            body.email,
            body.first_name,
            body.last_name,
            body.display_name,
        )
    except SinAccesoAOrganizacion as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except LandingZoneError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.post("/api/lz/access", status_code=201)
async def post_access(
    body: AccessIn,
    _creds=Depends(require_cloud_creds),
):
    """Encadena los tres pasos del alta. Si se corta en el medio devuelve 207
    con `steps`: lo que quedó creado importa tanto como el error."""
    try:
        out = await run_sync(
            landing_zone_service.alta_de_acceso,
            body.instance_id,
            body.permission_set_name,
            body.policy_ids,
            body.account_id,
            body.principal_id,
            body.principal_type,
            body.description,
            body.session_duration,
        )
    except SinAccesoAOrganizacion as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except LandingZoneError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e

    if not out.get("ok"):
        # 207: parte se creó y parte no. Un 500 pelado escondería que el
        # permission set ya existe y que reintentar igual va a chocar.
        return JSONResponse(status_code=207, content=out)
    return out
