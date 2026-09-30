"""Facturación BSS y costos de ECS de Huawei Cloud.

Extraído de observability_service.py (split por tamaño). Funciones de billing:
ciclos, horas-on-range, costo por instancia, overview de billing, historial
multi-mes, breakdown por servicio y prewarm del cache BSS.

Síncrono (el SDK lo es); los endpoints de FastAPI lo envuelven en executor.
"""
from __future__ import annotations

import datetime as _dt  # noqa: E402
import logging
import time
from typing import Any

from . import credentials, ecs_pricing, obs_client
from .obs_client import ObsError
from .obs_regions import translate_region
from .observability_service import (
    _bss_disk_get,
    _bss_disk_set,
    _is_closed_cycle,
    get_metric,
    list_resources,
)

logger = logging.getLogger(__name__)


# --- Billing ECS (FinOps por instancia, desde catálogo de precios) -----------



def _parse_cycle(cycle: str | None) -> _dt.datetime:
    """Valida y devuelve el primer día (UTC) de un ciclo YYYY-MM.
    None o vacío → mes corriente. Lanza ValueError si el formato es inválido."""
    now = _dt.datetime.now(_dt.UTC)
    if not cycle:
        return _dt.datetime(now.year, now.month, 1, tzinfo=_dt.UTC)
    try:
        y, m = (int(x) for x in cycle.split("-"))
        return _dt.datetime(y, m, 1, tzinfo=_dt.UTC)
    except (ValueError, AttributeError) as e:
        raise ValueError(f"Ciclo inválido '{cycle}' (esperado YYYY-MM)") from e


def _cycle_bounds_ms(cycle: str | None = None) -> tuple[int, int, bool]:
    """(inicio, fin) del ciclo YYYY-MM en ms + flag `is_current`.
    Para el mes corriente, fin = ahora (mes abierto). Para meses pasados,
    fin = último instante del mes (mes cerrado)."""
    start = _parse_cycle(cycle)
    now = _dt.datetime.now(_dt.UTC)
    is_current = (start.year == now.year and start.month == now.month)
    if is_current:
        end = now
    else:
        import calendar as _cal
        last_day = _cal.monthrange(start.year, start.month)[1]
        end = _dt.datetime(start.year, start.month, last_day, 23, 59, 59,
                           tzinfo=_dt.UTC)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000), is_current


def _month_bounds_ms() -> tuple[int, int]:
    """(inicio de mes UTC → ahora) en ms. Back-compat para callers legacy."""
    frm, to, _ = _cycle_bounds_ms(None)
    return frm, to


def _hours_in_month(now: _dt.datetime) -> float:
    import calendar as _cal
    return _cal.monthrange(now.year, now.month)[1] * 24.0


def _hours_on_range(instance_id: str, from_ms: int, to_ms: int, period: int = 300) -> float:
    """Horas encendida en [from,to] vía CES cpu_util (solo reporta si running)."""
    try:
        m = get_metric("SYS.ECS", "cpu_util", "instance_id", instance_id,
                       period=period, _from_ms=from_ms, _to_ms=to_ms, _filter="average")
    except Exception:  # noqa: BLE001
        return 0.0
    pts = [p for p in m["points"] if p.get("avg") is not None]
    return round(len(pts) * period / 3600.0, 2)


def _normalize_mode(cm: str | None) -> tuple[str, bool]:
    """metadata.charging_mode: '0' = postpaid (pay-per-use), '1' = prepaid (yearly/monthly)."""
    if cm == "0":
        return "pay_per_use", False
    if cm == "1":
        return "yearly_monthly", False
    return "pay_per_use", True


def _parse_created(created: str | None) -> _dt.datetime | None:
    if not created:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            d = _dt.datetime.strptime(created, fmt)  # noqa: DTZ007 — el tz se completa abajo
            if d.tzinfo is None:
                d = d.replace(tzinfo=_dt.UTC)
            return d
        except ValueError:
            continue
    return None


def ecs_billing(instance: dict, cycle: str | None = None) -> dict:
    """Costo de una ECS desde el catálogo + CES (horas encendida del ciclo).

    `instance`: dict con id, flavor, region, created, charging_mode, status.
    `cycle`: YYYY-MM. None → mes corriente. Para meses pasados el mes está
    cerrado → projected == consumed, hours_remaining == 0.
    """
    iid = instance.get("id")
    flavor = instance.get("flavor")
    region = instance.get("region")
    mode, inferred = _normalize_mode(instance.get("charging_mode"))
    prices = ecs_pricing.lookup_price(region, flavor)

    start = _parse_cycle(cycle)
    frm_ms, to_ms, is_current = _cycle_bounds_ms(cycle)
    hours_elapsed = round((to_ms - frm_ms) / 3600000.0, 2)
    hours_total = _hours_in_month(start)
    hours_remaining = round(hours_total - hours_elapsed, 2) if is_current else 0.0

    hours_on_month: float | None = None
    consumed_month: float | None = None
    projected_month: float | None = None
    total_since_creation: float | None = None
    unit_price: float | None = None
    unit_label = ""
    source = "none"

    if prices:
        if mode == "pay_per_use":
            unit_price = prices["ondemand_hourly"]
            unit_label = "hora"
        elif mode == "ri":
            unit_price = prices["ri_hourly"] or prices["ondemand_hourly"]
            unit_label = "hora RI"

    # --- BSS: horas y costo EXACTOS del ciclo (billing real) ---
    cycle_str = start.strftime("%Y-%m")
    bss = bss_ecs_usage(cycle_str)
    bss_row = bss.get(iid) if bss else None
    if bss_row is not None and mode in ("pay_per_use", "ri"):
        hours_on_month = round(bss_row["usage_sec"] / 3600.0, 2)
        consumed_month = round(bss_row["amount"], 2)
        if bss_row["unit_price"]:
            unit_price = bss_row["unit_price"]
        if unit_price:
            projected_month = round(consumed_month + max(0, hours_remaining) * unit_price, 2)
        source = "bss"
    elif prices and mode in ("pay_per_use", "ri") and unit_price is not None:
        # Fallback CES 5-min (±5 min por ciclo on/off)
        hours_on_month = _hours_on_range(iid, frm_ms, to_ms, period=300)
        consumed_month = round(hours_on_month * unit_price, 2)
        projected_month = round(consumed_month + max(0, hours_remaining) * unit_price, 2)
        if is_current:
            total_since_creation = _lifetime_cost(iid, instance.get("created"), unit_price)
        source = "ces_estimate"
    elif prices and mode == "yearly_monthly":
        monthly_fee = prices["monthly"]
        unit_price = monthly_fee
        unit_label = "mes"
        consumed_month = monthly_fee
        projected_month = monthly_fee
        created_dt = _parse_created(instance.get("created"))
        if created_dt and monthly_fee:
            # Meses facturados hasta el ciclo consultado (no hasta hoy).
            anchor = start
            months = max(
                1,
                (anchor.year - created_dt.year) * 12 + (anchor.month - created_dt.month),
            )
            total_since_creation = round(months * monthly_fee, 2)
        source = "catalog"

    return {
        "id": iid,
        "name": instance.get("name"),
        "flavor": flavor,
        "region": region,
        "mode": mode,
        "mode_inferred": inferred,
        "status": instance.get("status"),
        "created": instance.get("created"),
        "prices_found": prices is not None,
        "resource_spec": prices.get("resource_spec") if prices else None,
        "unit_price": unit_price,
        "unit_label": unit_label,
        "cycle": cycle_str,
        "is_current_month": is_current,
        "hours_on_month": hours_on_month,
        "hours_elapsed_month": hours_elapsed,
        "hours_total_month": hours_total,
        "consumed_month": consumed_month,
        "projected_month": projected_month,
        "total_since_creation": total_since_creation,
        "source": source,
        "fetched_at": int(time.time() * 1000),
    }


def _lifetime_cost(iid: str | None, created: str | None, unit_price: float) -> float | None:
    """Costo desde creación = horas encendida desde created × unit. CES acota a
    ~30 días; si la ECS es más vieja, devolvemos None (no inventamos)."""
    created_dt = _parse_created(created)
    if not created_dt or not iid or not unit_price:
        return None
    now = _dt.datetime.now(_dt.UTC)
    from_ms = int(created_dt.timestamp() * 1000)
    to_ms = int(now.timestamp() * 1000)
    if (to_ms - from_ms) > 30 * 24 * 3600 * 1000:
        return None  # fuera del rango práctico de CES
    hours = _hours_on_range(iid, from_ms, to_ms, period=3600)
    return round(hours * unit_price, 2)


# --- BSS Intl: horas y costo EXACTOS por recurso (billing real) -------------
# Todo cache de billing (memoria y disco) lleva la huella de la cuenta en la
# key. Sin esa dimensión, el primer tenant que consultara un ciclo le serviría
# SU factura a todos los demás, y el cache en disco de meses cerrados la
# dejaría ahí para siempre.
def _acct() -> str:
    """Huella de la cuenta Huawei activa. Lanza ObsError si no hay creds — que es
    lo correcto: sin cuenta no hay nada que cachear ni que devolver."""
    return obs_client.account_fingerprint()


_bss_cache: dict[str, Any] = {"key": None, "ts": 0.0, "data": None}
_bss_cache_lock = __import__("threading").Lock()
_BSS_CACHE_TTL = 300.0  # 5 min


def bss_ecs_usage(cycle: str | None = None) -> dict[str, dict] | None:
    """Mapa {resource_id: {usage_sec, amount, unit_price, name}} desde BSS Intl
    para el ciclo (mes YYYY-MM). None si BSS no disponible (sin SDK/permiso).
    Cacheado 5 min por (cuenta, ciclo). usage_measure_id=6 → segundos."""
    now = _dt.datetime.now(_dt.UTC)
    cycle = cycle or now.strftime("%Y-%m")
    acct = _acct()
    mem_key = (acct, cycle)
    with _bss_cache_lock:
        if _bss_cache["key"] == mem_key and _bss_cache["data"] is not None \
                and time.time() - _bss_cache["ts"] < _BSS_CACHE_TTL:
            return _bss_cache["data"]
    # Mes cerrado → cache en disco permanente (la facturación no cambia).
    disk_key = f"ecs_{_BSS_CACHE_VER}_{acct}_{cycle}"
    if _is_closed_cycle(cycle):
        cached = _bss_disk_get(disk_key)
        if cached is not None:
            with _bss_cache_lock:
                _bss_cache.update(key=mem_key, ts=time.time(), data=cached)
            return cached
    try:
        from huaweicloudsdkbssintl.v2 import ListCustomerselfResourceRecordsRequest
        c = obs_client.bss_client()
        by_id: dict[str, dict] = {}
        off = 0
        for _ in range(50):  # tope 5000 records
            req = ListCustomerselfResourceRecordsRequest(
                cycle=cycle, cloud_service_type="hws.service.type.ec2",
                limit=100, offset=off, statistic_type=_BSS_STAT_CICLO,
            )
            resp = obs_client.con_reintento_dns(
                lambda req=req: c.list_customerself_resource_records(req), que="bss ecs")
            page = getattr(resp, "fee_records", None) or []
            for r in page:
                rid = getattr(r, "resource_id", None)
                if not rid:
                    continue
                d = by_id.setdefault(rid, {"usage_sec": 0.0, "amount": 0.0, "unit_price": None, "name": None})
                d["usage_sec"] += float(getattr(r, "usage", 0) or 0)
                d["amount"] += float(getattr(r, "amount", 0) or 0)
                if d["unit_price"] is None and getattr(r, "unit_price", None):
                    d["unit_price"] = float(r.unit_price)
                if d["name"] is None and getattr(r, "resource_name", None):
                    d["name"] = r.resource_name
            if len(page) < 100:
                break
            off += 100
        else:
            # Se llegó al tope de 50 páginas (5000 records) — avisar que
            # puede haber más records que no se incluyeron.
            logger.warning("bss_ecs_usage: tope de 5000 records en %s — puede haber más", cycle)
        with _bss_cache_lock:
            _bss_cache.update(key=mem_key, ts=time.time(), data=by_id)
        if _is_closed_cycle(cycle):
            _bss_disk_set(disk_key, by_id)
        return by_id
    except ObsError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("BSS ecs usage falló: %s", e)
        return None


# key: (huella de cuenta, ciclo YYYY-MM)
_billing_cache: dict[tuple[str, str], Any] = {}
_BILLING_CACHE_TTL = 45.0


def _row_billing(r: dict, frm_ms: int, to_ms: int, hours_elapsed: float,
                 hours_remaining: float, bss: dict | None, is_current: bool) -> dict:
    """Costo de una ECS para la overview. BSS (exacto) primero; fallback CES."""
    mode, _ = _normalize_mode(r.get("charging_mode"))
    prices = ecs_pricing.lookup_price(r.get("region"), r.get("flavor"))
    spend = 0.0
    proj = 0.0
    hours_on: float | None = None
    estimated = False
    source = "none"

    bss_row = bss.get(r.get("id")) if bss else None
    if bss_row is not None and mode in ("pay_per_use", "ri"):
        hours_on = round(bss_row["usage_sec"] / 3600.0, 2)
        spend = bss_row["amount"]
        u = bss_row["unit_price"] or (prices["ondemand_hourly"] if prices else None)
        if u:
            proj = spend + max(0.0, hours_remaining) * u
        source = "bss"
    elif prices and mode in ("pay_per_use", "ri"):
        u = prices["ri_hourly"] or prices["ondemand_hourly"] if mode == "ri" else prices["ondemand_hourly"]
        if u:
            hours_on = _hours_on_range(r.get("id"), frm_ms, to_ms, period=300)
            if hours_on == 0.0 and is_current and (r.get("status") or "").upper() in ("ACTIVE", "RUNNING"):
                hours_on = hours_elapsed
                estimated = True
            spend = hours_on * u
            proj = spend + max(0.0, hours_remaining) * u
            source = "ces_estimate"
    elif prices and mode == "yearly_monthly" and prices["monthly"]:
        spend = prices["monthly"]
        proj = prices["monthly"]
        source = "catalog"

    return {
        "id": r.get("id"), "name": r.get("name"), "flavor": r.get("flavor"),
        "mode": mode, "spend_month": round(spend, 2), "projected_month": round(proj, 2),
        "hours_on_month": hours_on, "prices_found": prices is not None, "estimated": estimated,
        "source": source,
    }


def ecs_billing_overview(cycle: str | None = None) -> dict[str, Any]:
    """KPIs de flota ECS para el ciclo YYYY-MM. BSS (exacto) si disponible;
    fallback CES (paralelo). Cacheado por (cuenta, ciclo) (45s)."""
    start = _parse_cycle(cycle)
    cycle_str = start.strftime("%Y-%m")
    now_mono = time.time()
    cache_key = (_acct(), cycle_str)
    hit = _billing_cache.get(cache_key)
    if hit and now_mono - hit["ts"] < _BILLING_CACHE_TTL:
        return hit["data"]

    resources = list_resources()
    ecs = [r for r in resources if r.get("type") == "ecs"]
    frm_ms, to_ms, is_current = _cycle_bounds_ms(cycle_str)
    hours_elapsed = round((to_ms - frm_ms) / 3600000.0, 2)
    hours_total = _hours_in_month(start)
    hours_remaining = round(hours_total - hours_elapsed, 2) if is_current else 0.0

    bss = bss_ecs_usage(cycle_str)  # una sola llamada BSS para toda la flota (cacheada 5 min)

    from concurrent.futures import ThreadPoolExecutor
    rows: list[dict] = []
    if ecs:
        with ThreadPoolExecutor(max_workers=min(8, len(ecs))) as ex:
            # Cada ECS en SU región: el fallback CES (`_hours_on_range`) pega
            # contra CloudEye, que es regional.
            futs = [ex.submit(credentials.en_region(_row_billing, r.get("region")),
                              r, frm_ms, to_ms, hours_elapsed, hours_remaining, bss, is_current)
                    for r in ecs]
            rows = [f.result() for f in futs]

    by_mode: dict[str, dict[str, float]] = {}
    total_month = 0.0
    projected_month = 0.0
    priced = 0
    any_estimated = False
    source = "bss" if bss is not None else "ces_estimate"
    for row in rows:
        if row["prices_found"]:
            priced += 1
        if row["estimated"] or row["source"] == "ces_estimate":
            any_estimated = True
        total_month += row["spend_month"]
        projected_month += row["projected_month"]
        bm = by_mode.setdefault(row["mode"], {"count": 0, "spend": 0.0})
        bm["count"] += 1
        bm["spend"] = round(bm["spend"] + row["spend_month"], 2)

    rows.sort(key=lambda x: x["spend_month"], reverse=True)
    for v in by_mode.values():
        v["spend"] = round(v["spend"], 2)
    by_id = {r["id"]: r["spend_month"] for r in rows if r.get("id")}
    result = {
        "cycle": cycle_str,
        "is_current_month": is_current,
        "ecs_count": len(ecs),
        "priced_count": priced,
        "total_month": round(total_month, 2),
        "projected_month": round(projected_month, 2),
        "by_mode": by_mode,
        "by_id": by_id,
        "top_n": rows[:10],
        "hours_elapsed_month": hours_elapsed,
        "hours_total_month": hours_total,
        "estimated": any_estimated,
        "source": source,
        "fetched_at": int(time.time() * 1000),
    }
    _billing_cache[cache_key] = {"ts": now_mono, "data": result}
    return result


def billing_overview(cycle: str | None = None) -> dict[str, Any]:
    """KPIs de costo de TODOS los recursos del ciclo (BSS exacto por servicio).

    Combina el detail de ECS (top_spenders, by_mode, hours — para idle detection
    y fallback CES) con el total de **todos** los servicios vía
    `bss_cycle_breakdown` (ECS + RDS + ELB + EVS + NAT + CCE + …). `total_month`
    y `projected_month` reflejan la flota entera, no solo ECS.

    Si BSS no está disponible (sin permiso / SDK), degrada a `ecs_billing_overview`
    y marca `scope: "ecs_only"` para que el reporte lo aclare.
    """
    ecs_ov = ecs_billing_overview(cycle)
    # Shallow copy: ecs_billing_overview cachea el dict que devuelve; mutarlo
    # contaminaría la próxima lectura.
    out = dict(ecs_ov)
    cycle_str = ecs_ov.get("cycle")

    try:
        bd = bss_cycle_breakdown(cycle_str)
    except Exception as e:  # noqa: BLE001
        logger.warning("billing_overview: bss_cycle_breakdown falló: %s", e)
        bd = None

    if not bd or not bd.get("available"):
        out["scope"] = "ecs_only"
        out["ecs_total_month"] = ecs_ov.get("total_month")
        return out

    all_total = float(bd.get("total") or 0.0)
    hours_elapsed = ecs_ov.get("hours_elapsed_month") or 0.0
    hours_total = ecs_ov.get("hours_total_month") or 0.0
    is_current = ecs_ov.get("is_current_month", False)

    # Proyección lineal del total BSS para el mes corriente (BSS laggea ~1 día,
    # pero es lo mejor que tenemos sin pricing por servicio no-ECS).
    if is_current and hours_elapsed > 0 and hours_total > 0:
        projected = round(all_total / hours_elapsed * hours_total, 2)
    else:
        projected = round(all_total, 2)

    out["ecs_total_month"] = ecs_ov.get("total_month")  # ECS-only para referencia
    out["total_month"] = round(all_total, 2)
    out["projected_month"] = projected
    out["by_service"] = bd.get("by_service", [])
    out["resource_count"] = bd.get("resource_count")
    out["source"] = "bss"
    out["scope"] = "all_resources"
    return out


# --- Historial mensual: costos por mes (flota + por recurso) ---------------

def _recent_cycles(months: int) -> list[str]:
    """Últimos `months` ciclos YYYY-MM incluyendo el corriente, del más viejo al
    más nuevo. `months` se acota a [1, 24] por seguridad."""
    months = max(1, min(int(months or 6), 24))
    now = _dt.datetime.now(_dt.UTC)
    out: list[str] = []
    for i in range(months - 1, -1, -1):
        y, m = now.year, now.month - i
        while m <= 0:
            m += 12
            y -= 1
        out.append(f"{y:04d}-{m:02d}")
    return out


def _bss_cycle_aggregate(cycle: str) -> dict[str, Any]:
    """Agrega un ciclo BSS: total, horas, by_mode, by_id. Defensivo (None si
    BSS no disponible para el ciclo)."""
    bss = bss_ecs_usage(cycle)
    if not bss:
        return {"cycle": cycle, "total": None, "hours": None,
                "resource_count": 0, "by_id": {}, "names": {}, "source": "none"}
    total = 0.0
    secs = 0.0
    by_id: dict[str, float] = {}
    names: dict[str, str] = {}
    for rid, v in bss.items():
        amt = float(v.get("amount", 0) or 0)
        total += amt
        secs += float(v.get("usage_sec", 0) or 0)
        if amt:
            by_id[rid] = round(amt, 2)
        nm = v.get("name")
        if nm and rid not in names:
            names[rid] = nm
    return {
        "cycle": cycle, "total": round(total, 2),
        "hours": round(secs / 3600.0, 1), "resource_count": len(bss),
        "by_id": by_id, "names": names, "source": "bss",
    }


def ecs_billing_history(months: int = 6) -> dict[str, Any]:
    """Serie mensual de costo de la flota ECS (BSS exacto por ciclo).

    Devuelve {cycles: [{cycle,total,hours,resource_count,source}], total, peak,
    per_resource: {id: {name, series: [{cycle,amount}]}}} ordenado desc por
    total del período. `months` acotado a [1,24]."""
    cycles = _recent_cycles(months)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(10, len(cycles))) as ex:
        agg = list(ex.map(credentials.bind_creds(_bss_cycle_aggregate), cycles))

    total = round(sum(a["total"] or 0 for a in agg), 2)
    peak = max((a for a in agg if a["total"] is not None),
               key=lambda a: a["total"], default=None)

    # Serie por recurso: consolidar by_id de cada ciclo.
    per_resource: dict[str, dict[str, Any]] = {}
    for a in agg:
        for rid, amt in a["by_id"].items():
            per_resource.setdefault(rid, {"amounts": {}})["amounts"][a["cycle"]] = amt
    # Nombres: primero BSS histórico (incluye recursos dados de baja),
    # luego inventario live como refuerzo.
    names: dict[str, str] = {}
    for a in agg:
        for rid, nm in (a.get("names") or {}).items():
            if nm and rid not in names:
                names[rid] = nm
    try:
        for r in list_resources(["ecs"]):
            if r.get("name"):
                names[r["id"]] = r["name"]
    except ObsError:
        pass
    pr_list = []
    for rid, info in per_resource.items():
        series = [{"cycle": c, "amount": info["amounts"].get(c, 0.0)} for c in cycles]
        tot = round(sum(s["amount"] for s in series), 2)
        pr_list.append({"id": rid, "name": names.get(rid, rid),
                        "total": tot, "series": series})
    pr_list.sort(key=lambda x: x["total"], reverse=True)

    return {
        "cycles": cycles,
        "series": agg,
        "total": total,
        "peak": peak,
        "per_resource": pr_list,
        "fetched_at": int(time.time() * 1000),
    }


def billing_history(months: int = 6) -> dict[str, Any]:
    """Serie mensual de costo de TODOS los recursos (BSS exacto por ciclo).

    Reemplaza a `ecs_billing_history` para el sparkline del daily report:
    incluye ECS + RDS + ELB + EVS + NAT + CCE + etc., no solo ECS. Cada ciclo
    usa `bss_cycle_breakdown` (cacheado en disco para meses cerrados).

    Devuelve {cycles, series: [{cycle, total, resource_count}], total, peak,
    fetched_at}. `months` acotado a [1, 24].
    """
    cycles = _recent_cycles(months)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(10, len(cycles))) as ex:
        breakdowns = list(ex.map(credentials.bind_creds(bss_cycle_breakdown), cycles))

    series: list[dict] = []
    for cyc, bd in zip(cycles, breakdowns, strict=True):
        if bd and bd.get("available"):
            series.append({
                "cycle": cyc,
                "total": bd.get("total"),
                "resource_count": bd.get("resource_count"),
                # Por servicio, sin los recursos: es lo que hace falta para decir
                # "MaaS pasó de 12 a 60" sin volver a pedir cada ciclo.
                "by_service": [
                    {"service_type": sv.get("service_type"), "label": sv.get("label"),
                     "amount": sv.get("amount")}
                    for sv in bd.get("by_service", [])
                ],
            })
        else:
            series.append({"cycle": cyc, "total": None, "resource_count": None})

    valid = [s for s in series if s["total"] is not None]
    total = round(sum(s["total"] for s in valid), 2) if valid else None
    peak = max(valid, key=lambda s: s["total"], default=None)
    return {
        "cycles": cycles,
        "series": series,
        "total": total,
        "peak": peak,
        "fetched_at": int(time.time() * 1000),
    }


def ecs_resource_history(instance: dict, months: int = 6) -> dict[str, Any]:
    """Serie mensual de costo de UNA ECS (BSS exacto por ciclo).

    `instance`: dict con id (y name/flavor/region para contexto). Devuelve
    {id, name, cycles: [...], series: [{cycle, amount, hours, source}], total,
    avg, peak}."""
    cycles = _recent_cycles(months)
    iid = instance.get("id")
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(6, len(cycles))) as ex:
        agg = list(ex.map(credentials.bind_creds(_bss_cycle_aggregate), cycles))

    series: list[dict[str, Any]] = []
    for a in agg:
        amt = a["by_id"].get(iid, 0.0) if iid and a["by_id"] else 0.0
        # horas exactas de este recurso en el ciclo (si BSS trajo usage_sec).
        hours = None
        bss = bss_ecs_usage(a["cycle"])
        if bss and iid in bss:
            hours = round(bss[iid]["usage_sec"] / 3600.0, 1)
        series.append({
            "cycle": a["cycle"], "amount": round(amt, 2),
            "hours": hours, "source": "bss" if bss else "none",
        })
    amounts = [s["amount"] for s in series]
    total = round(sum(amounts), 2)
    nonzero = [a for a in amounts if a > 0]
    avg = round(sum(nonzero) / len(nonzero), 2) if nonzero else 0.0
    peak = max(series, key=lambda s: s["amount"]) if series else None

    return {
        "id": iid,
        "name": instance.get("name"),
        "flavor": instance.get("flavor"),
        "region": instance.get("region"),
        "cycles": cycles,
        "series": series,
        "total": total,
        "avg_active_month": avg,
        "peak": peak,
        "fetched_at": int(time.time() * 1000),
    }


# --- Breakdown por servicio (todos los recursos de un ciclo, BSS) -------------

# Nombres friendly para los cloud_service_type más comunes.
_SVC_LABEL: dict[str, str] = {
    "hws.service.type.ec2": "ECS",
    "hws.service.type.ebs": "EVS (discos)",
    "hws.service.type.vpc": "VPC (red/bandwidth)",
    "hws.service.type.modelarts": "ModelArts / MaaS",
    "hws.service.type.dms": "DMS (Kafka/RabbitMQ)",
    "hws.service.type.rds": "RDS",
    "hws.service.type.cbr": "CBR (backups)",
    "hws.service.type.obs": "OBS",
    "hws.service.type.cce": "CCE",
    "hws.service.type.nat": "NAT",
    "hws.service.type.elb": "ELB",
    "hws.service.type.kms": "KMS",
    "hws.service.type.lts": "LTS (logs)",
    "hws.service.type.ces": "CES",
    "hws.service.type.ims": "IMS (imágenes)",
    "hws.service.type.functionstage": "FunctionGraph",
    "hws.service.type.devcloud": "CodeArts",
    "hws.service.type.dcs": "DCS (Redis)",
    "hws.service.type.sfs": "SFS (file storage)",
}

# Servidores considerados "de cómputo" para marcar dados de baja vs inventario live.
_COMPUTE_SVCS = ("hws.service.type.ec2",)


# Paginación de BSS. El tope de 5000 records es el que ya había; lo que cambia
# es que las páginas 2..N se piden en paralelo en vez de una atrás de otra.
_BSS_PAGE = 100
_BSS_MAX_RECORDS = 5000
_BSS_PARALELO = 8

# `statistic_type` de ListCustomerselfResourceRecords: 1 = por ciclo, 2 = por
# día, 3 = por detalle. El DEFAULT de la API es 3, y nunca lo pasábamos: un mes
# venía como ~24.000 records (uno por recurso por día) contra los ~126 que son
# el total mensual por recurso. Con el tope de 5000 eso truncaba el 79% de los
# records EN SILENCIO — septiembre 2026 mostraba 6.83 USD de 439.07 reales,
# porque los primeros 5000 que devolvió BSS eran los sub-centavo del storage
# de MaaS. El total dependía de en qué orden BSS mandara las páginas.
_BSS_STAT_CICLO = 1  # total del mes por recurso — lo que necesita el breakdown
_BSS_STAT_DIA = 2    # total por día por recurso — lo que necesita el diario

# Versión de las keys del cache en disco. Los meses cerrados se cachean para
# siempre, así que un bug en LO QUE se guardó no se arregla solo: los archivos
# viejos tienen los datos truncados. Subir esta versión los deja huérfanos y
# fuerza a refetchear con la query corregida.
_BSS_CACHE_VER = "v2"


def _fee_record(r) -> dict:
    """Un fee_record del SDK a dict plano."""
    return {
        "resource_id": getattr(r, "resource_id", None),
        "resource_name": getattr(r, "resource_name", None),
        "cloud_service_type": getattr(r, "cloud_service_type", None),
        "cloud_service_type_name": getattr(r, "cloud_service_type_name", None),
        "resource_type": getattr(r, "resource_type", None),
        "resource_type_name": getattr(r, "resource_type_name", None),
        "amount": float(getattr(r, "amount", 0) or 0),
        "usage": float(getattr(r, "usage", 0) or 0),
        "usage_measure_id": getattr(r, "usage_measure_id", None),
        "unit_price": float(getattr(r, "unit_price", 0) or 0),
        "unit": getattr(r, "unit", None),
        "region": getattr(r, "region", None),
        "region_name": getattr(r, "region_name", None),
        "charge_mode": getattr(r, "charge_mode", None),
    }


def _bss_all_records(cycle: str) -> list[dict] | None:
    """Todos los fee_records de un ciclo (todos los servicios). None si BSS no
    disponible. Pagina hasta 5000. Mes cerrado → cache en disco permanente."""
    disk_key = f"all_{_BSS_CACHE_VER}_{_acct()}_{cycle}"
    if _is_closed_cycle(cycle):
        cached = _bss_disk_get(disk_key)
        if cached is not None:
            return cached
    try:
        from concurrent.futures import ThreadPoolExecutor

        from huaweicloudsdkbssintl.v2 import ListCustomerselfResourceRecordsRequest
        c = obs_client.bss_client()

        def _pagina(off: int):
            req = ListCustomerselfResourceRecordsRequest(
                cycle=cycle, limit=_BSS_PAGE, offset=off,
                statistic_type=_BSS_STAT_CICLO,
            )
            # Una página perdida por un blip de DNS devolvía None para TODO el
            # ciclo (el except de abajo se come la excepción del pool).
            return obs_client.con_reintento_dns(
                lambda: c.list_customerself_resource_records(req), que=f"bss {cycle}")

        # Primera página en serie: además de los records trae `total_count`,
        # que es lo que permite pedir el resto de una.
        resp0 = _pagina(0)
        out: list[dict] = [_fee_record(r) for r in (getattr(resp0, "fee_records", None) or [])]
        total = int(getattr(resp0, "total_count", 0) or 0)

        # Esto paginaba en serie: hasta 50 round-trips a BSS uno atrás del otro.
        # Con ~4500 records eran 45 llamadas secuenciales y el endpoint tardaba
        # 46s, que en el front se veía como que no cargaba nada. Sabiendo el
        # total, los offsets restantes salen todos juntos.
        if total > _BSS_MAX_RECORDS:
            # Truncar callado es lo que hizo que un total facturado de 439 USD
            # se mostrara como 6.83. Si vuelve a pasar, tiene que gritar.
            logger.error(
                "BSS %s: %d records y el tope es %d — el total va a quedar INCOMPLETO",
                cycle, total, _BSS_MAX_RECORDS,
            )
        offsets = list(range(_BSS_PAGE, min(total, _BSS_MAX_RECORDS), _BSS_PAGE))
        if offsets:
            # bind_creds: los ContextVars no cruzan al pool. El cliente ya viene
            # construido, pero el binding es la convención de la casa y evita
            # que esto se rompa si `_pagina` un día resuelve algo del contexto.
            pedir = credentials.bind_creds(_pagina)
            with ThreadPoolExecutor(max_workers=min(_BSS_PARALELO, len(offsets))) as ex:
                for resp in ex.map(pedir, offsets):  # `map` conserva el orden
                    out.extend(_fee_record(r) for r in (getattr(resp, "fee_records", None) or []))
        if _is_closed_cycle(cycle):
            _bss_disk_set(disk_key, out)
        return out
    except ObsError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("BSS all records falló: %s", e)
        return None


def bss_cycle_breakdown(cycle: str | None = None) -> dict[str, Any]:
    """Breakdown de consumo de UN ciclo por servicio y por recurso (BSS exacto).
    Incluye recursos dados de baja (BSS guarda el nombre histórico). Marca
    `deleted=True` los ECS cuyo id ya no está en el inventario live."""
    start = _parse_cycle(cycle)
    cycle_str = start.strftime("%Y-%m")
    records = _bss_all_records(cycle_str)
    if records is None:
        return {"cycle": cycle_str, "available": False, "total": None,
                "by_service": [], "fetched_at": int(time.time() * 1000)}

    # Agregar por recurso (un recurso puede tener varios records: vm + storage…).
    by_svc: dict[str, dict[str, Any]] = {}
    for r in records:
        svc = r["cloud_service_type"] or "unknown"
        amt = r["amount"]
        if amt == 0.0 and not r["usage"]:
            # skip records sin consumo ni usage (ruido de free tier)
            continue
        # ModelArts internamente factur EVS volumes bajo su service type;
        # esos recursos ya aparecen bajo EVS — los filtramos de ModelArts.
        rt = (r["resource_type"] or "").lower()
        if svc == "hws.service.type.modelarts" and ("ebs" in rt or "evs" in rt or "volume" in rt or "disk" in rt):
            continue
        s = by_svc.setdefault(svc, {
            "service_type": svc,
            "label": _SVC_LABEL.get(svc, r["cloud_service_type_name"] or svc),
            "amount": 0.0, "resource_count": 0, "_rids": set(), "resources": [],
        })
        s["amount"] += amt
        rid = r["resource_id"]
        if rid and rid not in s["_rids"]:
            s["_rids"].add(rid)
            s["resource_count"] += 1
            # usage_measure_id=6 → segundos (ECS/EVS/ModelArts volume)
            hours = round(r["usage"] / 3600.0, 1) if r["usage_measure_id"] == 6 and r["usage"] else None
            # Fallback de unit_price: si BSS no lo trae pero hay usage y amount,
            # calcularlo (amount / hours). Típico de ModelArts.
            unit_price = r["unit_price"] or None
            if not unit_price and hours and hours > 0:
                unit_price = round(amt / hours, 6)
            s["resources"].append({
                "id": rid,
                "name": r["resource_name"] or rid,
                "amount": 0.0,
                "hours": hours,
                "unit_price": unit_price,
                "unit": r["unit"],
                "region": translate_region(r["region_name"], r["region"]),
                "resource_type": r["resource_type_name"] or r["resource_type"],
                "deleted": None,  # se resuelve abajo solo para compute
            })
        # sumar monto al recurso (por si hay varios records del mismo rid)
        if rid:
            for res in s["resources"]:
                if res["id"] == rid:
                    res["amount"] = round(res["amount"] + amt, 2)
                    break

    # Marcar dados de baja para ECS (comparar contra inventario live).
    live_ecs_ids: set[str] = set()
    ec2 = by_svc.get("hws.service.type.ec2")
    if ec2:
        try:
            for r in list_resources(["ecs"]):
                if r.get("id"):
                    live_ecs_ids.add(r["id"])
        except ObsError:
            pass
        for res in ec2["resources"]:
            res["deleted"] = (res["id"] not in live_ecs_ids) if live_ecs_ids else None

    total = 0.0
    services = []
    for s in by_svc.values():
        s["amount"] = round(s["amount"], 2)
        total += s["amount"]
        s["resources"].sort(key=lambda x: x["amount"], reverse=True)
        del s["_rids"]
        services.append(s)
    services.sort(key=lambda x: x["amount"], reverse=True)

    return {
        "cycle": cycle_str,
        "available": True,
        "total": round(total, 2),
        "resource_count": sum(s["resource_count"] for s in services),
        "by_service": services,
        "fetched_at": int(time.time() * 1000),
    }


# --- Security: Security Groups, ELB traffic signals, CTS audit traces ----------


def prewarm_bss_cache(months: int = 12) -> None:
    """Pre-carga el cache en disco de BSS para los últimos `months` ciclos
    cerrados (ECS + todos los servicios). No-bloqueante: llamar desde un thread.
    Falla silenciosamente si no hay creds o BSS no disponible. Acelera el primer
    render del dashboard (meses cerrados son inmutables → cache permanente)."""
    cycles = [c for c in _recent_cycles(months) if _is_closed_cycle(c)]
    for cyc in cycles:
        try:
            bss_ecs_usage(cyc)      # llena disk cache ecs_{cyc}
            _bss_all_records(cyc)   # llena disk cache all_{cyc}
        except Exception as e:  # noqa: BLE001
            logger.debug("prewarm %s falló: %s", cyc, e)
            continue
    logger.info("prewarm BSS cache: %d ciclos", len(cycles))


# --- Daily cost breakdown via fee records (resource-level detail) ------------


def _bss_records_for_range(start_date: str, end_date: str) -> list[dict] | None:
    """Fee records para un rango de fechas (YYYY-MM-DD). Maneja rangos que
    spanean múltiples meses: la API exige que bill_date_begin/end estén en el
    mismo cycle, así que se llama una vez por mes. None si BSS no disponible."""
    try:
        from huaweicloudsdkbssintl.v2 import ListCustomerselfResourceRecordsRequest
    except ImportError:
        return None

    try:
        c = obs_client.bss_client()
    except ObsError:
        return None

    sd = _dt.date.fromisoformat(start_date)
    ed = _dt.date.fromisoformat(end_date)

    # Ciclos (YYYY-MM) involucrados en el rango.
    cycles: list[tuple[str, str, str]] = []  # (cycle, bill_begin, bill_end)
    cur = _dt.date(sd.year, sd.month, 1)
    while cur <= ed:
        cyc = cur.strftime("%Y-%m")
        b_begin = max(sd, cur).isoformat()
        last_day = (cur.replace(month=cur.month % 12 + 1, day=1) - _dt.timedelta(days=1)
                     if cur.month < 12 else
                     _dt.date(cur.year + 1, 1, 1) - _dt.timedelta(days=1))
        b_end = min(ed, last_day).isoformat()
        cycles.append((cyc, b_begin, b_end))
        cur = (cur.replace(month=cur.month % 12 + 1, day=1)
               if cur.month < 12 else _dt.date(cur.year + 1, 1, 1))

    out: list[dict] = []
    for cyc, b_begin, b_end in cycles:
        try:
            # El ciclo va como default y no por closure: `_pagina` se ejecuta en
            # otro thread y, si alguna vez se difiere la lectura del map, un
            # closure sobre la variable del for pediría el último ciclo N veces.
            def _pagina(off: int, cyc=cyc, b_begin=b_begin, b_end=b_end):
                req = ListCustomerselfResourceRecordsRequest(
                    cycle=cyc, bill_date_begin=b_begin, bill_date_end=b_end,
                    method="oneself", limit=_BSS_PAGE, offset=off,
                    # Por día: el diario necesita la fecha, así que acá el
                    # agregado por ciclo no sirve. Igual baja de ~24k a ~1.7k.
                    statistic_type=_BSS_STAT_DIA,
                )
                return obs_client.con_reintento_dns(
                    lambda: c.list_customerself_resource_records(req),
                    que=f"bss {cyc} {b_begin}..{b_end}")

            resp0 = _pagina(0)
            out.extend(_fee_record(r) for r in (getattr(resp0, "fee_records", None) or []))
            total = int(getattr(resp0, "total_count", 0) or 0)
            if total > _BSS_MAX_RECORDS:
                logger.error("BSS rango %s..%s: %d records y el tope es %d — INCOMPLETO",
                             b_begin, b_end, total, _BSS_MAX_RECORDS)
            offsets = list(range(_BSS_PAGE, min(total, _BSS_MAX_RECORDS), _BSS_PAGE))
            if offsets:
                pedir = credentials.bind_creds(_pagina)
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(_BSS_PARALELO, len(offsets))) as ex:
                    for resp in ex.map(pedir, offsets):
                        out.extend(_fee_record(r) for r in (getattr(resp, "fee_records", None) or []))
        except Exception as e:  # noqa: BLE001
            logger.warning("BSS records for range %s-%s falló: %s", b_begin, b_end, e)
            continue

    return out


def bss_daily_breakdown(
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Costo diario desglosado por servicio y por recurso vía fee records (BSS).

    Devuelve una serie por día (chart) + breakdown por servicio con listado de
    recursos (igual que bss_cycle_breakdown pero para un rango de días).
    Fechas en formato YYYY-MM-DD. Default: últimos 30 días hasta hoy.
    """
    today = _dt.datetime.now(_dt.UTC).date()
    if not start_date:
        start_date = (today - _dt.timedelta(days=29)).isoformat()
    if not end_date:
        end_date = today.isoformat()

    records = _bss_records_for_range(start_date, end_date)
    if records is None:
        return {"available": False, "error": "BSS no disponible o SDK no instalado",
                "start_date": start_date, "end_date": end_date,
                "fetched_at": int(time.time() * 1000)}

    # Agregar por día (chart), por servicio y por recurso (tabla).
    by_day: dict[str, dict[str, Any]] = {}
    by_svc: dict[str, dict[str, Any]] = {}
    grand_total = 0.0

    for r in records:
        svc = r["cloud_service_type"] or "unknown"
        amt = r["amount"]
        if amt == 0.0 and not r["usage"]:
            continue
        # Mismo filtro de ModelArts/EVS que en bss_cycle_breakdown.
        rt = (r["resource_type"] or "").lower()
        if svc == "hws.service.type.modelarts" and ("ebs" in rt or "evs" in rt or "volume" in rt or "disk" in rt):
            continue

        svc_label = _SVC_LABEL.get(svc, r["cloud_service_type_name"] or svc)
        grand_total += amt

        # --- Por día para el chart ---
        # fee_record no trae el día directo; lo inferimos del cycle + bill_date.
        # Con statistic_type=3 (default) cada record es un detalle individual.
        # El campo "bill_date" no existe en fee_records; usamos "cycle" como fallback.
        # Para el chart agrupamos por servicio a nivel del rango completo.
        # (El chart por día se arma abajo con ListCosts si está disponible.)

        # --- Por servicio + recurso (igual que bss_cycle_breakdown) ---
        s = by_svc.setdefault(svc, {
            "service_type": svc,
            "label": svc_label,
            "amount": 0.0, "resource_count": 0, "_rids": set(), "resources": [],
        })
        s["amount"] += amt
        rid = r["resource_id"]
        if rid and rid not in s["_rids"]:
            s["_rids"].add(rid)
            s["resource_count"] += 1
            hours = round(r["usage"] / 3600.0, 1) if r["usage_measure_id"] == 6 and r["usage"] else None
            unit_price = r["unit_price"] or None
            if not unit_price and hours and hours > 0:
                unit_price = round(amt / hours, 6)
            s["resources"].append({
                "id": rid,
                "name": r["resource_name"] or rid,
                "amount": 0.0,
                "hours": hours,
                "unit_price": unit_price,
                "unit": r["unit"],
                "region": translate_region(r["region_name"], r["region"]),
                "resource_type": r["resource_type_name"] or r["resource_type"],
                "deleted": None,
            })
        if rid:
            for res in s["resources"]:
                if res["id"] == rid:
                    res["amount"] = round(res["amount"] + amt, 2)
                    break

    # --- Chart por día vía ListCosts (fallback si fee_records no trae días) ---
    days: list[dict[str, Any]] = []
    try:
        from huaweicloudsdkbssintl.v2 import (
            GroupBy,
            ListCostsReq,
            ListCostsRequest,
            TimeCondition,
        )
        c2 = obs_client.bss_client()
        tc = TimeCondition(time_measure_id=1, begin_time=start_date, end_time=end_date)
        gb_svc = GroupBy(type="dimension", key="CLOUD_SERVICE_TYPE")
        body = ListCostsReq(
            time_condition=tc, groupby=[gb_svc],
            cost_type="ORIGINAL_COST", amount_type="PAYMENT_AMOUNT", limit=1000,
        )
        resp = c2.list_costs(ListCostsRequest(body=body))
        for entry in (getattr(resp, "cost_data", None) or []):
            dims = getattr(entry, "dimensions", None) or []
            svc_type = ""
            for dim in dims:
                if (getattr(dim, "key", "") or "").upper() == "CLOUD_SERVICE_TYPE":
                    svc_type = str(getattr(dim, "value", "") or "")
            sl = _SVC_LABEL.get(svc_type, svc_type or "unknown")
            for cost_obj in (getattr(entry, "costs", None) or []):
                day = getattr(cost_obj, "time_dimension_value", None) or ""
                amount = float(getattr(cost_obj, "amount", 0) or 0)
                if not day or amount == 0:
                    continue
                d = by_day.setdefault(day, {"date": day, "total": 0.0, "by_service": {}})
                d["total"] = round(d["total"] + amount, 2)
                d["by_service"][sl] = round(d["by_service"].get(sl, 0) + amount, 2)
        days = sorted(by_day.values(), key=lambda x: x["date"])
    except Exception as e:  # noqa: BLE001
        logger.warning("ListCosts daily chart falló: %s", e)

    # --- Finalizar servicios ---
    total = 0.0
    services = []
    for s in by_svc.values():
        s["amount"] = round(s["amount"], 2)
        total += s["amount"]
        s["resources"].sort(key=lambda x: x["amount"], reverse=True)
        del s["_rids"]
        services.append(s)
    services.sort(key=lambda x: x["amount"], reverse=True)

    return {
        "available": True,
        "start_date": start_date,
        "end_date": end_date,
        "currency": "USD",
        "total": round(total, 2),
        "resource_count": sum(s["resource_count"] for s in services),
        "days": days,
        "by_service": services,
        "fetched_at": int(time.time() * 1000),
    }
