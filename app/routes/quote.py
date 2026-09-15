"""Rutas del cotizador: cotizar un paquete de ECS, guardarlo y exportarlo a Excel.

A diferencia del resto de `/api/obs/*`, cotizar **no exige credenciales**: si el
usuario tiene una cuenta conectada se cotiza con el rating de BSS (precio real de
esa cuenta, con su descuento de contrato); si no, se cae al catálogo de lista y
la respuesta lo dice. Pedir credenciales para ver un precio de lista sería una
barrera sin motivo.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import (
    credential_store,
    credentials,
    flavor_resolver,
    quote_export,
    quote_fleet,
    quote_service,
    quote_store,
)
from ..auth import current_user
from ..database import get_db
from ..deps import run_sync
from ..models import Quote, User
from ..quote_pricing import (
    PERIOD_MONTH,
    PERIOD_YEAR,
    VOLUME_TYPES,
    QuoteResult,
    compute_totals_by_status,
    period_label,
)
from ..quote_service import (
    DEFAULT_SYSTEM_DISK_GB,
    EIP_TYPES,
    OS_SUFFIX,
    Disk,
    EcsQuoteRequest,
    QuoteError,
)

logger = logging.getLogger(__name__)
router = APIRouter()


# --- Schemas ---------------------------------------------------------------


class DiskIn(BaseModel):
    # El tipo acepta el codigo o un alias hablado ("general purpose"); vacio
    # toma el default. `Disk` lo normaliza.
    type: str = Field("", description="Tipo de disco EVS: GPSSD, SAS, SATA… "
                                      "Vacío = propósito general.")
    size_gb: int = Field(..., gt=0)


class QuoteIn(BaseModel):
    """Pedido de cotización.

    `eip_mbps` en None (o ausente) significa **sin IP pública**: es un caso
    válido y frecuente, no un campo que falta.
    """
    region: str
    # O el flavor, o los specs. Si vienen los dos gana el flavor: quien lo
    # nombro sabe cual quiere.
    flavor: str = ""
    vcpus: int | None = Field(None, gt=0)
    ram_gb: float | None = Field(None, gt=0)
    system_disk: DiskIn | None = None
    qty: int = Field(1, gt=0)
    os_type: str = "linux"
    data_disks: list[DiskIn] = Field(default_factory=list)
    eip_mbps: int | None = None
    eip_type: str = "5_bgp"
    billing_mode: str = "on_demand"
    period_type: int | None = None
    period_num: int = 1
    availability_zone: str | None = None
    name: str = "Cotización ECS"


def _resolver_flavor(body: QuoteIn) -> tuple[str, dict | None]:
    """Devuelve (flavor, cómo se eligió). Sin specs, el flavor tal cual vino."""
    if body.flavor:
        return body.flavor, None
    if not body.vcpus or not body.ram_gb:
        raise QuoteError("give a flavor, or vcpus and ram_gb to pick one")
    r = flavor_resolver.resolve(region=body.region, vcpus=body.vcpus,
                                ram_gb=body.ram_gb, os_type=body.os_type)
    if r.elegido is None or r.elegido.flavor is None:
        raise QuoteError("; ".join(r.notas) or "no flavor matches those specs")

    def breve(c) -> dict:
        return {"flavor": c.flavor.name, "vcpus": c.flavor.vcpus,
                "ram_gb": round(c.flavor.ram_gb, 2), "hourly": c.hourly,
                "currency": c.currency, "caveat": c.flavor.salvedad}

    return r.elegido.flavor.name, {
        "chosen": breve(r.elegido),
        "alternatives": [breve(c) for c in r.alternativas],
        "rejected": [breve(c) for c in r.descartados],
        "exact": r.exacto,
        "notes": r.notas,
    }


def _to_request(body: QuoteIn, flavor: str | None = None) -> EcsQuoteRequest:
    sd = body.system_disk
    return EcsQuoteRequest(
        region=body.region,
        flavor=flavor or body.flavor,
        system_disk=Disk(sd.type if sd else "",
                         sd.size_gb if sd else DEFAULT_SYSTEM_DISK_GB),
        qty=body.qty,
        os_type=body.os_type,
        data_disks=[Disk(d.type, d.size_gb) for d in body.data_disks],
        eip_mbps=body.eip_mbps,
        eip_type=body.eip_type,
        billing_mode=body.billing_mode,
        period_type=body.period_type,
        period_num=body.period_num,
        availability_zone=body.availability_zone,
    )




def _result_dict(r: QuoteResult) -> dict:
    return {
        "lines": [quote_store.line_dict(ln) for ln in r.lines],
        "totals": r.totals,
        "billing_mode": r.billing_mode,
        "period_type": r.period_type,
        "period_num": r.period_num,
        "source": r.source,
        "warnings": r.warnings,
        "priced_count": len(r.priced),
        "unpriced_count": len(r.unpriced),
        # Como se llama el importe en este modo: en prepago anual el amount es
        # el total del año, no un mensual. La UI lo usa para el rotulo.
        "period_label": period_label(r.billing_mode, r.period_type, r.period_num),
    }


def _bind_creds_if_any(user: User, db: Session) -> bool:
    """Publica las creds del usuario en el contexto si las tiene. No exige.
    Devuelve si quedó una cuenta conectada (o sea, si se puede usar BSS)."""
    cred_id = credentials.get_request_credential_id()
    if cred_id is not None:
        creds = credential_store.load_credential_by_id(db, user.id, cred_id)
    else:
        creds = credential_store.load_credentials(db, user.id)
    if creds is not None:
        credentials.set_request_creds(creds)
    return credentials.is_configured()


# --- Metadatos para poblar el formulario -----------------------------------


@router.get("/api/quote/meta")
async def quote_meta(user: User = Depends(current_user)):
    """Opciones válidas del cotizador. El front las usa para armar los selects:
    hardcodearlas en el JS las deja desincronizadas del backend."""
    return {
        "volume_types": [{"code": k, "label": v} for k, v in VOLUME_TYPES.items()],
        "eip_types": [{"code": k, "label": v} for k, v in EIP_TYPES.items()],
        "os_types": list(OS_SUFFIX),
        "billing_modes": [
            {"code": "on_demand", "label": "Pay per use"},
            {"code": "prepaid", "label": "Prepaid"},
            {"code": "reserved", "label": "Reserved instance (RI)"},
        ],
        "period_types": [
            {"code": PERIOD_MONTH, "label": "Monthly"},
            {"code": PERIOD_YEAR, "label": "Yearly"},
        ],
        "default_system_disk_gb": quote_service.DEFAULT_SYSTEM_DISK_GB,
    }


# --- Cotizar ---------------------------------------------------------------


@router.post("/api/quote")
async def create_quote(
    body: QuoteIn,
    save: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Cotiza el paquete. Con `?save=true` además lo guarda y devuelve el id."""
    has_creds = _bind_creds_if_any(user, db)
    try:
        # Resolver el flavor tambien puede fallar por pedido invalido (specs que
        # no existen), y eso es un 400 igual que un tipo de disco desconocido.
        flavor, eleccion = await run_sync(_resolver_flavor, body)
        req = _to_request(body, flavor)
        result = await run_sync(quote_service.quote_ecs, req, None, has_creds)
    except (QuoteError, flavor_resolver.FlavorError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    if eleccion:
        # Lo que el resolver decidió tiene que quedar en la cotización misma
        # (snapshot y Excel), no sólo en esta respuesta.
        quote_service.anotar_flavor(result, eleccion["notes"], eleccion["chosen"].get("caveat"))
    out = _result_dict(result)
    if eleccion:
        # Como se eligio el flavor: la UI lo muestra para que "el mas barato"
        # se pueda ver contra que compitio.
        out["flavor_choice"] = eleccion
    if save:
        out["id"] = _persist(db, user, body, result)
    return out


# --- Cotizar una infra entera ----------------------------------------------


class FleetItemIn(BaseModel):
    """Un servidor del inventario. Mismos campos que `QuoteIn` menos los que son
    de la cotización entera (modo de facturación, período)."""
    name: str = ""
    qty: int = Field(1, gt=0)
    flavor: str = ""
    vcpus: int | None = Field(None, gt=0)
    ram_gb: float | None = Field(None, gt=0)
    os_type: str = "linux"
    system_disk: DiskIn | None = None
    data_disks: list[DiskIn] = Field(default_factory=list)
    eip_mbps: int | None = None
    eip_type: str = "5_bgp"
    # Sólo si ese servidor va a otra región que el resto.
    region: str = ""


class FleetIn(BaseModel):
    region: str
    items: list[FleetItemIn] = Field(..., min_length=1)
    billing_mode: str = "on_demand"
    period_type: int | None = None
    period_num: int = 1
    name: str = "Infra quote"


@router.post("/api/quote/fleet")
async def create_fleet_quote(
    body: FleetIn,
    save: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Cotiza N servidores distintos como una sola cotización.

    Es el mismo camino que usa el chat cuando le pasás el inventario de un
    cliente: un total, el costo de cada servidor, y las filas que no se pudieron
    cotizar aparte con su motivo en vez de desaparecer del total.
    """
    has_creds = _bind_creds_if_any(user, db)
    items = [i.model_dump() for i in body.items]
    try:
        flota = await run_sync(
            quote_fleet.quote_fleet, items, body.region, body.billing_mode,
            body.period_type, body.period_num, None, has_creds,
        )
    except (QuoteError, flavor_resolver.FlavorError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    out = _result_dict(flota.result)
    out["servers"] = [{
        "name": it.name, "flavor": it.req.flavor, "qty": it.req.qty,
        "totals": it.totals, "flavor_choice": it.flavor_choice,
    } for it in flota.items]
    out["not_quoted"] = [{"name": n, "reason": m} for n, m in flota.errores]
    if save:
        out["id"] = quote_store.guardar(db, user.id, body.name, body.region,
                                        body.model_dump(), flota.result)
    return out


def _persist(db: Session, user: User, body: QuoteIn, result: QuoteResult) -> int:
    return quote_store.guardar(db, user.id, body.name, body.region,
                               body.model_dump(), result)


# --- Persistencia ----------------------------------------------------------


@router.get("/api/quote")
async def list_quotes(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = (
        db.query(Quote).filter(Quote.user_id == user.id)
        .order_by(Quote.created_at.desc()).limit(200).all()
    )
    return {"items": [{
        "id": q.id, "name": q.name, "region": q.region,
        "billing_mode": q.billing_mode, "source": q.source,
        "totals": json.loads(q.totals_json or "{}"),
        "currency": q.currency,
        "created_at": q.created_at.isoformat() if q.created_at else None,
    } for q in rows]}


def _get_owned(db: Session, user: User, quote_id: int) -> Quote:
    """Una cotización sólo la ve su dueño. El filtro por user_id va en el query,
    no en un if después: así un id ajeno es 404, no 403 — no confirma que exista."""
    q = db.query(Quote).filter(Quote.id == quote_id, Quote.user_id == user.id).first()
    if q is None:
        raise HTTPException(status_code=404, detail="Cotización no encontrada")
    return q


@router.get("/api/quote/{quote_id}")
async def get_quote(quote_id: int, user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    q = _get_owned(db, user, quote_id)
    return {
        "id": q.id, "name": q.name, "region": q.region,
        "billing_mode": q.billing_mode, "period_type": q.period_type,
        "period_num": q.period_num, "source": q.source, "currency": q.currency,
        "request": json.loads(q.request_json),
        "lines": json.loads(q.lines_json),
        "totals": json.loads(q.totals_json or "{}"),
        "created_at": q.created_at.isoformat() if q.created_at else None,
    }


@router.delete("/api/quote/{quote_id}")
async def delete_quote(quote_id: int, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    q = _get_owned(db, user, quote_id)
    db.delete(q)
    db.commit()
    return {"ok": True}


# --- Export ----------------------------------------------------------------

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _safe_filename(name: str) -> str:
    """El nombre lo escribe el usuario y viaja en un header HTTP. Se queda sólo
    con caracteres inocuos: comillas y saltos permitirían inyectar directivas en
    Content-Disposition."""
    keep = [c if (c.isalnum() or c in " -_") else "_" for c in name]
    return ("".join(keep).strip() or "cotizacion")[:80]


@router.get("/api/quote/{quote_id}/export.xlsx")
async def export_quote(quote_id: int, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    """Excel de una cotización guardada — el snapshot, no un precio de hoy."""
    q = _get_owned(db, user, quote_id)
    lines = [quote_store.line_from_dict(d) for d in json.loads(q.lines_json)]
    result = QuoteResult(
        lines=lines,
        totals=json.loads(q.totals_json or "{}"),
        billing_mode=q.billing_mode,
        period_type=q.period_type,
        period_num=q.period_num or 1,
        source=q.source,
    )
    # El snapshot guarda las líneas, no los totales por status ni el coverage:
    # se recomputan de las líneas. Sin esto la hoja Summary salía con
    # "Quoted in Huawei" vacío y "Coverage n/a" en toda cotización exportada
    # desde el historial, que es justamente la que se le manda al cliente.
    result.quoted_totals, result.passthrough_totals, result.not_covered_totals = (
        compute_totals_by_status(lines)
    )
    total_origen = sum(ln.source_cost for ln in lines if ln.source_cost)
    if total_origen > 0:
        cotizado = sum(ln.source_cost for ln in lines
                       if ln.status == "QUOTED" and ln.source_cost)
        result.coverage_pct = round(cotizado / total_origen * 100, 1)
    data = await run_sync(quote_export.to_bytes, result, q.name, q.region,
                          q.created_at or datetime.now(UTC))
    fname = f"{_safe_filename(q.name)}.xlsx"
    return Response(content=data, media_type=_XLSX_MIME, headers={
        "Content-Disposition": f'attachment; filename="{fname}"'
    })




@router.post("/api/quote/export.xlsx")
async def export_adhoc(body: QuoteIn, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    """Excel de una cotización sin guardar — para bajar el archivo y listo."""
    has_creds = _bind_creds_if_any(user, db)
    try:
        flavor, _ = await run_sync(_resolver_flavor, body)
        result = await run_sync(quote_service.quote_ecs, _to_request(body, flavor),
                                None, has_creds)
    except (QuoteError, flavor_resolver.FlavorError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    data = await run_sync(quote_export.to_bytes, result, body.name, body.region, None)
    fname = f"{_safe_filename(body.name)}.xlsx"
    return Response(content=data, media_type=_XLSX_MIME, headers={
        "Content-Disposition": f'attachment; filename="{fname}"'
    })
