"""Reporte diario, narrativo y chat ask del agente Insights.

craft_insight (redacción de un finding), generate_daily_report, build_report_struct
+ struct helpers, build_cost_trend, narrative prompt/fallback, ask/ask_stream
+ helpers de contexto.

Extraído de insights_service.py (split por tamaño). Finding y gather_snapshot
viven en insights_detectors; config y current_budget en el facade.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

from . import maas_client, observability_service
from .database import SessionLocal
from .insights_detectors import (
    Finding,
    _ecs_list,
    _top_cpu_by_id,
    det_cce_cpu_high,
    det_cost_anomaly,
    det_cts_security,
    det_disk_full,
    det_elb_5xx_spike,
    det_rds_cpu_high,
    det_sg_open,
    gather_snapshot,
)
from .insights_service import (
    CPU_IDLE_PCT,
    CPU_SPIKE_PCT,
    # Se usa en el prompt y en la narrativa de fallback, pero no estaba
    # importada: el daily report explotaba con NameError justo cuando había IPs
    # de origen nuevas en CTS — es decir, cuando había algo que reportar.
    CTS_BASELINE_DAYS,
    LLM_TIMEOUT_SEC,
    current_budget,
)
from .models import DailyReport

logger = logging.getLogger(__name__)

# --- Prompts systema --------------------------------------------------------
_SYSTEM = (
    "Sos un copilot SRE/FinOps de Huawei Cloud. Escribí en español, accionable, "
    "conciso (3-6 líneas). Usá markdown mínimo (**bold**, listas con '-'). "
    "No inventes números: usá solo los datos del contexto. "
    "Si no hay suficiente info, decilo."
)

async def craft_insight(f: Finding) -> str:
    """LLM redacta el cuerpo del insight a partir del finding."""
    prompt = (
        f"Encontraste esta anomalía en la cuenta del usuario:\n"
        f"tipo={f.kind} severidad={f.severity} titulo={f.title}\n"
        f"datos={json.dumps(f.data, ensure_ascii=False)}\n\n"
        f"Redactá una alerta breve y accionable. Terminá con una sugerencia concreta."
    )
    import time as _time

    from . import metrics
    t0 = _time.monotonic()
    try:
        return await maas_client.chat_completion(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": prompt}],
            temperature=0.4,
        )
    finally:
        metrics.LLM_LATENCY.labels(op="craft_insight").observe(_time.monotonic() - t0)


async def generate_daily_report(user_id: int | None = None) -> dict:
    """Snapshot → KPIs estructurados + tendencia + narrativa LLM.
    Persiste en DailyReport (idempotente por (user_id, fecha)). El cuerpo markdown es la
    narrativa analítica; `data` lleva los KPIs para render de dashboard."""
    snap = await asyncio.to_thread(gather_snapshot)
    struct = build_report_struct(snap)
    trend = await asyncio.to_thread(build_cost_trend, 6)
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    prompt = _build_narrative_prompt(struct)
    try:
        body_md = await asyncio.wait_for(
            maas_client.chat_completion(
                [{"role": "system", "content": _SYSTEM_NARRATIVE},
                 {"role": "user", "content": prompt}],
                temperature=0.5,
            ),
            timeout=LLM_TIMEOUT_SEC,
        )
    except Exception as e:  # noqa: BLE001
        body_md = _fallback_narrative(struct)
        logger.warning("insights: narrativa LLM falló, uso fallback: %s", e)

    data = {"struct": struct, "trend": trend}
    data_json = json.dumps(data, ensure_ascii=False, default=str)
    with SessionLocal() as db:
        q = db.query(DailyReport).filter(DailyReport.date == today)
        if user_id is not None:
            q = q.filter(DailyReport.user_id == user_id)
        existing = q.first()
        if existing:
            existing.body_md = body_md
            existing.data_json = data_json
            existing.created_at = datetime.now(UTC)
            db.commit()
            db.refresh(existing)
            row = existing
        else:
            row = DailyReport(date=today, body_md=body_md, data_json=data_json, user_id=user_id)
            db.add(row)
            db.commit()
            db.refresh(row)
    return {
        "date": row.date, "body_md": row.body_md, "data": data,
        "created_at": row.created_at.isoformat(),
    }


# --- Structured KPIs (determinísticos, sin LLM, sin None crudos) -------------
def _fmt_money(v) -> str:
    if isinstance(v, (int, float)):
        return f"${v:,.2f}"
    return "no disponible"


def build_report_struct(snap: dict) -> dict:
    """KPIs reales del snapshot para el dashboard. Nunca embebe None crudos:
    si una fuente no está disponible, marca `available: False` con razón."""
    ov = snap.get("overview") or {}
    bill = snap.get("billing") or {}
    resources = snap.get("resources") or []
    ecs = [r for r in resources if r.get("type") == "ecs"]
    cpu = _top_cpu_by_id(snap)

    by_type = ov.get("by_type") or {}
    by_status = ov.get("by_status") or {}
    running = sum(v for k, v in by_status.items()
                  if (k or "").upper() in ("ACTIVE", "RUNNING"))
    stopped = sum(v for k, v in by_status.items()
                  if (k or "").upper() in ("STOPPED", "SHUTOFF"))

    total_month = bill.get("total_month")
    projected_month = bill.get("projected_month")
    source = bill.get("source")
    cost_available = total_month is not None

    daily_run_rate = None
    hours_total = bill.get("hours_total_month")
    if projected_month is not None and isinstance(hours_total, (int, float)) and hours_total > 0:
        daily_run_rate = round(projected_month / hours_total * 24, 2)

    budget_status = None
    _budget = current_budget()
    if _budget is not None and projected_month is not None:
        budget_status = {
            "budget": _budget,
            "projected": projected_month,
            "over": round(projected_month - _budget, 2),
            "pct": round(projected_month / _budget * 100, 1) if _budget else None,
            "status": "over" if projected_month > _budget else "ok",
        }

    # top_spenders: si hay breakdown BSS de todos los servicios, se arma desde
    # ahí (ECS + RDS + ELB + EVS + NAT + ModelArts/MaaS + …). Sino, fallback al
    # top_n ECS-only. Antes era solo ECS y ModelArts/MaaS nunca aparecía.
    by_service = bill.get("by_service") or []
    if by_service:
        all_rows: list[dict] = []
        for svc in by_service:
            label = svc.get("label") or svc.get("service_type") or "?"
            for res in svc.get("resources") or []:
                all_rows.append({
                    "name": res.get("name") or res.get("id"),
                    "service": label,
                    "spend": res.get("amount"),
                    "region": res.get("region"),
                })
        top_spenders = [
            {
                "name": r.get("name"),
                "service": r.get("service"),
                "spend": r.get("spend"),
                "source": "bss",
            }
            for r in sorted(all_rows, key=lambda x: x.get("spend") or 0, reverse=True)[:6]
        ]
    else:
        rows = bill.get("top_n") or []
        top_spenders = [
            {
                "name": r.get("name") or r.get("id"),
                "service": "ECS",
                "mode": r.get("mode"),
                "spend": r.get("spend_month"),
                "projected": r.get("projected_month"),
                "hours_on": r.get("hours_on_month"),
                "source": r.get("source"),
            }
            for r in sorted(rows, key=lambda x: x.get("spend_month") or 0, reverse=True)[:6]
        ]

    idle, spikes, no_metrics = [], [], []
    for r in ecs:
        status = (r.get("status") or "").upper()
        if status not in ("ACTIVE", "RUNNING"):
            continue
        c = cpu.get(r["id"])
        if not c or c.get("cpu_avg") is None:
            no_metrics.append({"name": r.get("name") or r["id"], "id": r["id"]})
            continue
        if c["cpu_avg"] < CPU_IDLE_PCT:
            idle.append({"name": r.get("name") or r["id"], "id": r["id"], "cpu_avg": c["cpu_avg"]})
        if c["cpu_avg"] > CPU_SPIKE_PCT:
            spikes.append({"name": r.get("name") or r["id"], "id": r["id"], "cpu_avg": c["cpu_avg"]})

    return {
        "generated_at": snap.get("fetched_at"),
        "region": ov.get("region"),
        "partial": bool(snap.get("partial")),
        "fleet": {
            "total": ov.get("total") if ov.get("total") is not None else len(resources),
            "ecs_count": len(ecs),
            "by_type": by_type,
            "by_status": by_status,
            "running": running,
            "stopped": stopped,
        },
        "cost": {
            "available": cost_available,
            "total_month": total_month,
            "projected_month": projected_month,
            "daily_run_rate": daily_run_rate,
            "source": source,
            "scope": bill.get("scope") or "ecs_only",
            "ecs_total_month": bill.get("ecs_total_month"),
            "by_service": bill.get("by_service") or [],
            "resource_count": bill.get("resource_count"),
            "estimated": bill.get("estimated"),
            "budget": budget_status,
        },
        "top_spenders": top_spenders,
        "idle": idle,
        "spikes": spikes,
        "no_metrics": no_metrics,
        "security": _security_struct(snap),
        "health": _health_struct(snap),
        "anomalies_count": len(idle) + len(spikes) + len(no_metrics),
    }


def _health_struct(snap: dict) -> dict:
    """Resumen de salud de recursos (disk/CPU) para el dashboard."""
    disk = det_disk_full(snap)
    rds_cpu = det_rds_cpu_high(snap)
    cce_cpu = det_cce_cpu_high(snap)
    return {
        "disk_full_count": len(disk),
        "disk_full": [{"title": f.title, "severity": f.severity, "data": f.data} for f in disk[:8]],
        "rds_cpu_high_count": len(rds_cpu),
        "cce_cpu_high_count": len(cce_cpu),
        "cpu_high": [{"title": f.title, "data": f.data} for f in (rds_cpu + cce_cpu)[:6]],
    }


def _security_struct(snap: dict) -> dict:
    """Resumen de seguridad para el dashboard (counts + top items)."""
    sg_findings = det_sg_open(snap)
    elb_findings = det_elb_5xx_spike(snap)
    cts_findings = det_cts_security(snap)
    cost_anom = det_cost_anomaly(snap)
    rare_ips = [f for f in cts_findings if f.kind == "cts_rare_ip"]
    incidents = [f for f in cts_findings if f.kind == "cts_incident"]
    return {
        "sg_open_count": len(sg_findings),
        "sg_open": [{"title": f.title, "severity": f.severity, "data": f.data} for f in sg_findings[:8]],
        "elb_5xx_count": len(elb_findings),
        "elb_5xx": [{"title": f.title, "data": f.data} for f in elb_findings[:5]],
        "rare_ip_count": len(rare_ips),
        "rare_ips": [f.data.get("ip") for f in rare_ips[:10]],
        "incident_count": len(incidents),
        "incidents": [{"title": f.title, "severity": f.severity, "data": f.data} for f in incidents[:5]],
        "cost_anomaly": [{"title": f.title, "severity": f.severity, "data": f.data} for f in cost_anom],
    }


def build_cost_trend(months: int = 6) -> dict:
    """Serie mensual de costo de TODOS los recursos (BSS exacto) para sparkline.

    Antes usaba `ecs_billing_history` (solo ECS); ahora `billing_history` cubre
    toda la flota (ECS + RDS + ELB + EVS + NAT + …). Defensivo.
    """
    try:
        hist = observability_service.billing_history(months)
        series = [
            {"cycle": a.get("cycle"), "total": a.get("total")}
            for a in (hist.get("series") or [])
        ]
        return {
            "available": bool(series) and any(s.get("total") is not None for s in series),
            "series": series,
            "total": hist.get("total"),
            "peak": hist.get("peak"),
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("insights: cost trend falló: %s", e)
        return {"available": False, "series": []}


_SYSTEM_NARRATIVE = (
    "Sos el copilot SRE/FinOps de Huawei Cloud. Escribí en español, accionable, "
    "conciso. Usá markdown mínimo (**bold**, listas con '-'). "
    "No inventes números: usá solo los datos del contexto. "
    "Si una fuente no está disponible, decilo y sugerí cómo habilitarla."
)


def _build_narrative_prompt(s: dict) -> str:
    """Resumen limpio legible para el LLM. Nunca pasa None crudos."""
    fleet = s.get("fleet") or {}
    cost = s.get("cost") or {}
    lines = [
        f"Región: {s.get('region') or 'no disponible'}",
        f"Flota: {fleet.get('total', '?')} recursos ({fleet.get('ecs_count', '?')} ECS), "
        f"{fleet.get('running', '?')} running, {fleet.get('stopped', '?')} stopped.",
    ]
    if cost.get("available"):
        scope = cost.get("scope") or "ecs_only"
        label = "Costo mes (todos los recursos)" if scope == "all_resources" else "Costo ECS mes"
        lines.append(
            f"{label}: consumido {_fmt_money(cost.get('total_month'))}, "
            f"proyectado {_fmt_money(cost.get('projected_month'))}, fuente={cost.get('source')}."
        )
        if cost.get("daily_run_rate") is not None:
            lines.append(f"Run-rate diario estimado: {_fmt_money(cost.get('daily_run_rate'))}.")
    else:
        lines.append("Costo: no disponible (BSS/catálogo sin permiso o sin precios para la región).")
    b = cost.get("budget")
    if b:
        lines.append(
            f"Budget mensual: {_fmt_money(b['budget'])}; proyección {_fmt_money(b['projected'])} "
            f"({b.get('pct')}%); estado={b.get('status')}."
        )
    if s.get("top_spenders"):
        ts = ", ".join(f"{x['name']} ({_fmt_money(x['spend'])})" for x in s["top_spenders"][:5])
        lines.append(f"Top spenders: {ts}.")
    if s.get("idle"):
        lines.append(f"Idle (CPU<{CPU_IDLE_PCT}%): " + ", ".join(x["name"] for x in s["idle"]) + ".")
    if s.get("spikes"):
        lines.append(f"CPU spike (>{CPU_SPIKE_PCT}%): " + ", ".join(x["name"] for x in s["spikes"]) + ".")
    if s.get("no_metrics"):
        lines.append("Sin métricas (gap monitoring): " + ", ".join(x["name"] for x in s["no_metrics"]) + ".")
    sec = s.get("security") or {}
    if sec.get("sg_open_count"):
        lines.append(f"SG abiertos a internet: {sec['sg_open_count']} (puertos sensibles expuestos).")
    if sec.get("elb_5xx_count"):
        lines.append(f"ELB con spike de 5xx: {sec['elb_5xx_count']}.")
    if sec.get("rare_ip_count"):
        lines.append(f"IPs de origen nuevas en CTS: {sec['rare_ip_count']} (no vistas en {CTS_BASELINE_DAYS}d).")
    if sec.get("incident_count"):
        lines.append(f"Incidentes/errores en CTS: {sec['incident_count']}.")
    for a in sec.get("cost_anomaly") or []:
        lines.append(f"Anomalía de costo: {a['title']}.")
    h = s.get("health") or {}
    if h.get("disk_full_count"):
        lines.append(f"Discos sobre umbral: {h['disk_full_count']} (riesgo de outage).")
    if h.get("rds_cpu_high_count") or h.get("cce_cpu_high_count"):
        lines.append(f"CPU alto: {h.get('rds_cpu_high_count', 0)} RDS, {h.get('cce_cpu_high_count', 0)} CCE.")
    summary = "\n".join(lines)
    return (
        "Acá el snapshot real de la cuenta del usuario:\n\n"
        f"{summary}\n\n"
        "Escribí el apartado **Análisis y recomendaciones** en markdown español con: "
        "1) lectura ejecutiva del estado (2-3 líneas), 2) riesgos/anomalías priorizados, "
        "3) 2-4 recomendaciones accionables y concretas (apagar X, migrar a RI, revisar Y). "
        "Usá SOLO los datos de arriba. Si algo no está disponible, no lo inventes."
    )


def _fallback_narrative(s: dict) -> str:
    """Narrativa determinista si el LLM falla. Siempre útil, nunca vacía."""
    cost = s.get("cost") or {}
    fleet = s.get("fleet") or {}
    out = ["## Análisis y recomendaciones"]
    if cost.get("available"):
        out.append(
            f"- Consumo del mes **{_fmt_money(cost.get('total_month'))}**, "
            f"proyección **{_fmt_money(cost.get('projected_month'))}** (fuente: {cost.get('source')})."
        )
    else:
        out.append("- Costo no disponible: verificá permisos de BSS o el catálogo de precios para la región.")
    if s.get("idle"):
        out.append(
            f"- {len(s['idle'])} ECS ociosas: " + ", ".join(x["name"] for x in s["idle"])
            + ". Considerá apagarlas si no se usan."
        )
    if s.get("spikes"):
        out.append(f"- {len(s['spikes'])} ECS con CPU elevada: " + ", ".join(x["name"] for x in s["spikes"]) + ".")
    if s.get("no_metrics"):
        out.append(f"- {len(s['no_metrics'])} ECS sin métricas (gap de monitoring).")
    sec = s.get("security") or {}
    if sec.get("sg_open_count"):
        out.append(f"- 🔴 {sec['sg_open_count']} security groups abiertos a 0.0.0.0/0 en puertos sensibles. Cerrá el acceso o limitá por IP.")
    if sec.get("elb_5xx_count"):
        out.append(f"- {sec['elb_5xx_count']} ELB con spike de 5xx (revisá app upstream / posible ataque).")
    if sec.get("rare_ip_count"):
        out.append(f"- {sec['rare_ip_count']} IPs de origen nuevas en CTS (no vistas en {CTS_BASELINE_DAYS} días).")
    if sec.get("incident_count"):
        out.append(f"- {sec['incident_count']} incidentes/errores en trazas de auditoría CTS.")
    for a in sec.get("cost_anomaly") or []:
        out.append(f"- Anomalía de costo: {a['title']}.")
    h = s.get("health") or {}
    if h.get("disk_full_count"):
        out.append(f"- 🔴 {h['disk_full_count']} discos sobre umbral (riesgo de outage). Liberá espacio o ampliá el volumen.")
    if h.get("rds_cpu_high_count") or h.get("cce_cpu_high_count"):
        out.append(f"- CPU alto en {h.get('rds_cpu_high_count', 0)} RDS y {h.get('cce_cpu_high_count', 0)} CCE.")
    out.append(
        f"- Flota: {fleet.get('total', '?')} recursos, {fleet.get('running', '?')} running, "
        f"{fleet.get('stopped', '?')} stopped."
    )
    return "\n".join(out)


# --- Ask (chat con datos live) ---------------------------------------------
async def ask(question: str, history: list[dict] | None = None) -> str:
    """Responde una pregunta del usuario usando datos live como contexto."""
    snap = await asyncio.to_thread(gather_snapshot)
    context = _build_ask_context(question, snap)
    msgs = [{"role": "system", "content": _SYSTEM + "\n\n" + context}]
    for h in (history or [])[-10:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": question})
    return await maas_client.chat_completion(msgs, temperature=0.5)


async def ask_stream(question: str, history: list[dict] | None = None):
    snap = await asyncio.to_thread(gather_snapshot)
    context = _build_ask_context(question, snap)
    msgs = [{"role": "system", "content": _SYSTEM + "\n\n" + context}]
    for h in (history or [])[-10:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": question})
    async for tok in maas_client.chat_completion_stream(msgs, temperature=0.5):
        yield tok


_ES_MONTHS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}


def _detect_cycle(question: str) -> str | None:
    """Detecta un ciclo YYYY-MM en la pregunta del usuario. Acepta:
    '2025-12', '12-2025', 'diciembre 2025', 'diciembre de 2025',
    'mes pasado'/'mes anterior' → mes previo al corriente. Devuelve 'YYYY-MM'."""
    import re
    q = (question or "").lower()
    now = datetime.now(UTC)
    # YYYY-MM o YYYY/MM
    m = re.search(r"\b(20\d{2})[-/](\d{1,2})\b", q)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}"
    # MM-YYYY (12-2025)
    m = re.search(r"\b(\d{1,2})[-/](20\d{2})\b", q)
    if m:
        mo, y = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}"
    # 'mes pasado' / 'mes anterior' / 'el mes pasado'
    if any(k in q for k in ("mes pasado", "mes anterior", "el mes pasado", "el mes anterior")):
        prev = now.replace(day=1) - timedelta(days=1)
        return prev.strftime("%Y-%m")
    # 'diciembre de 2025' / 'diciembre 2025'
    for name, mo in _ES_MONTHS.items():
        m = re.search(rf"\b{name}\b(?:\s+de\s+)?\s*(20\d{{2}})", q)
        if m:
            return f"{int(m.group(1)):04d}-{mo:02d}"
    return None


def _build_ask_context(question: str, snap: dict) -> str:
    """Heurística: carga más contexto según la pregunta. Siempre manda overview.
    Si la pregunta nombra un ciclo (YYYY-MM, mes en español, 'mes pasado'),
    carga facturación + breakdown de ESE ciclo para que el agente pueda
    responder sobre meses históricos, no solo el corriente."""
    q = (question or "").lower()
    parts: list[str] = []
    ov = snap.get("overview") or {}
    parts.append(
        f"Snapshot live: región={ov.get('region')} total_recursos={ov.get('total')} "
        f"por_tipo={ov.get('by_type')} por_estado={ov.get('by_status')}"
    )
    cycle = _detect_cycle(question)
    if cycle:
        parts.append(f"Ciclo consultado por el usuario: {cycle}")
        try:
            bd = observability_service.bss_cycle_breakdown(cycle)
            if bd and bd.get("available") is not False:
                parts.append(
                    f"Breakdown {cycle}: total=${bd.get('total')} "
                    f"servicios={len(bd.get('by_service') or [])}"
                )
                top = sorted(bd.get("by_service") or [],
                             key=lambda s: s.get("amount") or 0, reverse=True)[:8]
                parts.append("Top servicios " + cycle + ": " + json.dumps(
                    [{"svc": s.get("label"), "amount": s.get("amount"),
                      "recursos": s.get("resource_count")}
                     for s in top], ensure_ascii=False,
                ))
        except Exception as e:  # noqa: BLE001
            logger.warning("insights: breakdown %s falló: %s", cycle, e)
        try:
            hist = observability_service.ecs_billing_overview(cycle=cycle)
            if hist:
                parts.append(
                    f"Facturación ECS {cycle}: total=${hist.get('total_month')} "
                    f"fuente={hist.get('source')}"
                )
                rows = hist.get("top_n") or []
                parts.append("Por ECS " + cycle + ": " + json.dumps(
                    [{"name": r.get("name"), "mode": r.get("mode"),
                      "hours_on": r.get("hours_on_month"), "consumed": r.get("spend_month")}
                     for r in rows], ensure_ascii=False,
                ))
        except Exception as e:  # noqa: BLE001
            logger.warning("insights: billing %s falló: %s", cycle, e)
        # Contexto histórico explícito → el LLM sabe que NO hable del mes corriente.
        parts.append(
            f"Respondé usando los datos del ciclo {cycle} de arriba. "
            f"Si algún dato no vino, decilo; no inventes."
        )
        return "\n".join(parts)

    # Siempre incluir resumen de costo (barato y casi siempre relevante).
    bill = snap.get("billing") or {}
    if bill:
        parts.append(
            f"Costo ECS mes: total=${bill.get('total_month')} "
            f"proyectado=${bill.get('projected_month')} fuente={bill.get('source')}"
        )
    if any(k in q for k in ("cost", "gast", "billing", "factur", "presupuesto", "$", "usd", "plata", "precio")):
        bill = snap.get("billing") or {}
        rows = bill.get("top_n") or []
        parts.append(
            f"Facturación ECS: total_mes=${bill.get('total_month')} "
            f"proyectado=${bill.get('projected_month')} fuente={bill.get('source')}"
        )
        parts.append("Por ECS: " + json.dumps(
            [{"name": r.get("name"), "mode": r.get("mode"),
              "hours_on": r.get("hours_on_month"), "consumed": r.get("spend_month"),
              "projected": r.get("projected_month")}
             for r in rows],
            ensure_ascii=False,
        ))
    if any(k in q for k in ("cpu", "carga", "performance", "perf", "uso", "memor")):
        parts.append(f"Top CPU: {ov.get('top_cpu')}")
    if any(k in q for k in ("idle", "ocios", "parad", "stopped", "shutoff", "encend", "estado", "instanci", "ecs")):
        ecs = _ecs_list(snap)
        parts.append("ECS: " + json.dumps(
            [{"name": r.get("name"), "status": r.get("status"), "flavor": r.get("flavor")}
             for r in ecs],
            ensure_ascii=False,
        ))
    return "\n".join(parts)


# --- DB helpers -------------------------------------------------------------
