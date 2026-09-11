"""Detectores deterministas del agente Insights (FinOps/SRE).

Funciones puras sobre un snapshot: idle, cpu_spike, stopped_billable,
cost_projection, cost_anomaly, sg_open, elb_5xx, cts_security, disk_full,
rds_cpu_high, cce_cpu_high + gather_snapshot y run_detectors.

Extraído de insights_service.py (split por tamaño). Config y current_budget
viven en el facade (insights_service) y se importan acá.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from . import (
    insights_service,  # para resolver _ip_baseline vía facade en runtime (tests monkeypatchean)
    observability_service,
)
from .insights_service import (
    CCE_CPU_HIGH_PCT,
    COST_ANOMALY_CRIT_X,
    COST_ANOMALY_WARN_X,
    CPU_IDLE_PCT,
    CPU_SPIKE_PCT,
    CTS_BASELINE_DAYS,
    DISK_CRIT_PCT,
    DISK_WARN_PCT,
    ELB_5XX_MIN_COUNT,
    ELB_5XX_RATIO_PCT,
    RDS_CPU_HIGH_PCT,
    SG_OPEN_ALL_PORTS,
    SG_OPEN_SENSITIVE_PORTS,
    current_budget,
)
from .insights_types import Finding

logger = logging.getLogger(__name__)

# Finding se movió a insights_types (módulo hoja) para cortar el ciclo con
# insights_service. Se re-exporta acá porque medio repo lo importa de este módulo.


# --- Snapshot ---------------------------------------------------------------
def gather_snapshot() -> dict:
    """Junta overview + billing + inventario. Defensivo: si una fuente falla
    (creds, BSS caído), devuelve parcial. Sync — correr en thread.

    Las fuentes independientes corren en paralelo (ThreadPoolExecutor): antes
    eran 7+ llamadas secuenciales al SDK y cada una es un round-trip. Las que
    fallan se marcan parcial pero no tiran todo el snapshot.
    """
    from concurrent.futures import ThreadPoolExecutor

    from . import credentials

    snap: dict = {"fetched_at": int(time.time() * 1000), "partial": False}

    def _safe(fn, *args):
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001
            logger.debug("insights: %s falló: %s", getattr(fn, "__name__", "fn"), e)
            return None

    # (clave, callable) — cada una independiente. bind_creds re-publica las creds
    # del request en cada worker (ThreadPoolExecutor no propaga ContextVars).
    jobs = {
        "overview": lambda: observability_service.overview(15),
        "billing": lambda: observability_service.billing_overview(),
        "resources": lambda: observability_service.list_resources(),
        "security_groups": lambda: observability_service.list_security_groups(),
        "elb_signals": lambda: observability_service.elb_traffic_signals(15),
        "cts": lambda: observability_service.cts_recent_events(60),
        "cost_history": lambda: _cost_history_cached(),
        "health": lambda: observability_service.health_signals(15),
    }
    bound = {k: credentials.bind_creds(v) for k, v in jobs.items()}
    results: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(bound))) as ex:
        futs = {ex.submit(_safe, bound[k]): k for k in bound}
        for fut in futs:
            results[futs[fut]] = fut.result()

    snap["overview"] = results.get("overview")
    snap["billing"] = results.get("billing")
    snap["resources"] = results.get("resources") or []
    snap["security_groups"] = results.get("security_groups") or []
    snap["elb_signals"] = results.get("elb_signals") or []
    snap["cts"] = results.get("cts")
    snap["cost_history"] = results.get("cost_history")
    snap["health"] = results.get("health") or []

    # overview/billing/resources son las críticas: si alguna falló, parcial.
    # Ojo: `not snap["resources"]` trata una lista vacía como parcial, pero
    # una cuenta sin recursos es un estado válido (cuenta nueva, sólo OBS,
    # etc.). Sólo es parcial si resources es None (falló el fetch).
    if snap["overview"] is None or snap["billing"] is None or snap["resources"] is None:
        snap["partial"] = True
    return snap


# Histórico de costo cacheado (no cambia rápido: TTL largo para no golpear BSS cada tick).
_cost_hist_cache: dict = {"data": None, "ts": 0.0}
_cost_hist_lock = __import__("threading").Lock()
_COST_HIST_TTL = 6 * 3600.0


def _cost_history_cached(months: int = 6) -> dict | None:
    now = time.time()
    with _cost_hist_lock:
        if _cost_hist_cache["data"] is not None and now - _cost_hist_cache["ts"] < _COST_HIST_TTL:
            return _cost_hist_cache["data"]
    hist = observability_service.ecs_billing_history(months)
    with _cost_hist_lock:
        _cost_hist_cache.update(data=hist, ts=now)
    return hist


# Baseline de IPs vistas en los últimos CTS_BASELINE_DAYS días (cacheada 1h).
_ip_baseline_cache: dict = {"ips": None, "ts": 0.0}
_ip_baseline_lock = __import__("threading").Lock()
_IP_BASELINE_TTL = 3600.0


def _ip_baseline() -> set[str]:
    """IPs de origen vistas en los últimos CTS_BASELINE_DAYS días (CTS). Set para
    membership test rápido. Cacheada 1h."""
    now = time.time()
    with _ip_baseline_lock:
        if _ip_baseline_cache["ips"] is not None and now - _ip_baseline_cache["ts"] < _IP_BASELINE_TTL:
            return _ip_baseline_cache["ips"]
    days = CTS_BASELINE_DAYS
    seen: set[str] = set()
    # Traer eventos de cada día en paralelo sería ideal; CTS limita a 200 por call.
    # Simplificación: una ventana larga de `days*24h` paginando hasta 2000 eventos.
    try:
        window_min = days * 24 * 60
        ev = observability_service.cts_recent_events(window_min=window_min, limit=2000)
        seen = {ip for ip in (ev or {}).get("ips", []) if ip}
    except Exception as e:  # noqa: BLE001
        logger.debug("insights: ip baseline falló: %s", e)
    with _ip_baseline_lock:
        _ip_baseline_cache.update(ips=seen, ts=now)
    return seen


def _ecs_list(snap: dict) -> list[dict]:
    return [r for r in (snap.get("resources") or []) if r.get("type") == "ecs"]


def _billing_by_id(snap: dict) -> dict:
    rows = ((snap.get("billing") or {}).get("top_n") or [])
    return {r["id"]: r for r in rows if r.get("id")}


def _top_cpu_by_id(snap: dict) -> dict:
    return {c["id"]: c for c in ((snap.get("overview") or {}).get("top_cpu") or []) if c.get("id")}


# --- Detectores (puros, sin LLM) -------------------------------------------
def det_idle_running(snap: dict) -> list[Finding]:
    """ECS RUNNING con CPU avg < umbral en la ventana."""
    out = []
    cpu = _top_cpu_by_id(snap)
    for r in _ecs_list(snap):
        if (r.get("status") or "").upper() not in ("ACTIVE", "RUNNING"):
            continue
        c = cpu.get(r["id"])
        if not c or c.get("cpu_avg") is None:
            continue
        if c["cpu_avg"] < CPU_IDLE_PCT:
            out.append(Finding(
                kind="idle", severity="info",
                title=f"{r.get('name') or r['id']} ociosa (CPU {c['cpu_avg']}%)",
                fingerprint=f"idle:{r['id']}",
                data={"id": r["id"], "name": r.get("name"), "cpu_avg": c["cpu_avg"]},
            ))
    return out


def det_cpu_spike(snap: dict) -> list[Finding]:
    """ECS con CPU avg > umbral sostenido en la ventana."""
    out = []
    cpu = _top_cpu_by_id(snap)
    for r in _ecs_list(snap):
        c = cpu.get(r["id"])
        if not c or c.get("cpu_avg") is None:
            continue
        if c["cpu_avg"] > CPU_SPIKE_PCT:
            out.append(Finding(
                kind="cpu_spike", severity="warn",
                title=f"{r.get('name') or r['id']} con CPU {c['cpu_avg']}%",
                fingerprint=f"cpu_spike:{r['id']}",
                data={"id": r["id"], "name": r.get("name"), "cpu_avg": c["cpu_avg"]},
            ))
    return out


def det_stopped_billable(snap: dict) -> list[Finding]:
    """ECS STOPPED en modo pay_per_use (no factura pero está parada) y
    ECS RUNNING sin métricas (gap de monitoring)."""
    out = []
    bill = _billing_by_id(snap)
    cpu = _top_cpu_by_id(snap)
    for r in _ecs_list(snap):
        status = (r.get("status") or "").upper()
        b = bill.get(r["id"])
        mode = (b or {}).get("mode")
        if status in ("STOPPED", "SHUTOFF") and mode == "pay_per_use":
            out.append(Finding(
                kind="stopped_billable", severity="info",
                title=f"{r.get('name') or r['id']} parada (pay-per-use, no factura)",
                fingerprint=f"stopped:{r['id']}",
                data={"id": r["id"], "name": r.get("name"), "mode": mode},
            ))
        if status in ("ACTIVE", "RUNNING") and r["id"] not in cpu:
            out.append(Finding(
                kind="no_metrics", severity="warn",
                title=f"{r.get('name') or r['id']} sin métricas (gap monitoring)",
                fingerprint=f"no_metrics:{r['id']}",
                data={"id": r["id"], "name": r.get("name")},
            ))
    return out


def det_cost_projection(snap: dict) -> list[Finding]:
    """Proyección de gasto mensual > budget."""
    budget = current_budget()
    if budget is None:
        return []
    b = snap.get("billing") or {}
    projected = b.get("projected_month")
    if projected is None or projected <= budget:
        return []
    over = round(projected - budget, 2)
    return [Finding(
        kind="cost_projection", severity="critical",
        title=f"Proyección mensual ${projected} supera budget ${budget} (+${over})",
        fingerprint="cost_projection:month",
        data={"projected": projected, "budget": budget, "over": over},
    )]


def det_cost_anomaly(snap: dict) -> list[Finding]:
    """Run-rate diario actual vs promedio histórico de los últimos meses.
    Dispara si la proyección del mes implica un daily run-rate > K× el histórico."""
    bill = snap.get("billing") or {}
    projected = bill.get("projected_month")
    hours_total = bill.get("hours_total_month")
    if projected is None or not isinstance(hours_total, (int, float)) or hours_total <= 0:
        return []
    current_daily = projected / hours_total * 24
    hist = snap.get("cost_history") or {}
    series = [s for s in (hist.get("series") or []) if isinstance(s.get("total"), (int, float))]
    # Excluir el mes corriente del baseline.
    cur_cycle = bill.get("cycle")
    closed = [s for s in series if s.get("cycle") != cur_cycle and s["total"] > 0]
    if len(closed) < 2:
        return []  # sin baseline suficiente
    import calendar as _cal
    daily_hist = []
    for s in closed:
        try:
            y, m = int(s["cycle"][:4]), int(s["cycle"][5:7])
            days = _cal.monthrange(y, m)[1]
            daily_hist.append(s["total"] / days)
        except (ValueError, KeyError):
            continue
    if not daily_hist:
        return []
    avg_daily = sum(daily_hist) / len(daily_hist)
    if avg_daily <= 0:
        return []
    ratio = round(current_daily / avg_daily, 2)
    if ratio < COST_ANOMALY_WARN_X:
        return []
    severity = "critical" if ratio >= COST_ANOMALY_CRIT_X else "warn"
    return [Finding(
        kind="cost_anomaly", severity=severity,
        title=f"Run-rate diario ${current_daily:,.0f} es {ratio}× el histórico (${avg_daily:,.0f}/día)",
        fingerprint=f"cost_anomaly:runrate:{cur_cycle}",
        data={"current_daily": round(current_daily, 2), "avg_daily": round(avg_daily, 2),
              "ratio": ratio, "projected": projected, "baseline_months": len(closed)},
    )]


# Puertos sensibles por nombre (para el título del finding).
_PORT_NAMES = {
    22: "SSH", 3389: "RDP", 3306: "MySQL", 5432: "PostgreSQL",
    6379: "Redis", 27017: "MongoDB", 9200: "Elasticsearch",
}


def _is_open_to_world(remote: str | None) -> bool:
    if not remote:
        return False
    return remote.strip() in ("0.0.0.0/0", "::/0", "0.0.0.0", "::")


def det_sg_open(snap: dict) -> list[Finding]:
    """Security group con regla ingress abierta a 0.0.0.0/0 en puerto sensible
    (o todos los puertos). Riesgo de exposición a internet."""
    out: list[Finding] = []
    for sg in snap.get("security_groups") or []:
        for r in sg.get("rules") or []:
            if (r.get("direction") or "") != "ingress":
                continue
            if not _is_open_to_world(r.get("remote_ip_prefix")):
                continue
            pmin, pmax = r.get("port_min"), r.get("port_max")
            # Sin puertos → todos los protocolos/puertos (worst case).
            all_ports = pmin is None and pmax is None
            sensitive = None
            if not all_ports:
                for p in SG_OPEN_SENSITIVE_PORTS:
                    if pmin is not None and pmax is not None and pmin <= p <= pmax:
                        sensitive = p
                        break
            if not all_ports and sensitive is None and not SG_OPEN_ALL_PORTS:
                continue
            if all_ports:
                title = f"{sg.get('name') or sg['id']} abierto a 0.0.0.0/0 (todos los puertos)"
                sev = "critical"
                port_desc = "all"
            else:
                name = _PORT_NAMES.get(sensitive, str(sensitive))
                title = f"{sg.get('name') or sg['id']} expone {name} ({sensitive}) a 0.0.0.0/0"
                # SSH/RDP/DB a internet → critical; resto → warn.
                sev = "critical" if sensitive in (22, 3389, 3306, 5432, 6379, 27017, 9200) else "warn"
                port_desc = str(sensitive)
            out.append(Finding(
                kind="sg_open", severity=sev, title=title,
                fingerprint=f"sg_open:{sg['id']}:{r.get('id') or port_desc}",
                data={"sg_id": sg["id"], "sg_name": sg.get("name"),
                      "rule_id": r.get("id"), "port": port_desc,
                      "protocol": r.get("protocol")},
            ))
    return out


def det_elb_5xx_spike(snap: dict) -> list[Finding]:
    """ELB con ratio de 5xx alto en la última ventana (app caída / ataque)."""
    out: list[Finding]
    out = []
    for lb in snap.get("elb_signals") or []:
        h5 = lb.get("http_5xx") or 0
        h2 = lb.get("http_2xx") or 0
        total = h5 + h2
        if total < ELB_5XX_MIN_COUNT or h5 <= 0:
            continue
        ratio_pct = round(h5 / total * 100, 1)
        if ratio_pct < ELB_5XX_RATIO_PCT:
            continue
        out.append(Finding(
            kind="elb_5xx_spike", severity="warn",
            title=f"{lb.get('name') or lb['id']} con {ratio_pct}% de 5xx ({h5}/{total})",
            fingerprint=f"elb_5xx:{lb['id']}",
            data={"id": lb["id"], "name": lb.get("name"),
                  "http_5xx": h5, "http_2xx": h2, "ratio_pct": ratio_pct},
        ))
    return out


def det_cts_security(snap: dict) -> list[Finding]:
    """Dos señales desde CTS:
    - IP de origen nueva (no vista en el baseline de los últimos días) → warn.
    - Evento con trace_rating=incident o code de error → critical."""
    out: list[Finding] = []
    cts = snap.get("cts")
    if not cts:
        return []
    events = cts.get("events") or []
    baseline = insights_service._ip_baseline()
    # IPs raras (no en baseline). Solo si hay baseline (si CTS histórico no anda
    # no alertamos por "todo es nuevo").
    if baseline:
        seen_now: set[str] = set()
        for ev in events:
            ip = ev.get("source_ip")
            if not ip or ip in baseline or ip in seen_now:
                continue
            seen_now.add(ip)
            out.append(Finding(
                kind="cts_rare_ip", severity="warn",
                title=f"IP de origen nueva en CTS: {ip}",
                fingerprint=f"cts_ip:{ip}",
                data={"ip": ip, "user": ev.get("user"),
                      "trace": ev.get("trace_name"), "service": ev.get("service_type")},
            ))
    # Incidentes / errores.
    for ev in events:
        rating = (ev.get("trace_rating") or "").lower()
        code = ev.get("code")
        code_err = isinstance(code, int) and code >= 400
        if rating != "incident" and not code_err:
            continue
        sev = "critical" if rating == "incident" else "warn"
        tid = ev.get("trace_name") or ev.get("time") or ""
        out.append(Finding(
            kind="cts_incident", severity=sev,
            title=f"CTS {rating or 'error'}: {ev.get('trace_name')} (code {code}) desde {ev.get('source_ip')}",
            fingerprint=f"cts_incident:{tid}:{ev.get('source_ip')}",
            data={"trace": ev.get("trace_name"), "code": code, "rating": rating,
                  "ip": ev.get("source_ip"), "user": ev.get("user"),
                  "service": ev.get("service_type")},
        ))
    return out


def det_disk_full(snap: dict) -> list[Finding]:
    """ECS o RDS con disco sobre umbral (riesgo de llenarse → outage)."""
    out: list[Finding] = []
    for h in snap.get("health") or []:
        disk = h.get("disk_pct")
        if disk is None:
            continue
        if disk >= DISK_CRIT_PCT:
            sev = "critical"
        elif disk >= DISK_WARN_PCT:
            sev = "warn"
        else:
            continue
        rtype = h.get("type")
        out.append(Finding(
            kind="disk_full", severity=sev,
            title=f"{h.get('name') or h['id']} ({rtype}) disco al {disk}%",
            fingerprint=f"disk_full:{h['id']}",
            data={"id": h["id"], "name": h.get("name"), "type": rtype, "disk_pct": disk},
        ))
    return out


def det_rds_cpu_high(snap: dict) -> list[Finding]:
    """RDS con CPU alto sostenido (riesgo de degradación)."""
    out: list[Finding] = []
    for h in snap.get("health") or []:
        if h.get("type") != "rds":
            continue
        cpu = h.get("cpu_pct")
        if cpu is None or cpu < RDS_CPU_HIGH_PCT:
            continue
        out.append(Finding(
            kind="rds_cpu_high", severity="warn",
            title=f"{h.get('name') or h['id']} (RDS) CPU al {cpu}%",
            fingerprint=f"rds_cpu_high:{h['id']}",
            data={"id": h["id"], "name": h.get("name"), "cpu_pct": cpu},
        ))
    return out


def det_cce_cpu_high(snap: dict) -> list[Finding]:
    """CCE cluster con CPU alto (nodos saturados)."""
    out: list[Finding] = []
    for h in snap.get("health") or []:
        if h.get("type") != "cce":
            continue
        cpu = h.get("cpu_pct")
        if cpu is None or cpu < CCE_CPU_HIGH_PCT:
            continue
        out.append(Finding(
            kind="cce_cpu_high", severity="warn",
            title=f"{h.get('name') or h['id']} (CCE) CPU al {cpu}%",
            fingerprint=f"cce_cpu_high:{h['id']}",
            data={"id": h["id"], "name": h.get("name"), "cpu_pct": cpu},
        ))
    return out


# --- Detectores adicionales (EVS/ELB/CTS/IAM) — 2026-09-04 ------------------
def det_evs_unused(snap: dict) -> list[Finding]:
    """EVS volumes available sin attachments → almacenamiento ocioso pago."""
    out: list[Finding] = []
    for v in observability_service.evs_unused_volumes():
        size = v.get("size_gb")
        size_desc = f" ({size} GB)" if size else ""
        out.append(Finding(
            kind="evs_unused", severity="warn",
            title=f"Volume {v['name']}{size_desc} sin usar (available, sin attach)",
            fingerprint=f"evs_unused:{v['id']}",
            data={"id": v["id"], "name": v.get("name"),
                  "size_gb": size, "volume_type": v.get("volume_type")},
        ))
    return out


def det_elb_no_backends(snap: dict) -> list[Finding]:
    """Load balancer sin backends (pool/members) → IP pública ociosa, tráfico al vacío."""
    out: list[Finding] = []
    for lb in observability_service.elb_without_backends():
        ip = lb.get("ip")
        ip_desc = f" ({ip})" if ip else ""
        out.append(Finding(
            kind="elb_no_backends", severity="warn",
            title=f"ELB {lb['name']}{ip_desc} sin backends",
            fingerprint=f"elb_no_backends:{lb['id']}",
            data={"id": lb["id"], "name": lb.get("name"),
                  "ip": ip, "status": lb.get("status")},
        ))
    return out


def det_cts_disabled(snap: dict) -> list[Finding]:
    """CTS tracker deshabilitado o ausente → auditoría de management ciega."""
    st = observability_service.cts_tracker_status()
    # Si no podemos verificar (SDK faltante / error de API), no alertamos.
    if st.get("error"):
        return []
    if st.get("available") and all(t.get("status") == "enabled" for t in st["trackers"]):
        return []
    if not st.get("available"):
        return [Finding(
            kind="cts_disabled", severity="critical",
            title="CTS tracker ausente — la cuenta no audita eventos de management",
            fingerprint="cts_disabled:none",
            data={"available": False},
        )]
    out: list[Finding] = []
    for t in st["trackers"]:
        if t.get("status") != "enabled":
            out.append(Finding(
                kind="cts_disabled", severity="critical",
                title=f"CTS tracker '{t.get('name')}' deshabilitado",
                fingerprint=f"cts_disabled:{t.get('id') or t.get('name')}",
                data={"id": t.get("id"), "name": t.get("name"),
                      "status": t.get("status"), "bucket": t.get("bucket")},
            ))
    return out


def det_iam_disabled(snap: dict) -> list[Finding]:
    """IAM users con enabled=False (baja lógica sin eliminar). Hygiene de identidad."""
    out: list[Finding] = []
    for u in observability_service.iam_disabled_users():
        out.append(Finding(
            kind="iam_disabled", severity="info",
            title=f"IAM user '{u.get('name')}' deshabilitado (no eliminado)",
            fingerprint=f"iam_disabled:{u.get('id') or u.get('name')}",
            data={"id": u.get("id"), "name": u.get("name"),
                  "pwd_status": u.get("pwd_status")},
        ))
    return out


_DETECTORS = (det_idle_running, det_cpu_spike, det_stopped_billable, det_cost_projection,
              det_cost_anomaly, det_sg_open, det_elb_5xx_spike, det_cts_security,
              det_disk_full, det_rds_cpu_high, det_cce_cpu_high,
              det_evs_unused, det_elb_no_backends, det_cts_disabled, det_iam_disabled)


def run_detectors(snap: dict) -> list[Finding]:
    out: list[Finding] = []
    for d in _DETECTORS:
        try:
            out.extend(d(snap))
        except Exception as e:  # noqa: BLE001
            logger.warning("insights: detector %s falló: %s", d.__name__, e)
    return out



