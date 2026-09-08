"""Loop proactivo del agente Insights.

asyncio loop que cada TICK_SEC corre los detectores y redacta insights para
findings nuevos, con backoff exponencial ante fallos consecutivos y persistencia
del último tick en DB. Una vez por día genera el daily report.

Extraído de insights_service.py (split por tamaño). Detectores, reporte y
persistencia viven en sus módulos; este módulo orquesta.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from . import credentials, metrics
from .database import SessionLocal
from .insights_detectors import Finding, gather_snapshot, run_detectors
from .insights_report import craft_insight, generate_daily_report
from .insights_service import (
    BACKOFF_BASE,
    DAILY_HOUR,
    INSIGHTS_ENABLED,
    LLM_TIMEOUT_SEC,
    MAX_BACKOFF_SEC,
    TICK_SEC,
    _load_last_tick,
    _persist_finding,
    _persist_last_tick,
    _recent_fingerprints,
    current_budget,
    get_report,
)

logger = logging.getLogger(__name__)

# --- Estado del loop (module-global) ---------------------------------------
_loop_task: asyncio.Task | None = None
_last_tick_ok: bool = True
_last_scan_ts: float = _load_last_tick()  # epoch del último tick exitoso
_consecutive_failures: int = 0
_current_backoff_sec: int = 0  # delay aplicado tras fallo (0 = nominal)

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
    Una vez por día genera el daily report.

    Backoff exponencial ante fallos consecutivos: el delay crece como
    TICK_SEC * BACKOFF_BASE^failures hasta MAX_BACKOFF_SEC. Se resetea al primer
    tick exitoso. El estado del último tick se persiste en DB (sobrevive restarts)."""
    global _last_tick_ok, _last_scan_ts, _consecutive_failures, _current_backoff_sec
    # Pequeño offset inicial para no chocar con el arranque.
    await asyncio.sleep(min(15, TICK_SEC))
    while True:
        try:
            await _tick()
            _last_tick_ok = True
            _last_scan_ts = time.time()
            _consecutive_failures = 0
            _current_backoff_sec = 0
            _persist_last_tick(True)
            metrics.LOOP_TICKS.labels(ok="true").inc()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _last_tick_ok = False
            _consecutive_failures += 1
            _current_backoff_sec = min(
                int(TICK_SEC * (BACKOFF_BASE ** _consecutive_failures)),
                MAX_BACKOFF_SEC,
            )
            _persist_last_tick(False)
            metrics.LOOP_TICKS.labels(ok="false").inc()
            metrics.capture_exception(e)
            logger.exception(
                "insights: tick falló (%d consecutivos, backoff=%ds): %s",
                _consecutive_failures, _current_backoff_sec, e,
            )
        metrics.LOOP_BACKOFF.set(_current_backoff_sec)
        delay = _current_backoff_sec if _consecutive_failures else TICK_SEC
        await asyncio.sleep(delay)


async def _tick() -> None:
    """Tick per-user: itera usuarios con creds de Huawei, corre detectores con sus
    creds y persiste insights con su user_id. Así cada usuario ve solo sus hallazgos."""
    from .models import HuaweiCredential

    with SessionLocal() as db:
        user_ids = [uid for (uid,) in db.query(HuaweiCredential.user_id).distinct().all()]
    if not user_ids:
        return  # nadie conectó Huawei → skip

    for uid in user_ids:
        try:
            await _tick_for_user(uid)
        except Exception as e:  # noqa: BLE001
            logger.warning("insights: tick falló para user_id=%d: %s", uid, e)


async def _tick_for_user(user_id: int) -> None:
    from . import credential_store

    with SessionLocal() as db:
        creds = credential_store.load_credentials(db, user_id)
    if creds is None:
        return
    credentials.set_request_creds(creds)
    try:
        snap, findings = await asyncio.to_thread(_detect_sync)
        if findings:
            with SessionLocal() as db:
                seen = _recent_fingerprints(db, user_id)
            fresh = [f for f in findings if f.fingerprint not in seen]
            if fresh:
                logger.info("insights[user=%d]: %d findings nuevos de %d", user_id, len(fresh), len(findings))
                for f in fresh:
                    try:
                        body = await asyncio.wait_for(craft_insight(f), timeout=LLM_TIMEOUT_SEC)
                    except TimeoutError:
                        body = f.title
                        logger.warning("insights: craft_insight timeout para %s", f.fingerprint)
                    except Exception as e:  # noqa: BLE001
                        body = f.title
                        logger.warning("insights: craft_insight falló (%s): %s", f.fingerprint, e)
                    with SessionLocal() as db:
                        _persist_finding(db, f, body, user_id)
                        # Proponer acción correctiva si el finding mapea a una.
                        try:
                            from . import actions
                            actions.propose_from_finding(db, f.kind, f.data, f.title, user_id)
                        except Exception as e:  # noqa: BLE001
                            logger.debug("actions: propose falló para %s: %s", f.fingerprint, e)
        await _maybe_daily_report(user_id)
    finally:
        credentials.set_request_creds(None)


def _detect_sync() -> tuple[dict, list[Finding]]:
    snap = gather_snapshot()
    return snap, run_detectors(snap)


async def _maybe_daily_report(user_id: int) -> None:
    """Genera el daily report si es la hora y no existe todavía para este user."""
    now = datetime.now()  # noqa: DTZ005 — DAILY_HOUR es hora local del server, no UTC
    if now.hour != DAILY_HOUR:
        return
    today = now.strftime("%Y-%m-%d")
    if get_report(today, user_id):
        return
    logger.info("insights[user=%d]: generando daily report %s", user_id, today)
    try:
        reporte = await asyncio.wait_for(generate_daily_report(user_id), timeout=LLM_TIMEOUT_SEC * 3)
    except TimeoutError:
        logger.warning("insights: daily report timeout")
        return
    except Exception as e:  # noqa: BLE001
        logger.warning("insights: daily report falló: %s", e)
        return

    # El reporte ya estaba generado y guardado, pero se quedaba adentro de la
    # app: quien firma el contrato no entra todos los días. Se manda por los
    # canales configurados; si no hay ninguno, esto no hace nada.
    try:
        from . import notify

        if notify.canales_activos():
            await notify.enviar_reporte(reporte, destino_email=_email_de(user_id))
    except Exception as e:  # noqa: BLE001 — el envío nunca corta el loop
        logger.warning("insights: no se pudo enviar el reporte: %s", e)


def _email_de(user_id: int) -> str | None:
    from .models import User

    with SessionLocal() as db:
        u = db.query(User).filter(User.id == user_id).first()
        return u.email if u else None


def loop_status() -> dict:
    return {
        "enabled": INSIGHTS_ENABLED,
        "running": _loop_task is not None and not _loop_task.done(),
        "tick_sec": TICK_SEC,
        "daily_hour": DAILY_HOUR,
        "last_tick_ok": _last_tick_ok,
        "last_scan_ts": _last_scan_ts,
        "last_tick": _load_last_tick(),
        "consecutive_failures": _consecutive_failures,
        "backoff_sec": _current_backoff_sec,
        "max_backoff_sec": MAX_BACKOFF_SEC,
        "budget_monthly": current_budget(),
    }
