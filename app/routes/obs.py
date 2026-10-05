"""Rutas de observabilidad: inventario, métricas y facturación en vivo.

Extraído de `main` (convención del proyecto: archivos < 800 líneas). Las llamadas
al SDK de Huawei son síncronas y se despachan con `run_sync` para no bloquear el
event loop; toda la lógica vive en `observability_service` / `obs_billing`.

Todo endpoint de acá exige credenciales del usuario vía `require_cloud_creds`
(424 si no conectó Huawei) — la única excepción es /api/obs/status, cuya
respuesta es justamente si hay credenciales o no.
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import credential_store, credentials, obs_regions, observability_service
from ..auth import current_user
from ..database import get_db
from ..deps import require_cloud_creds, run_sync
from ..models import User
from ..obs_client import ObsError
from ..schemas import ObsMetricRequest, ObsResourceMetricsRequest

logger = logging.getLogger(__name__)

router = APIRouter()

# --- Observabilidad (Huawei Cloud en tiempo real) ---
# Las llamadas SDK son síncronas; las despachamos al executor para no bloquear
# el event loop. Toda la capa vive en `observability_service`.


@router.get("/api/obs/status")
async def obs_status(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """¿Hay creds y se puede resolver project_id? Sin lanzar si falta login.
    Único endpoint /obs/* que NO exige creds: su respuesta es justamente si las hay."""
    # Respeta X-Credential-Id como el resto de /obs/*: si no, el selector de
    # cuenta del topbar mostraba el estado de la cuenta activa, no de la elegida.
    cred_id = credentials.get_request_credential_id()
    if cred_id is not None:
        creds = credential_store.load_credential_by_id(db, user.id, cred_id)
    else:
        creds = credential_store.load_credentials(db, user.id)
    if creds is not None:
        credentials.set_request_creds(creds)
    if not credentials.is_configured():
        return {"configured": False, "region": credentials.DEFAULT_REGION}
    try:
        return await run_sync(observability_service.account_summary)
    except ObsError as e:
        return {"configured": True, "error": str(e)}


@router.get("/api/obs/account")
async def obs_account(_creds: credentials.Credentials = Depends(require_cloud_creds)):
    try:
        return await run_sync(observability_service.account_summary)
    except ObsError as e:
            raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/obs/regions")
async def obs_regiones(_creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Regiones donde la cuenta tiene proyecto habilitado (descubiertas vía IAM).

    Es lo que alimenta el selector de región del inventario. Si el descubrimiento
    falla devuelve al menos la del login, nunca vacío."""
    regiones = await run_sync(obs_regions.regiones_a_mirar, None)
    return {"regiones": regiones, "login": credentials.resolve_creds().region}


@router.get("/api/obs/resources")
async def obs_resources(types: str | None = None, tag: str | None = None,
                        regiones: str | None = None,
                        _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Inventario de recursos (listers ricos). ?types=ecs,rds,cce filtra por servicio;
    ?tag=k=v filtra por tag client-side; ?regiones=a,b acota el fan-out
    multi-región (default: todas las de la cuenta)."""
    type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
    region_list = [r.strip() for r in regiones.split(",") if r.strip()] if regiones else None
    try:
        items = await run_sync(observability_service.list_resources, type_list, region_list)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if tag and "=" in tag:
        k, v = tag.split("=", 1)
        items = [r for r in items if (r.get("tags") or {}).get(k) == v]
    return {"items": items}


@router.get("/api/obs/resources/all")
async def obs_resources_all(
    region: str | None = None,
    type: str | None = None,
    tags: str | None = None,
    name: str | None = None,
    limit: int = 1000,
    _creds: credentials.Credentials = Depends(require_cloud_creds),
):
    """Inventario de TODA la cuenta vía RMS. ?tags=k=v,k2=v2 filtra por tags."""
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
    try:
        items = await run_sync(
            observability_service.list_all_resources,
            region, type, tag_list, name, limit,
        )
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"items": items}


@router.get("/api/obs/tags")
async def obs_tags(_creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Todas las tags de la cuenta (dropdown de filtro). Vía RMS."""
    try:
        return {"tags": await run_sync(observability_service.list_all_tags)}
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/obs/metrics")
async def obs_metrics(req: ObsMetricRequest, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    try:
        return await run_sync(
            observability_service.get_metric,
            req.namespace, req.metric_name, req.dim_key, req.dim_value,
            period=req.period, window_min=req.window_min,
        )
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/obs/resources/metrics")
async def obs_resource_metrics(req: ObsResourceMetricsRequest, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Todas las métricas clave de un recurso (live)."""
    try:
        return {"metrics": await run_sync(
            observability_service.resource_metrics,
            req.resource_type, req.resource_id,
            window_min=req.window_min, period=req.period,
        )}
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/obs/overview")
async def obs_overview(window_min: int = 15, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    try:
        return await run_sync(observability_service.overview, window_min)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/obs/ecs/billing/overview")
async def obs_ecs_billing_overview(cycle: str | None = None, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """KPIs de facturación ECS de la flota para el ciclo YYYY-MM (default: mes corriente)."""
    try:
        return await run_sync(observability_service.ecs_billing_overview, cycle)
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/obs/ecs/billing")
async def obs_ecs_billing(req: dict, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Costo de una ECS puntual (preciso, usa CES para horas encendida).
    Body: {id,...} + optional `cycle` (YYYY-MM)."""
    try:
        cycle = req.get("cycle") if isinstance(req, dict) else None
        return await run_sync(observability_service.ecs_billing, req, cycle)
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/obs/ecs/billing/history")
async def obs_ecs_billing_history(months: int = 6, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Serie mensual de costo de la flota ECS (BSS exacto por ciclo). ?months=1..24."""
    try:
        return await run_sync(observability_service.ecs_billing_history, months)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/obs/billing/breakdown")
async def obs_billing_breakdown(cycle: str | None = None, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Breakdown de consumo de un ciclo por servicio y por recurso (BSS exacto).
    Incluye recursos dados de baja y ModelArts/MaaS. ?cycle=YYYY-MM (default: corriente)."""
    try:
        return await run_sync(observability_service.bss_cycle_breakdown, cycle)
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/obs/billing/daily")
async def obs_billing_daily(
    start: str | None = None,
    end: str | None = None,
    _creds: credentials.Credentials = Depends(require_cloud_creds),
):
    """Costo diario desglosado por servicio vía ListCosts (BSS Intl).
    ?start=YYYY-MM-DD&end=YYYY-MM-DD (default: últimos 30 días hasta hoy)."""
    try:
        return await run_sync(observability_service.bss_daily_breakdown, start, end)
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/obs/ecs/billing/resource/history")
async def obs_ecs_resource_history(req: dict, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Serie mensual de costo de UNA ECS (BSS exacto por ciclo).
    Body: {id, name?, flavor?, region?} + optional `months` (1..24)."""
    try:
        months = req.get("months", 6) if isinstance(req, dict) else 6
        return await run_sync(observability_service.ecs_resource_history, req, months)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/finops/rightsizing")
async def finops_rightsizing(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Recomendaciones de rightsizing: ECS RUNNING con CPU < umbral (7d) → flavor más chico + ahorro $."""
    require_cloud_creds(user, db)
    from .. import rightsizing
    return {"recommendations": await run_sync(rightsizing.rightsizing_recommendations),
            "cpu_threshold": rightsizing.RIGHTSIZING_CPU_PCT,
            "window_days": rightsizing.RIGHTSIZING_WINDOW_DAYS}


@router.get("/api/obs/pods/costs")
async def obs_pod_costs(
    window_hours: float = 24.0,
    region: str | None = None,
    reconcile: bool = True,
    cycle: str | None = None,
    _creds: credentials.Credentials = Depends(require_cloud_creds),
):
    """Costo por pod: reparte el precio del nodo entre los pods que corren encima.

    Necesita el Prometheus del cluster (POD_METRICS_PROM_URL) — CES expone CCE a
    nivel cluster y no sirve para repartir. ?window_hours=24&region=la-south-2.

    Por default cada nodo se corrige con su tarifa efectiva real de BSS
    (`amount / horas facturadas` del ciclo), que en esta cuenta está bastante
    abajo del precio de lista. `?reconcile=false` deja el precio de catálogo;
    `?cycle=YYYY-MM` toma la tarifa de otro ciclo. Qué base terminó usando la
    respuesta lo dice `cost_basis`, y el detalle por nodo, `nodes[].billing`.
    """
    from .. import pod_cost_service
    from ..pod_metrics import PodMetricsError
    if not 0 < window_hours <= 24 * 31:
        raise HTTPException(status_code=400, detail="window_hours fuera de rango (0, 744]")
    try:
        return await run_sync(pod_cost_service.costo_por_pod, window_hours, region,
                              reconcile, cycle)
    except PodMetricsError as e:
        # 424 como el resto de /obs/*: falta una dependencia externa, no es un
        # error del pedido.
        raise HTTPException(status_code=424, detail=str(e))
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/obs/stream")
async def obs_stream(window_min: int = 15, interval_sec: int = 10, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """SSE: emite un overview cada `interval_sec` para el dashboard en vivo."""
    import asyncio
    import json as _json
    import time as _time

    from fastapi.responses import StreamingResponse

    # Cap de duración: evita conexiones SSE colgadas indefinidamente. Default 1h.
    max_sec = int(os.getenv("SSE_MAX_SEC", "3600"))

    async def event_gen(creds=_creds):
        t0 = _time.monotonic()
        while _time.monotonic() - t0 < max_sec:
            # El generador se consume fuera del scope del request: republicamos
            # las creds del usuario en cada vuelta (antes esto funcionaba sólo
            # por el fallback global a la cuenta del operador).
            credentials.set_request_creds(creds)
            try:
                data = await run_sync(observability_service.overview, window_min)
                yield f"data: {_json.dumps(data, ensure_ascii=False)}\n\n"
            except ObsError as e:
                yield f"data: {_json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(max(2, interval_sec))
        yield f"data: {_json.dumps({'type': 'close', 'reason': 'max_duration'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")
