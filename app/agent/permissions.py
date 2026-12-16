"""Qué puede hacer el agente, y bajo qué condiciones.

Hasta ahora la respuesta estaba repartida: una allowlist en `mcp_client` para las
tools de lectura, un chequeo de guardrails suelto antes del apply, y el gate
`propose → approve → apply` de `actions.py` que sólo cubría las acciones FinOps.
Nada de eso decía, en un solo lugar, qué está permitido en una conversación.

Este módulo es ese lugar. Dos ejes:

**Efecto** — qué le hace una operación a la cuenta:
  `lectura`  consulta y no cambia nada.
  `plan`     genera o simula (write de archivos, init, validate, plan). No toca infra.
  `apply`    muta infraestructura real. Irreversible en la práctica.

**Modo** — cuánto se le permite a una conversación:
  `solo_lectura`  consultar. Ni siquiera planificar.
  `plan`          consultar y planificar; mutar requiere aprobación explícita.
  `apply_auto`    mutar sin aprobación, pero nunca sin guardrails y costo.

`plan` es el default porque es lo que la app ya hacía: el pipeline corre
init → validate → plan solo, y el apply lo pide el usuario. El arnés no cambia
ese comportamiento, lo vuelve explícito y verificable.

Default deny: una operación que no está clasificada no se ejecuta. Agregar una
tool nueva sin decir qué efecto tiene la deja bloqueada, que es el lado correcto
para equivocarse.
"""
from __future__ import annotations

import os
from enum import StrEnum


class Efecto(StrEnum):
    LECTURA = "lectura"
    PLAN = "plan"
    APPLY = "apply"


class Modo(StrEnum):
    SOLO_LECTURA = "solo_lectura"
    PLAN = "plan"
    APPLY_AUTO = "apply_auto"


MODO_DEFAULT = Modo(os.getenv("AGENT_DEFAULT_MODE", Modo.PLAN.value))

# Comandos de Terraform por efecto. `destroy` es apply: borrar es mutar.
_EFECTO_COMANDO: dict[str, Efecto] = {
    "init": Efecto.PLAN,
    "validate": Efecto.PLAN,
    "plan": Efecto.PLAN,
    "apply": Efecto.APPLY,
    "destroy": Efecto.APPLY,
}

# Qué efectos habilita cada modo por sí solo. APPLY nunca está acá: pasa por
# `requiere_aprobacion`, que es lo que obliga a que alguien mire antes.
_PERMITE: dict[Modo, set[Efecto]] = {
    Modo.SOLO_LECTURA: {Efecto.LECTURA},
    Modo.PLAN: {Efecto.LECTURA, Efecto.PLAN},
    Modo.APPLY_AUTO: {Efecto.LECTURA, Efecto.PLAN, Efecto.APPLY},
}


class Denegado(Exception):
    """La operación no está permitida en este modo."""

    def __init__(self, motivo: str, modo: Modo, efecto: Efecto):
        super().__init__(motivo)
        self.motivo = motivo
        self.modo = modo
        self.efecto = efecto


def efecto_de_comando(comando: str) -> Efecto | None:
    """Efecto de un comando de Terraform. None si no está clasificado."""
    return _EFECTO_COMANDO.get(comando)


def efecto_de_tool(nombre: str) -> Efecto | None:
    """Efecto de una tool del MCP.

    Sólo las de la allowlist read-only tienen efecto conocido; el resto queda
    sin clasificar y por lo tanto bloqueada. La allowlist ya era la barrera —
    esto la expresa en el mismo vocabulario que el resto del arnés.
    """
    from .. import mcp_client
    from . import api_tools

    if api_tools.es_mutacion(nombre):
        return Efecto.APPLY
    if nombre in mcp_client._HWC_READONLY_TOOLS or nombre == api_tools.RECURSOS_EP:
        return Efecto.LECTURA
    return None


def modo_de(valor: str | None) -> Modo:
    """Modo a partir de lo guardado en la conversación. Valor raro → el default."""
    if not valor:
        return MODO_DEFAULT
    try:
        return Modo(valor)
    except ValueError:
        return MODO_DEFAULT


def permite(modo: Modo, efecto: Efecto | None) -> bool:
    """¿El modo habilita este efecto sin aprobación? None (sin clasificar) → no."""
    if efecto is None:
        return False
    return efecto in _PERMITE[modo]


def requiere_aprobacion(modo: Modo, efecto: Efecto | None) -> bool:
    """¿Se puede hacer, pero recién después de que alguien lo apruebe?"""
    return efecto is Efecto.APPLY and modo is Modo.PLAN


def verificar(modo: Modo, efecto: Efecto | None, que: str) -> None:
    """Lanza `Denegado` si la operación no está permitida ni es aprobable.

    `que` es lo que se intentó, para que el mensaje sirva: quien lo lee tiene
    que entender qué pedir o qué cambiar.
    """
    if permite(modo, efecto) or requiere_aprobacion(modo, efecto):
        return
    if efecto is None:
        raise Denegado(
            f"'{que}' no está clasificada, así que no se ejecuta. "
            f"Agregala a app/agent/permissions.py declarando su efecto.",
            modo, Efecto.APPLY,
        )
    raise Denegado(
        f"'{que}' es una operación de tipo '{efecto.value}' y esta conversación "
        f"está en modo '{modo.value}'. Cambiá el modo para permitirla.",
        modo, efecto,
    )
