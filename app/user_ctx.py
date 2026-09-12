"""Quién es el usuario del request en curso, para el código que no recibe `User`.

Las tools locales del agente (cotizar) corren adentro del loop del modelo, que
las llama por nombre: no hay forma de pasarles la sesión ni el usuario por
parámetro sin que todo el loop conozca el dominio de cotizaciones.

Guardar una cotización SÍ necesita saber de quién es —una cotización ajena no se
puede ver ni exportar—, así que el id viaja por un ContextVar, igual que las
credenciales (ver `credentials.request_creds_ctx`).

Los ContextVars NO se heredan al crear un thread o una task: quien saque trabajo
del request (un `Thread`, un `asyncio.create_task` de background) tiene que
volver a publicarlo, como hace `agent.runs`.
"""
from __future__ import annotations

from contextvars import ContextVar

current_user_id: ContextVar[int | None] = ContextVar("current_user_id", default=None)
current_conversation_id: ContextVar[int | None] = ContextVar("current_conversation_id", default=None)


def set_user_id(uid: int | None) -> None:
    current_user_id.set(uid)


def get_user_id() -> int | None:
    return current_user_id.get()


def set_conversation_id(cid: int | None) -> None:
    current_conversation_id.set(cid)


def get_conversation_id() -> int | None:
    return current_conversation_id.get()
