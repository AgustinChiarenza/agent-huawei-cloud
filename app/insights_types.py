"""Tipos compartidos del agente Insights.

Módulo **hoja**: no importa nada de `app`. Existe justamente para eso.

`Finding` vivía en `insights_detectors`, que importa la config de
`insights_service`, que a su vez importaba `Finding` de vuelta. Ese ciclo
resolvía sólo si el primer import de la cadena era `insights_service`: cualquier
módulo (o test) que empezara por `insights_detectors` o `insights_report`
reventaba con "cannot import name 'Finding' from partially initialized module".
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Finding:
    kind: str
    severity: str  # info | warn | critical
    title: str
    fingerprint: str
    data: dict

    def to_dict(self) -> dict:
        return asdict(self)
