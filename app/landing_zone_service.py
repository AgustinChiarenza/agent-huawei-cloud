"""Orquestación del módulo de Landing Zone: organigrama y altas.

Dos cosas que el API no da servidas y son el valor del módulo:

1. **El árbol.** `GET /v1/landing-zone/configuration` devuelve la estructura
   anidada pero **sin IDs** (sólo nombres), así que sirve para mirar y no para
   operar. Para una UI donde hacés clic en una OU y creás algo adentro hace
   falta armar el árbol a mano desde `listar_ous()`, que sí trae
   `organizational_unit_id` y `parent_organizational_unit_id`.

2. **El alta de acceso.** Crear un permission set no le da acceso a nadie: hay
   que crearlo, agregarle políticas y recién ahí asociarlo a una cuenta con un
   principal. Son tres llamadas que fallan por separado. `alta_de_acceso()` las
   encadena y, si se corta en el medio, dice **hasta dónde llegó** en vez de
   devolver un error pelado que te deja sin saber qué quedó a medio crear.

El modo demo sirve para construir y mostrar la UI sin landing zone montado. No
se disfraza de dato real: toda respuesta lleva `source` ("live" o "demo") y,
cuando cae a demo sola, un warning que explica por qué.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from .landing_zone import (
    LandingZoneError,
    SinAccesoAOrganizacion,
    agregar_politica_sistema,
    crear_asignacion,
    crear_ou,
    crear_permission_set,
    crear_usuario,
    identity_center,
    listar_cuentas,
    listar_ous,
)

logger = logging.getLogger(__name__)

FIXTURE = Path(__file__).resolve().parent.parent / "data" / "landing_zone_demo.json"

_AVISO_DEMO = (
    "Showing demo data: RGC and IAM Identity Center only answer the "
    "organization's management account or a delegated administrator. Either the "
    "connected account is a member of the landing zone, or no landing zone "
    "exists yet \u2014 from the outside both look the same."
)

# Tope de OUs a las que se les piden cuentas. Son N+1 llamadas y una
# organización real tiene decenas de OUs, no miles; el tope evita que una
# respuesta inesperada se traduzca en cientos de requests a Huawei.
MAX_OUS_CON_CUENTAS = 200


def _cargar_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _en_ciclo(nodo: dict[str, Any], nodos: dict[str, dict[str, Any]]) -> bool:
    """Si subir por los parent_id desde `nodo` vuelve a pasar dos veces por el
    mismo id, hay ciclo y ese nodo no se puede colgar de su padre."""
    visto: set[str] = set()
    actual: str | None = nodo["id"]
    while actual:
        if actual in visto:
            return True
        visto.add(actual)
        padre = nodos.get(actual)
        actual = padre["parent_id"] if padre else None
    return False


def _armar_arbol(ous: list[dict[str, Any]],
                 cuentas_por_ou: dict[str, list[dict[str, Any]]]) -> dict | None:
    """Convierte la lista plana de OUs en un árbol.

    Las OUs huérfanas —padre que no vino en la lista— se cuelgan de la raíz en
    vez de desaparecer: que falte una página de la paginación no puede hacer
    que media organización se vuelva invisible en el organigrama.
    """
    nodos = {
        ou["organizational_unit_id"]: {
            "id": ou["organizational_unit_id"],
            "name": ou.get("organizational_unit_name", ""),
            "type": ou.get("organizational_unit_type", "CUSTOM"),
            "status": ou.get("organizational_unit_status", ""),
            "parent_id": ou.get("parent_organizational_unit_id") or None,
            "accounts": cuentas_por_ou.get(ou["organizational_unit_id"], []),
            "children": [],
        }
        for ou in ous
        if ou.get("organizational_unit_id")
    }
    if not nodos:
        return None

    raices = [n for n in nodos.values() if n["type"] == "ROOT"]
    raiz = raices[0] if raices else None

    for nodo in nodos.values():
        if nodo is raiz:
            continue
        padre = nodos.get(nodo["parent_id"]) if nodo["parent_id"] else None
        # Un ciclo en los parent_id (A→B, B→A) armaría `children` circulares y
        # `_contar` se iría en recursión infinita, colgando el request. No
        # debería pasar nunca viniendo de RGC, pero el árbol se arma con datos
        # de afuera y colgar el worker es un precio alto para confiar.
        if padre is None or padre is nodo or _en_ciclo(nodo, nodos):
            padre = raiz
        if padre is not None and padre is not nodo:
            padre["children"].append(nodo)

    if raiz is None:
        # Sin ROOT explícito: devolvemos la primera sin padre conocido para no
        # perder el árbol entero por un campo que no vino.
        sin_padre = [n for n in nodos.values()
                     if not n["parent_id"] or n["parent_id"] not in nodos]
        raiz = sin_padre[0] if sin_padre else next(iter(nodos.values()))

    for nodo in nodos.values():
        nodo["children"].sort(key=lambda n: (n["type"] != "CORE", n["name"]))
    return raiz


def _contar(nodo: dict[str, Any]) -> tuple[int, int]:
    ous, cuentas = 1, len(nodo["accounts"])
    for hijo in nodo["children"]:
        o, c = _contar(hijo)
        ous += o
        cuentas += c
    return ous, cuentas


def organigrama(region: str, demo: bool = False) -> dict[str, Any]:
    """Árbol de OUs con sus cuentas, más lo que se sabe de Identity Center.

    Si la cuenta no tiene landing zone cae a demo con un aviso, en vez de tirar
    un error: la UI tiene que poder mostrarse igual.
    """
    warnings: list[str] = []

    if not demo:
        try:
            ous = listar_ous(region)
            cuentas: dict[str, list[dict[str, Any]]] = {}
            for ou in ous[:MAX_OUS_CON_CUENTAS]:
                ou_id = ou.get("organizational_unit_id")
                if not ou_id:
                    continue
                try:
                    cuentas[ou_id] = listar_cuentas(region, ou_id)
                except LandingZoneError as e:
                    # Una OU que no contesta no puede tumbar el organigrama
                    # entero: queda sin cuentas y se avisa.
                    warnings.append(
                        f"Could not list accounts for OU "
                        f"{ou.get('organizational_unit_name') or ou_id}: {e}"
                    )
            if len(ous) > MAX_OUS_CON_CUENTAS:
                warnings.append(
                    f"{len(ous)} OUs found; accounts were loaded for the first "
                    f"{MAX_OUS_CON_CUENTAS}."
                )
            try:
                ic = identity_center(region)
            except LandingZoneError as e:
                ic = {}
                warnings.append(f"Could not read IAM Identity Center: {e}")

            raiz = _armar_arbol(ous, cuentas)
            total_ous, total_cuentas = _contar(raiz) if raiz else (0, 0)
            return {
                "source": "live",
                "region": region,
                "root": raiz,
                "identity_center": ic,
                "totals": {"ous": total_ous, "accounts": total_cuentas},
                "warnings": warnings,
            }
        except SinAccesoAOrganizacion as e:
            logger.info("sin landing zone, se cae a demo: %s", e)
            warnings.append(_AVISO_DEMO)

    fix = _cargar_fixture()
    raiz = _armar_arbol(fix["organizational_units"], fix["accounts_by_ou"])
    total_ous, total_cuentas = _contar(raiz) if raiz else (0, 0)
    return {
        "source": "demo",
        "region": region,
        "root": raiz,
        "identity_center": fix["identity_center"],
        "totals": {"ous": total_ous, "accounts": total_cuentas},
        "warnings": warnings,
    }


def nueva_ou(region: str, nombre: str, parent_id: str) -> dict[str, Any]:
    """Crea una OU registrada en RGC (con governance aplicada)."""
    ou = crear_ou(region, nombre, parent_id)
    return {
        "id": ou.get("organizational_unit_id"),
        "name": ou.get("organizational_unit_name"),
        "type": ou.get("organizational_unit_type"),
        "status": ou.get("organizational_unit_status"),
        "parent_id": ou.get("parent_organizational_unit_id"),
    }


def nuevo_usuario(identity_store_id: str, user_name: str, email: str,
                  nombre: str, apellido: str,
                  display_name: str = "") -> dict[str, Any]:
    u = crear_usuario(
        identity_store_id,
        user_name=user_name,
        display_name=display_name or f"{nombre} {apellido}".strip() or user_name,
        email=email,
        nombre=nombre,
        apellido=apellido,
    )
    return {"id": u.get("user_id"), "user_name": user_name, "email": email}


def alta_de_acceso(
    instance_id: str,
    nombre_permission_set: str,
    policy_ids: list[str],
    account_id: str,
    principal_id: str,
    principal_type: str = "USER",
    descripcion: str = "",
    session_duration: str = "PT4H",
) -> dict[str, Any]:
    """Crea el permission set, le pega las políticas y lo asigna a una cuenta.

    Son tres cosas que el API pide por separado y que sin encadenar no sirven de
    nada: un permission set sin políticas no autoriza, y sin asignación no se lo
    puede usar en ninguna cuenta. Eso es lo que hace "fácil" esta operación.

    Devuelve `steps` con lo que efectivamente pasó. Si se corta en el medio no
    se revierte lo anterior —el API no tiene transacción— pero queda dicho:
    borrar a ciegas un permission set recién creado puede pisar uno homónimo
    que ya existía.
    """
    pasos: list[dict[str, Any]] = []

    ps = crear_permission_set(instance_id, nombre_permission_set, descripcion,
                              session_duration)
    ps_id = (ps.get("permission_set") or {}).get("permission_set_id") or ps.get(
        "permission_set_id")
    pasos.append({"step": "create_permission_set", "ok": True,
                  "permission_set_id": ps_id})
    if not ps_id:
        return {"ok": False, "steps": pasos,
                "error": "the API did not return a permission_set_id"}

    for pid in policy_ids:
        try:
            agregar_politica_sistema(instance_id, ps_id, pid)
            pasos.append({"step": "attach_policy", "ok": True, "policy_id": pid})
        except LandingZoneError as e:
            pasos.append({"step": "attach_policy", "ok": False,
                          "policy_id": pid, "error": str(e)})
            return {"ok": False, "permission_set_id": ps_id, "steps": pasos,
                    "error": f"permission set created but policy {pid} failed"}

    try:
        asign = crear_asignacion(instance_id, ps_id, account_id, principal_id,
                                 principal_type)
        pasos.append({"step": "create_assignment", "ok": True,
                      "status": asign.get("account_assignment_creation_status")})
    except LandingZoneError as e:
        pasos.append({"step": "create_assignment", "ok": False, "error": str(e)})
        return {"ok": False, "permission_set_id": ps_id, "steps": pasos,
                "error": "permission set is ready but was not assigned"}

    return {"ok": True, "permission_set_id": ps_id, "steps": pasos}
