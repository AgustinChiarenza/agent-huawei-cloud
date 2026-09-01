"""
Agente IA FinOps/SRE proactivo.

Tres responsabilidades:
  1. **Daily report**: snapshot de la cuenta → LLM → markdown con resumen de costo,
     top spenders, idle, anomalías y recomendaciones. 1×/día + on-demand.
  2. **Proactividad**: detectores deterministas cada N min (barato). Solo cuando
     aparece un finding NUEVO (fingerprint no visto en la ventana de dedup) se
     llama al LLM para redactar el insight. Persiste en `Insight`.
  3. **Ask**: chat libre con datos live de contexto.

Reusa `maas_client` (glm-5.2, OpenAI-compatible) y `observability_service`
(overview, ecs_billing_overview, list_resources, get_metric). No toca APIs de
Huawei nuevas.

El loop proactivo vive en el proceso uvicorn (single container) y respeta
`credentials.is_configured()`: si no hay login, skip silencioso.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from . import credentials
from . import maas_client
from . import observability_service
from .database import SessionLocal
from .models import Insight, DailyReport

logger = logging.getLogger(__name__)

# --- Config (env, defaults sane) -------------------------------------------
INSIGHTS_ENABLED = os.getenv("INSIGHTS_ENABLED", "1") == "1"
TICK_SEC = int(os.getenv("INSIGHTS_TICK_SEC", "300"))
DAILY_HOUR = int(os.getenv("INSIGHTS_DAILY_HOUR", "8"))
CPU_IDLE_PCT = float(os.getenv("INSIGHTS_CPU_IDLE_PCT", "1"))
CPU_SPIKE_PCT = float(os.getenv("INSIGHTS_CPU_SPIKE_PCT", "85"))
BUDGET_MONTHLY_RAW = os.getenv("INSIGHTS_BUDGET_MONTHLY", "").strip()
BUDGET_MONTHLY: float | None = float(BUDGET_MONTHLY_RAW) if BUDGET_MONTHLY_RAW else None
DEDUP_WINDOW_H = int(os.getenv("INSIGHTS_DEDUP_WINDOW_H", "24"))
LLM_TIMEOUT_SEC = float(os.getenv("INSIGHTS_LLM_TIMEOUT_SEC", "60"))

_loop_task: asyncio.Task | None = None
_last_tick_ok: bool = True


# --- Finding ----------------------------------------------------------------
@dataclass(frozen=True)
class Finding:
    kind: str
    severity: str  # info | warn | critical
    title: str
    fingerprint: str
    data: dict

    def to_dict(self) -> dict:
        return asdict(self)


# --- Snapshot ---------------------------------------------------------------
def gather_snapshot() -> dict:
    """Junta overview + billing + inventario. Defensivo: si una fuente falla
    (creds, BSS caído), devuelve parcial. Sync — correr en thread."""
    snap: dict = {"fetched_at": int(time.time() * 1000), "partial": False}
    try:
        snap["overview"] = observability_service.overview(15)
    except Exception as e:  # noqa: BLE001
        snap["overview"] = None
        snap["partial"] = True
        logger.warning("insights: overview falló: %s", e)
    try:
        snap["billing"] = observability_service.ecs_billing_overview()
    except Exception as e:  # noqa: BLE001
        snap["billing"] = None
        snap["partial"] = True
        logger.warning("insights: billing overview falló: %s", e)
    try:
        snap["resources"] = observability_service.list_resources()
    except Exception as e:  # noqa: BLE001
        snap["resources"] = []
        snap["partial"] = True
        logger.warning("insights: list_resources falló: %s", e)
    return snap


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
    if BUDGET_MONTHLY is None:
        return []
    b = snap.get("billing") or {}
    projected = b.get("projected_month")
    if projected is None or projected <= BUDGET_MONTHLY:
        return []
    over = round(projected - BUDGET_MONTHLY, 2)
    return [Finding(
        kind="cost_projection", severity="critical",
        title=f"Proyección mensual ${projected} supera budget ${BUDGET_MONTHLY} (+${over})",
        fingerprint=f"cost_projection:month",
        data={"projected": projected, "budget": BUDGET_MONTHLY, "over": over},
    )]


_DETECTORS = (det_idle_running, det_cpu_spike, det_stopped_billable, det_cost_projection)


def run_detectors(snap: dict) -> list[Finding]:
    out: list[Finding] = []
    for d in _DETECTORS:
        try:
            out.extend(d(snap))
        except Exception as e:  # noqa: BLE001
            logger.warning("insights: detector %s falló: %s", d.__name__, e)
    return out


# --- LLM wrappers -----------------------------------------------------------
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
    return await maas_client.chat_completion(
        [{"role": "system", "content": _SYSTEM},
         {"role": "user", "content": prompt}],
        temperature=0.4,
    )


async def generate_daily_report() -> dict:
    """Snapshot → LLM → markdown. Persiste en DailyReport (idempotente por fecha)."""
    snap = await asyncio.to_thread(gather_snapshot)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prompt = _build_daily_prompt(snap)
    body_md = await maas_client.chat_completion(
        [{"role": "system", "content": _SYSTEM},
         {"role": "user", "content": prompt}],
        temperature=0.5,
    )
    data_json = json.dumps(_slim_snapshot(snap), ensure_ascii=False, default=str)
    with SessionLocal() as db:
        existing = db.query(DailyReport).filter(DailyReport.date == today).first()
        if existing:
            existing.body_md = body_md
            existing.data_json = data_json
            existing.created_at = datetime.utcnow()
            db.commit()
            db.refresh(existing)
            row = existing
        else:
            row = DailyReport(date=today, body_md=body_md, data_json=data_json)
            db.add(row)
            db.commit()
            db.refresh(row)
    return {"date": row.date, "body_md": row.body_md, "created_at": row.created_at.isoformat()}


def _build_daily_prompt(snap: dict) -> str:
    ov = snap.get("overview") or {}
    bill = snap.get("billing") or {}
    rows = bill.get("top_n") or []
    top = sorted(rows, key=lambda r: r.get("spend_month") or 0, reverse=True)[:5]
    return (
        "Generá el reporte diario de la cuenta de Huawei Cloud con estas secciones "
        "en markdown: **Resumen de costo**, **Top spenders**, **Recursos idle**, "
        "**Anomalías**, **Recomendaciones**. Usá SOLO estos datos:\n\n"
        f"Región: {ov.get('region')}\n"
        f"Total recursos: {ov.get('total')} | por tipo: {ov.get('by_type')} | por estado: {ov.get('by_status')}\n"
        f"Facturación ECS fleet: total_mes=${bill.get('total_month')} "
        f"proyectado=${bill.get('projected_month')} fuente={bill.get('source')}\n"
        f"Top CPU: {ov.get('top_cpu')}\n"
        f"Top spenders (consumido este mes): "
        + json.dumps(
            [{"name": r.get("name"), "mode": r.get("mode"),
              "hours_on": r.get("hours_on_month"), "consumed": r.get("spend_month")}
             for r in top],
            ensure_ascii=False,
        )
    )


def _slim_snapshot(snap: dict) -> dict:
    """Para persistir junto al reporte (sin datos sensibles, sin series completas)."""
    ov = snap.get("overview") or {}
    bill = snap.get("billing") or {}
    return {
        "region": ov.get("region"),
        "total": ov.get("total"),
        "by_type": ov.get("by_type"),
        "by_status": ov.get("by_status"),
        "billing": {
            "total_month": bill.get("total_month"),
            "projected_month": bill.get("projected_month"),
            "source": bill.get("source"),
            "by_mode": bill.get("by_mode"),
        },
        "partial": snap.get("partial"),
    }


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


def _build_ask_context(question: str, snap: dict) -> str:
    """Heurística: carga más contexto según la pregunta. Siempre manda overview."""
    q = (question or "").lower()
    parts: list[str] = []
    ov = snap.get("overview") or {}
    parts.append(
        f"Snapshot live: región={ov.get('region')} total_recursos={ov.get('total')} "
        f"por_tipo={ov.get('by_type')} por_estado={ov.get('by_status')}"
    )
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
def list_insights(since_ts: float = 0, only_unread: bool = False) -> list[dict]:
    with SessionLocal() as db:
        q = db.query(Insight)
        if since_ts:
            since_dt = datetime.fromtimestamp(since_ts, tz=timezone.utc)
            q = q.filter(Insight.created_at >= since_dt)
        if only_unread:
            q = q.filter(Insight.acknowledged == False)  # noqa: E712
        rows = q.order_by(Insight.created_at.desc()).limit(200).all()
        return [_insight_to_dict(r) for r in rows]


def unread_count() -> int:
    with SessionLocal() as db:
        return db.query(Insight).filter(Insight.acknowledged == False).count()  # noqa: E712


def ack_insight(insight_id: int) -> bool:
    with SessionLocal() as db:
        r = db.query(Insight).get(insight_id)
        if not r:
            return False
        r.acknowledged = True
        db.commit()
        return True


def get_report(date: str | None = None) -> dict | None:
    date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with SessionLocal() as db:
        r = db.query(DailyReport).filter(DailyReport.date == date).first()
        if not r:
            return None
        return {"date": r.date, "body_md": r.body_md, "created_at": r.created_at.isoformat()}


def _insight_to_dict(r: Insight) -> dict:
    return {
        "id": r.id,
        "kind": r.kind,
        "severity": r.severity,
        "title": r.title,
        "body": r.body,
        "data": json.loads(r.data_json) if r.data_json else None,
        "fingerprint": r.fingerprint,
        "acknowledged": r.acknowledged,
        "created_at": r.created_at.isoformat(),
    }


def _recent_fingerprints(db: Session) -> set[str]:
    """Fingerprints con insight en la ventana de dedup (para no re-alertar)."""
    cutoff = datetime.utcnow().timestamp() - DEDUP_WINDOW_H * 3600
    since_dt = datetime.fromtimestamp(cutoff, tz=timezone.utc)
    rows = db.query(Insight.fingerprint).filter(Insight.created_at >= since_dt).all()
    return {fp for (fp,) in rows}


def _persist_finding(db: Session, f: Finding, body: str) -> Insight:
    row = Insight(
        kind=f.kind, severity=f.severity, title=f.title, body=body,
        data_json=json.dumps(f.data, ensure_ascii=False, default=str),
        fingerprint=f.fingerprint, acknowledged=False,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# --- Proactive loop ---------------------------------------------------------
async def start_proactive_loop() -> None:
    global _loop_task
    if not INSIGHTS_ENABLED:
        logger.info("insights: loop deshabilitado (INSIGHTS_ENABLED=0)")
        return
    if _loop_task and not _loop_task.done():
        return
    _loop_task = asyncio.create_task(_proactive_loop())
    logger.info("insights: loop proactivo arrancado (tick=%ds, daily_hour=%d)", TICK_SEC, DAILY_HOUR)


async def stop_proactive_loop() -> None:
    global _loop_task
    if _loop_task and not _loop_task.done():
        _loop_task.cancel()
        try:
            await _loop_task
        except asyncio.CancelledError:
            pass
    _loop_task = None
    logger.info("insights: loop proactivo detenido")


async def _proactive_loop() -> None:
    """Cada TICK_SEC: corre detectores y redacta insights para findings nuevos.
    Una vez por día genera el daily report."""
    global _last_tick_ok
    # Pequeño offset inicial para no chocar con el arranque.
    await asyncio.sleep(min(15, TICK_SEC))
    while True:
        try:
            await _tick()
            _last_tick_ok = True
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _last_tick_ok = False
            logger.exception("insights: tick falló: %s", e)
        await asyncio.sleep(TICK_SEC)


async def _tick() -> None:
    if not credentials.is_configured():
        return  # sin login → skip silencioso

    snap, findings = await asyncio.to_thread(_detect_sync)
    if not findings:
        await _maybe_daily_report()
        return

    # Dedup contra ventana.
    with SessionLocal() as db:
        seen = _recent_fingerprints(db)
    fresh = [f for f in findings if f.fingerprint not in seen]
    if not fresh:
        await _maybe_daily_report()
        return

    logger.info("insights: %d findings nuevos de %d", len(fresh), len(findings))
    for f in fresh:
        try:
            body = await asyncio.wait_for(craft_insight(f), timeout=LLM_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            body = f.title  # fallback: al menos queda el título
            logger.warning("insights: craft_insight timeout para %s", f.fingerprint)
        except Exception as e:  # noqa: BLE001
            body = f.title
            logger.warning("insights: craft_insight falló (%s): %s", f.fingerprint, e)
        with SessionLocal() as db:
            _persist_finding(db, f, body)

    await _maybe_daily_report()


def _detect_sync() -> tuple[dict, list[Finding]]:
    snap = gather_snapshot()
    return snap, run_detectors(snap)


async def _maybe_daily_report() -> None:
    """Genera el daily report si es la hora y no existe todavía."""
    now = datetime.now()
    if now.hour != DAILY_HOUR:
        return
    today = now.strftime("%Y-%m-%d")
    if get_report(today):
        return
    logger.info("insights: generando daily report %s", today)
    try:
        await asyncio.wait_for(generate_daily_report(), timeout=LLM_TIMEOUT_SEC * 3)
    except asyncio.TimeoutError:
        logger.warning("insights: daily report timeout")
    except Exception as e:  # noqa: BLE001
        logger.warning("insights: daily report falló: %s", e)


def loop_status() -> dict:
    return {
        "enabled": INSIGHTS_ENABLED,
        "running": _loop_task is not None and not _loop_task.done(),
        "tick_sec": TICK_SEC,
        "daily_hour": DAILY_HOUR,
        "last_tick_ok": _last_tick_ok,
        "budget_monthly": BUDGET_MONTHLY,
    }
