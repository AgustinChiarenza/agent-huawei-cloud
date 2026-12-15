"""
Agente IA FinOps/SRE proactivo — facade.

Tres responsabilidades (ahora split en módulos para mantener archivos <800 LOC):
  1. **Daily report** + **Ask** → `insights_report.py`.
  2. **Detectores** deterministas → `insights_detectors.py`.
  3. **Loop proactivo** (backoff + last_tick persistido) → `insights_loop.py`.

Este módulo conserva: config (env), settings persistidos (budget, last_tick),
persistencia de insights (list/ack/get_report) y re-exports de la API pública
para que `main.py` y los tests sigan usando `insights_service.X`.

Reusa `maas_client` (deepseek-v4.1-flash-1017, OpenAI-compatible) y `observability_service`.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime

from sqlalchemy.orm import Session

# maas_client se re-exporta para que los tests puedan monkeypatchear
# `ins.maas_client.chat_completion` (craft_insight vive en insights_report
# pero usa el mismo objeto módulo).
from . import maas_client  # noqa: E402,F401
from .database import SessionLocal
from .models import AppSetting, DailyReport, Insight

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
# Cost anomaly
COST_ANOMALY_WARN_X = float(os.getenv("INSIGHTS_COST_ANOMALY_WARN_X", "1.5"))
COST_ANOMALY_CRIT_X = float(os.getenv("INSIGHTS_COST_ANOMALY_CRIT_X", "2.0"))
# Security groups
SG_OPEN_SENSITIVE_PORTS = tuple(
    int(p) for p in os.getenv("INSIGHTS_SG_SENSITIVE_PORTS", "22,3389,3306,5432,6379,27017,9200").split(",")
)
SG_OPEN_ALL_PORTS = os.getenv("INSIGHTS_SG_ALL_PORTS_FLAG", "1") == "1"
# ELB spikes
ELB_5XX_RATIO_PCT = float(os.getenv("INSIGHTS_ELB_5XX_RATIO_PCT", "10"))
ELB_5XX_MIN_COUNT = float(os.getenv("INSIGHTS_ELB_5XX_MIN_COUNT", "20"))
ELB_CPS_SPIKE = float(os.getenv("INSIGHTS_ELB_CPS_SPIKE", "500"))
# CTS rare IP
CTS_BASELINE_DAYS = int(os.getenv("INSIGHTS_CTS_BASELINE_DAYS", "7"))
# Resource health
DISK_CRIT_PCT = float(os.getenv("INSIGHTS_DISK_CRIT_PCT", "90"))
DISK_WARN_PCT = float(os.getenv("INSIGHTS_DISK_WARN_PCT", "85"))
RDS_CPU_HIGH_PCT = float(os.getenv("INSIGHTS_RDS_CPU_HIGH_PCT", "90"))
CCE_CPU_HIGH_PCT = float(os.getenv("INSIGHTS_CCE_CPU_HIGH_PCT", "90"))
# Backoff exponencial del loop ante fallos consecutivos.
MAX_BACKOFF_SEC = int(os.getenv("INSIGHTS_MAX_BACKOFF_SEC", "1800"))  # cap 30 min
BACKOFF_BASE = float(os.getenv("INSIGHTS_BACKOFF_BASE", "2.0"))


# --- Settings persistidos (budget, last_tick, etc.) -------------------------
# AppSetting ahora tiene PK `id` + unique (user_id, key). Hasta la Fase 6 los
# settings son globales (user_id=NULL). Buscamos por (user_id IS NULL, key).
def _setting_query(db, key: str, user_id: int | None = None):
    return db.query(AppSetting).filter(AppSetting.key == key, AppSetting.user_id == user_id)


def _get_setting(key: str, user_id: int | None = None) -> str | None:
    try:
        with SessionLocal() as db:
            r = _setting_query(db, key, user_id).first()
            return r.value if r else None
    except Exception:  # noqa: BLE001 — tabla sin crear (tests) → fallback env
        return None


def _set_setting(key: str, value: str | None, user_id: int | None = None) -> None:
    with SessionLocal() as db:
        r = _setting_query(db, key, user_id).first()
        if r is None:
            r = AppSetting(key=key, value=value, user_id=user_id)
            db.add(r)
        else:
            r.value = value
        db.commit()


def _persist_last_tick(ok: bool, user_id: int | None = None) -> None:
    """Persiste ts+ok del último tick en AppSetting para sobrevivir restarts."""
    try:
        _set_setting("loop_last_tick", json.dumps({"ts": time.time(), "ok": ok}), user_id)
    except Exception:  # noqa: BLE001
        pass


def _load_last_tick(user_id: int | None = None) -> float:
    """Lee el ts del último tick persistido (0.0 si no hay / error)."""
    raw = _get_setting("loop_last_tick", user_id)
    if not raw:
        return 0.0
    try:
        return float(json.loads(raw).get("ts", 0.0))
    except (ValueError, TypeError):
        return 0.0


def current_budget(user_id: int | None = None) -> float | None:
    """Budget mensual efectivo: DB (override) → env → None.
    Lee live para que la UI de budget impacte al instante."""
    raw = _get_setting("budget_monthly", user_id)
    if raw is None or raw.strip() == "":
        return BUDGET_MONTHLY  # fallback al env (INSIGHTS_BUDGET_MONTHLY)
    try:
        return float(raw)
    except ValueError:
        return BUDGET_MONTHLY


def get_budget(user_id: int | None = None) -> dict:
    """Estado del budget para la UI."""
    b = current_budget(user_id)
    return {"amount": b, "source": "db" if _get_setting("budget_monthly", user_id) not in (None, "") else "env"}


def set_budget(amount: float | None, user_id: int | None = None) -> dict:
    """Persiste el budget mensual (None o <=0 → limpia el override y vuelve al env)."""
    if amount is None or amount <= 0:
        _set_setting("budget_monthly", None, user_id)
    else:
        _set_setting("budget_monthly", str(round(float(amount), 2)), user_id)
    return get_budget(user_id)


# --- Persistencia de insights (feed, ack, reportes) -------------------------
# Finding vive en insights_types (módulo hoja): importarlo de insights_detectors
# cerraba el ciclo con este módulo y la cadena sólo resolvía si arrancaba acá.
from .insights_types import Finding  # noqa: E402


def list_insights(
    since_ts: float = 0,
    only_unread: bool = False,
    severity: str | None = None,
    kind: str | None = None,
    acknowledged: bool | None = None,
    user_id: int | None = None,
) -> list[dict]:
    with SessionLocal() as db:
        q = db.query(Insight)
        if user_id is not None:
            q = q.filter(Insight.user_id == user_id)
        if since_ts:
            since_dt = datetime.fromtimestamp(since_ts, tz=UTC)
            q = q.filter(Insight.created_at >= since_dt)
        if only_unread:
            q = q.filter(Insight.acknowledged == False)  # noqa: E712
        if severity:
            q = q.filter(Insight.severity == severity)
        if kind:
            q = q.filter(Insight.kind == kind)
        if acknowledged is True:
            q = q.filter(Insight.acknowledged == True)  # noqa: E712
        elif acknowledged is False:
            q = q.filter(Insight.acknowledged == False)  # noqa: E712
        rows = q.order_by(Insight.created_at.desc()).limit(200).all()
        return [_insight_to_dict(r) for r in rows]


def unread_count(user_id: int | None = None) -> int:
    with SessionLocal() as db:
        q = db.query(Insight).filter(Insight.acknowledged == False)  # noqa: E712
        if user_id is not None:
            q = q.filter(Insight.user_id == user_id)
        return q.count()


def ack_insight(insight_id: int, user_id: int | None = None) -> bool:
    with SessionLocal() as db:
        q = db.query(Insight).filter(Insight.id == insight_id)
        if user_id is not None:
            q = q.filter(Insight.user_id == user_id)
        r = q.first()
        if not r:
            return False
        r.acknowledged = True
        db.commit()
        return True


def ack_all(severity: str | None = None, kind: str | None = None, user_id: int | None = None) -> int:
    """Marca todas las no leídas (opcionalmente filtradas) como leídas.
    Devuelve la cantidad ackeada."""
    with SessionLocal() as db:
        q = db.query(Insight).filter(Insight.acknowledged == False)  # noqa: E712
        if user_id is not None:
            q = q.filter(Insight.user_id == user_id)
        if severity:
            q = q.filter(Insight.severity == severity)
        if kind:
            q = q.filter(Insight.kind == kind)
        rows = q.all()
        for r in rows:
            r.acknowledged = True
        db.commit()
        return len(rows)


def distinct_kinds(user_id: int | None = None) -> list[str]:
    """Kinds presentes en el feed — para poblar el filtro del front."""
    with SessionLocal() as db:
        q = db.query(Insight.kind)
        if user_id is not None:
            q = q.filter(Insight.user_id == user_id)
        rows = q.distinct().all()
        return sorted(k for (k,) in rows if k)


def get_report(date: str | None = None, user_id: int | None = None) -> dict | None:
    date = date or datetime.now(UTC).strftime("%Y-%m-%d")
    with SessionLocal() as db:
        q = db.query(DailyReport).filter(DailyReport.date == date)
        if user_id is not None:
            q = q.filter(DailyReport.user_id == user_id)
        r = q.first()
        if not r:
            return None
        data = None
        if r.data_json:
            try:
                data = json.loads(r.data_json)
            except Exception:  # noqa: BLE001
                data = None
        return {
            "date": r.date, "body_md": r.body_md, "data": data,
            "created_at": r.created_at.isoformat(),
        }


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


def _recent_fingerprints(db: Session, user_id: int | None = None) -> set[str]:
    """Fingerprints con insight en la ventana de dedup (para no re-alertar)."""
    cutoff = datetime.now(UTC).timestamp() - DEDUP_WINDOW_H * 3600
    since_dt = datetime.fromtimestamp(cutoff, tz=UTC)
    q = db.query(Insight.fingerprint).filter(Insight.created_at >= since_dt)
    if user_id is not None:
        q = q.filter(Insight.user_id == user_id)
    rows = q.all()
    return {fp for (fp,) in rows}


def _persist_finding(db: Session, f: Finding, body: str, user_id: int | None = None) -> Insight:
    row = Insight(
        kind=f.kind, severity=f.severity, title=f.title, body=body,
        data_json=json.dumps(f.data, ensure_ascii=False, default=str),
        fingerprint=f.fingerprint, acknowledged=False, user_id=user_id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    try:
        from . import metrics
        metrics.INSIGHTS_FINDINGS.labels(kind=f.kind, severity=f.severity).inc()
    except Exception:  # noqa: BLE001
        pass
    return row


# --- Re-exports del split (facade perezoso) --------------------------------
# Detectores, reporte/ask y loop se extrajeron a sus módulos por tamaño y se
# re-exportan acá para preservar la API pública (insights_service.X).
#
# Resolución PEREZOSA: esos módulos importan config de acá, así que un
# `from .insights_detectors import (...)` en este punto cerraba el ciclo y la
# cadena sólo resolvía si el primer import era insights_service. Con __getattr__
# (PEP 562) este módulo no importa a los otros en tiempo de import.
_FACADE: dict[str, str] = {
    "_ip_baseline": "insights_detectors",
    "det_cce_cpu_high": "insights_detectors",
    "det_cost_anomaly": "insights_detectors",
    "det_cost_projection": "insights_detectors",
    "det_cpu_spike": "insights_detectors",
    "det_cts_disabled": "insights_detectors",
    "det_cts_security": "insights_detectors",
    "det_disk_full": "insights_detectors",
    "det_elb_5xx_spike": "insights_detectors",
    "det_elb_no_backends": "insights_detectors",
    "det_evs_unused": "insights_detectors",
    "det_iam_disabled": "insights_detectors",
    "det_idle_running": "insights_detectors",
    "det_rds_cpu_high": "insights_detectors",
    "det_sg_open": "insights_detectors",
    "det_stopped_billable": "insights_detectors",
    "gather_snapshot": "insights_detectors",
    "run_detectors": "insights_detectors",
    "loop_status": "insights_loop",
    "start_proactive_loop": "insights_loop",
    "stop_proactive_loop": "insights_loop",
    "_build_narrative_prompt": "insights_report",
    "_fallback_narrative": "insights_report",
    "ask": "insights_report",
    "ask_stream": "insights_report",
    "build_cost_trend": "insights_report",
    "build_report_struct": "insights_report",
    "craft_insight": "insights_report",
    "generate_daily_report": "insights_report",
}


def __getattr__(name: str):
    module_name = _FACADE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(f".{module_name}", __package__), name)
    globals()[name] = value  # cachea: la próxima vez no pasa por __getattr__
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_FACADE))
