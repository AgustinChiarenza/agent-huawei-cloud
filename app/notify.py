"""Entrega de notificaciones: email, Slack y webhook genérico.

El daily report ya se generaba —el loop proactivo lo dispara a la hora
configurada y lo guarda en la base— pero se quedaba adentro de la app. Quien
firma el contrato no entra a la herramienta todos los días; el reporte le tiene
que llegar.

Tres canales porque los equipos ya tienen uno de los tres, y ninguno depende de
los otros: se configura el que se use y los demás quedan apagados.

Nada de esto puede tumbar el loop: un SMTP caído no es razón para que dejen de
generarse los reportes. Cada envío falla en silencio y queda en el log.
"""
from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage

import httpx

logger = logging.getLogger(__name__)

TIMEOUT = 15.0

# --- Configuración ----------------------------------------------------------
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "").strip() or SMTP_USER
SMTP_TLS = os.getenv("SMTP_TLS", "1") == "1"

SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "").strip()
NOTIFY_WEBHOOK_URL = os.getenv("NOTIFY_WEBHOOK_URL", "").strip()


def canales_activos() -> list[str]:
    activos = []
    if SMTP_HOST:
        activos.append("email")
    if SLACK_WEBHOOK_URL:
        activos.append("slack")
    if NOTIFY_WEBHOOK_URL:
        activos.append("webhook")
    return activos


def _enviar_email(destino: str, asunto: str, cuerpo: str) -> bool:
    if not SMTP_HOST or not destino:
        return False
    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = SMTP_FROM or SMTP_USER or "noreply@localhost"
    msg["To"] = destino
    msg.set_content(cuerpo)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT) as s:
        if SMTP_TLS:
            s.starttls()
        if SMTP_USER:
            s.login(SMTP_USER, SMTP_PASSWORD)
        s.send_message(msg)
    return True


async def _enviar_slack(titulo: str, cuerpo: str) -> bool:
    if not SLACK_WEBHOOK_URL:
        return False
    # Slack corta los bloques largos; el reporte completo vive en la app.
    texto = f"*{titulo}*\n{cuerpo[:3500]}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.post(SLACK_WEBHOOK_URL, json={"text": texto})
        r.raise_for_status()
    return True


async def _enviar_webhook(payload: dict) -> bool:
    """Webhook genérico. Cubre DingTalk, Teams o lo que el cliente ya tenga."""
    if not NOTIFY_WEBHOOK_URL:
        return False
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.post(NOTIFY_WEBHOOK_URL, json=payload)
        r.raise_for_status()
    return True


async def enviar_reporte(reporte: dict, destino_email: str | None = None) -> dict[str, bool]:
    """Manda el daily report por los canales configurados.

    Devuelve qué canal salió bien. Un canal caído no afecta a los otros ni al
    loop que lo llamó.
    """
    fecha = reporte.get("date", "")
    cuerpo = reporte.get("body_md") or ""
    titulo = f"Reporte diario de Huawei Cloud — {fecha}"
    resultado: dict[str, bool] = {}

    if SMTP_HOST and destino_email:
        try:
            import asyncio

            resultado["email"] = await asyncio.to_thread(
                _enviar_email, destino_email, titulo, cuerpo)
        except Exception as e:  # noqa: BLE001 — un SMTP caído no corta el loop
            logger.warning("notify: email falló: %s", e)
            resultado["email"] = False

    for nombre, corutina in (
        ("slack", _enviar_slack(titulo, cuerpo)),
        ("webhook", _enviar_webhook({"tipo": "daily_report", "fecha": fecha,
                                     "titulo": titulo, "cuerpo": cuerpo,
                                     "datos": reporte.get("data")})),
    ):
        try:
            enviado = await corutina
            if enviado:
                resultado[nombre] = True
        except Exception as e:  # noqa: BLE001
            logger.warning("notify: %s falló: %s", nombre, e)
            resultado[nombre] = False

    if resultado:
        logger.info("notify: reporte %s enviado por %s", fecha,
                    ", ".join(k for k, v in resultado.items() if v) or "ningún canal")
    return resultado
