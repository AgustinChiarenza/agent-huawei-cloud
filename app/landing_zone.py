"""Cliente del API de Landing Zone: RGC + IAM Identity Center.

**Por qué firma a mano en vez de usar el SDK.** El resto del repo usa los SDK de
Huawei (ver `obs_client`), y acá se podría: `huaweicloudsdkrgc`,
`huaweicloudsdkidentitycenter`, `huaweicloudsdkorganizations` y
`huaweicloudsdkidentitycenterstore` publican todos el 3.1.212 que pinea
`requirements.txt`. Son cuatro dependencias nuevas para hacer CRUD REST contra
un API que no tiene nada raro: la firma SDK-HMAC-SHA256 son quince líneas —no
tiene la derivación de scope por región/servicio de SigV4— y ya está probada
contra la cuenta real. Si el módulo crece a paginadores, reintentos o modelos
tipados, pasarse al SDK es un refactor contenido: todo entra por `_pedir`.

**Qué servicio hace qué** (API Reference de RGC, Issue 01 2026-02-27):

- **RGC** crea OUs y cuentas, y además es el que devuelve el árbol para el
  organigrama. No es sólo el orquestador, que fue la primera lectura.
- **Identity Center** crea usuarios, grupos y permission sets. RGC sólo los
  **lee** (`GET /v1/landing-zone/identity-center` no tiene POST).
- **Organizations** no se usa: una OU creada por ahí queda sin las governance
  policies, mientras que el POST de RGC la deja auto-registrada.

Ojo con los dos roots de path de Identity Center: los usuarios cuelgan de
`/v1/identity-stores/{identity_store_id}` y los permission sets de
`/v1/instances/{instance_id}`. Son IDs distintos y no son intercambiables.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from . import credentials

logger = logging.getLogger(__name__)

ALGORITMO = "SDK-HMAC-SHA256"

# Identity Center es global: un solo host, sin región. RGC sí es regional y vive
# en la home region del landing zone (`GET /v1/landing-zone/home-region`).
HOST_IDENTITY_CENTER = "identitycenter.myhuaweicloud.com"
HOST_RGC = "rgc.{region}.myhuaweicloud.com"

TIMEOUT = 30.0

# RGC contesta esto cuando la cuenta no tiene landing zone montado. No es falta
# de permisos: `home-region` responde 200 igual. Lo separamos del resto de los
# 404 porque es el único que tiene sentido traducir a "todavía no hay nada".
SIN_LANDING_ZONE = "RGC.1209"


class LandingZoneError(Exception):
    """Error hablando con RGC o Identity Center."""


class SinAccesoAOrganizacion(LandingZoneError):
    """Estos APIs no le contestan a la cuenta que llamó.

    Pasa en dos casos que de afuera se ven igual: que no haya landing zone
    montado, o —mucho más común— que el AK/SK sea de una **cuenta miembro**.
    RGC e Identity Center sólo atienden a la management account de la
    organización o a un delegated administrator.

    Ninguno de los tres códigos lo dice (`RGC.1209` habla de "no landing zone
    created for this account", `Organizations.1015` de quién puede llamar,
    `IIC.1223` de "Organizations not enabled"), así que es fácil leerlos como
    "no hay nada montado" y equivocarse. Por eso el mensaje que sale a la UI
    nombra la management account.

    Es un estado esperable, no una falla: la pantalla cae a demo en vez de
    mostrar un error rojo.
    """



def _firmar(
    access_key: str,
    secret_key: str,
    method: str,
    host: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    content_type: str | None = None,
) -> dict[str, str]:
    """Firma SDK-HMAC-SHA256.

    Parecido a SigV4 pero sin derivación de scope por región/servicio: la clave
    de firma es el SK pelado. El path canónico lleva barra final obligatoria.
    """
    fecha = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    headers = {"host": host, "x-sdk-date": fecha}
    if content_type:
        headers["content-type"] = content_type

    firmados = ";".join(sorted(headers))
    canon_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
    canon_path = path if path.endswith("/") else path + "/"
    canon = (
        f"{method}\n{canon_path}\n{query}\n{canon_headers}\n"
        f"{firmados}\n{hashlib.sha256(body).hexdigest()}"
    )
    sts = f"{ALGORITMO}\n{fecha}\n{hashlib.sha256(canon.encode()).hexdigest()}"
    firma = hmac.new(secret_key.encode(), sts.encode(), hashlib.sha256).hexdigest()

    out = {
        "X-Sdk-Date": fecha,
        "Authorization": (
            f"{ALGORITMO} Access={access_key}, "
            f"SignedHeaders={firmados}, Signature={firma}"
        ),
    }
    if content_type:
        out["Content-Type"] = content_type
    return out


def _creds():
    creds = credentials.resolve_creds()
    if not creds:
        raise LandingZoneError("no hay credenciales en el contexto del request")
    return creds


def _pedir(
    host: str,
    method: str,
    path: str,
    query: str = "",
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Una llamada firmada. Traduce el 404 de RGC.1209 a `SinAccesoAOrganizacion`."""
    creds = _creds()
    raw = json.dumps(body).encode() if body is not None else b""
    headers = _firmar(
        creds.access_key,
        creds.secret_key,
        method,
        host,
        path,
        query=query,
        body=raw,
        content_type="application/json" if body is not None else None,
    )
    url = f"https://{host}{path}" + (f"?{query}" if query else "")
    try:
        r = httpx.request(method, url, headers=headers, content=raw or None,
                          timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise LandingZoneError(f"{method} {path}: {type(e).__name__}") from e

    if r.status_code >= 400:
        try:
            err = r.json()
        except ValueError:
            err = {}
        code = err.get("error_code", "")
        msg = err.get("error_msg", r.text[:300])
        # Organizations.1015 e IIC.1223 son el mismo hecho contado por otro
        # servicio: la cuenta no está en una organización.
        if code == SIN_LANDING_ZONE or code in ("Organizations.1015", "IIC.1223"):
            raise SinAccesoAOrganizacion(msg)
        raise LandingZoneError(f"{method} {path} -> {r.status_code} {code}: {msg}")

    if not r.content:
        return {}
    try:
        return r.json()
    except ValueError:
        return {}


def _rgc(region: str, method: str, path: str, **kw) -> dict[str, Any]:
    return _pedir(HOST_RGC.format(region=region), method, path, **kw)


def _ic(method: str, path: str, **kw) -> dict[str, Any]:
    return _pedir(HOST_IDENTITY_CENTER, method, path, **kw)


def _paginar(pedir, clave: str, limite_paginas: int = 50) -> list[dict[str, Any]]:
    """Recorre `page_info.next_marker` hasta agotar.

    El tope de páginas es un cinturón: si el API devolviera un marker que se
    repite, un `while` pelado colgaría el request para siempre.
    """
    items: list[dict[str, Any]] = []
    marker: str | None = None
    for _ in range(limite_paginas):
        data = pedir(marker)
        items.extend(data.get(clave) or [])
        marker = (data.get("page_info") or {}).get("next_marker")
        if not marker:
            break
    return items


# --- RGC: lectura (el organigrama) -----------------------------------------


def home_region(region: str) -> str:
    """Región donde vive el landing zone. Devuelve "" si no hay ninguno montado.

    Es la única llamada de RGC que contesta 200 sin landing zone, así que sirve
    para distinguir "credenciales mal" de "no hay nada montado".
    """
    return (_rgc(region, "GET", "/v1/landing-zone/home-region") or {}).get(
        "home_region", ""
    )


def estado(region: str) -> dict[str, Any]:
    return _rgc(region, "GET", "/v1/landing-zone/status")


def configuracion(region: str) -> dict[str, Any]:
    """`organization_structure` entera: OUs con sus cuentas anidadas, regiones y
    config de logging. Es el organigrama ya armado, en una sola llamada."""
    return _rgc(region, "GET", "/v1/landing-zone/configuration")


def listar_ous(region: str) -> list[dict[str, Any]]:
    """OUs registradas. Cada una trae `parent_organizational_unit_id`, que es de
    donde sale el árbol, y `organizational_unit_type` ∈ CORE|CUSTOM|ROOT."""
    def pedir(marker):
        q = f"marker={marker}" if marker else ""
        return _rgc(region, "GET",
                    "/v1/managed-organization/managed-organizational-units",
                    query=q)

    return _paginar(pedir, "managed_organizational_units")


def listar_cuentas(region: str, ou_id: str) -> list[dict[str, Any]]:
    """Cuentas enroladas en una OU: `account_type` ∈ LOGGING|SECURITY|PRIMARY,
    más `state`, `owner` (CUSTOM o RGC) e `identity_store_user_name`."""
    def pedir(marker):
        q = f"marker={marker}" if marker else ""
        return _rgc(
            region, "GET",
            f"/v1/managed-organization/managed-organizational-units/{ou_id}"
            "/managed-accounts",
            query=q,
        )

    return _paginar(pedir, "managed_accounts")


def identity_center(region: str) -> dict[str, Any]:
    """Lo que RGC sabe de Identity Center: `identity_store_id`,
    `user_portal_url`, `permission_sets[]` y `groups[]`. Sólo lectura."""
    return _rgc(region, "GET", "/v1/landing-zone/identity-center")


# --- RGC: escritura ---------------------------------------------------------


def crear_ou(region: str, nombre: str, parent_id: str) -> dict[str, Any]:
    """Crea una OU y la deja **auto-registrada** en RGC, o sea con las
    governance policies del padre aplicadas.

    Por eso va por RGC y no por el API de Organizations: la misma OU creada por
    Organizations queda fuera de la governance y hay que registrarla aparte.
    """
    return _rgc(region, "POST",
                "/v1/managed-organization/managed-organizational-units",
                body={"name": nombre, "parent_id": parent_id})


# --- Identity Center --------------------------------------------------------


def listar_instancias() -> list[dict[str, Any]]:
    """El `instance_id` que piden los permission sets. Es distinto del
    `identity_store_id` que piden los usuarios."""
    return (_ic("GET", "/v1/instances") or {}).get("instances") or []


def crear_usuario(
    identity_store_id: str,
    user_name: str,
    display_name: str,
    email: str,
    nombre: str,
    apellido: str,
) -> dict[str, Any]:
    """Crea un usuario en el identity store.

    `name` es un objeto obligatorio aunque `display_name` ya venga aparte, y
    `emails` es una lista de exactamente un elemento con `primary` — el API
    rechaza la lista vacía y también la de dos.
    """
    return _ic("POST", f"/v1/identity-stores/{identity_store_id}/users", body={
        "user_name": user_name,
        "display_name": display_name,
        "name": {"given_name": nombre, "family_name": apellido},
        "emails": [{"value": email, "primary": True, "type": "work"}],
    })


def crear_grupo(identity_store_id: str, nombre: str,
                descripcion: str = "") -> dict[str, Any]:
    return _ic("POST", f"/v1/identity-stores/{identity_store_id}/groups", body={
        "display_name": nombre,
        "description": descripcion,
    })


def crear_permission_set(
    instance_id: str,
    nombre: str,
    descripcion: str = "",
    session_duration: str = "PT4H",
) -> dict[str, Any]:
    """Crea el permission set vacío.

    **No sirve de nada solo.** Hay que agregarle políticas
    (`agregar_politica_sistema`) y después asociarlo a una cuenta con un
    principal (`crear_asignacion`). Ver `landing_zone_service.alta_de_acceso`,
    que es el que encadena los cuatro pasos.

    `nombre` tiene tope de 32 caracteres y `session_duration` va en ISO 8601.
    """
    return _ic("POST", f"/v1/instances/{instance_id}/permission-sets", body={
        "name": nombre,
        "description": descripcion,
        "session_duration": session_duration,
    })


def agregar_politica_sistema(instance_id: str, permission_set_id: str,
                             policy_id: str) -> dict[str, Any]:
    return _ic("POST",
               f"/v1/instances/{instance_id}/permission-sets/{permission_set_id}"
               "/system-policies", body={"policy_id": policy_id})


def crear_asignacion(
    instance_id: str,
    permission_set_id: str,
    account_id: str,
    principal_id: str,
    principal_type: str = "USER",
) -> dict[str, Any]:
    """Ata permission set + cuenta + principal. Es asíncrono: devuelve un status
    que hay que pollear, no un alta ya hecha."""
    return _ic("POST", f"/v1/instances/{instance_id}/account-assignments",
               body={
                   "permission_set_id": permission_set_id,
                   "target_id": account_id,
                   "target_type": "ACCOUNT",
                   "principal_id": principal_id,
                   "principal_type": principal_type,
               })
