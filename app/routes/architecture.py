"""Ruta del diagrama de arquitectura de la vista "How it works".

**Exige login.** El grafo en sí no es secreto —describe el diseño del sistema,
no la cuenta—, pero los conteos salen del catálogo real y del catálogo de
herramientas, y el resto de la app ya vive detrás del login. Un endpoint
público acá sería una excepción sin motivo, y el exporter de Prometheus ya
mostró lo que cuesta dejar uno abierto.

No toca la nube ni la base de Postgres, así que no pide credenciales de Huawei:
se puede abrir con la cuenta recién creada y sin AK/SK cargadas.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from .. import architecture
from ..auth import current_user
from ..models import User

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/architecture")
def get_architecture(user: User = Depends(current_user)) -> dict:
    """Nodos, aristas, recorrido guiado y los conteos reales del sistema."""
    return architecture.page_data()
