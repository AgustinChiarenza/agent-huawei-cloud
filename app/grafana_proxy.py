"""Reverse proxy de Grafana a través de FastAPI (mismo origen HTTPS).

Grafana corre en su propio container (HTTP :3000). La app sirve HTTPS :443 con
cert self-signed. Si el frontend iframea Grafana directo (http://host:3000) desde
una página HTTPS, el browser lo bloquea por mixed content. Proxyear a través de
FastAPI resuelve esto: el iframe apunta a `/grafana/...` (mismo origen) y este
módulo forwardea al container interno.

Grafana se configura con `SERVE_FROM_SUB_PATH=true` + `ROOT_URL=.../grafana/` para
que todos sus assets internos se sirvan bajo `/grafana/` y el proxy path-preserving
funcione sin reescribir el HTML.

Las respuestas se leen eager (resp.content): los payloads de Grafana (HTML, JS
bundles, JSON de dashboards) no son grandes y esto evita bugs de streaming con
httpx. Websockets (live panels) no se proxyean → Grafana cae a polling.
"""
from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from .auth import uid_from_request

logger = logging.getLogger(__name__)

router = APIRouter()

GRAFANA_INTERNAL = "http://grafana:3000"
_PREFIX = "/grafana"

# Headers hop-by-hop que no se forwardean (RFC 7230 §6.1 + Host + content-length).
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})

# Credenciales de la app: no tienen nada que hacer del otro lado. Grafana no las
# usa (auth anónima) y reenviarlas expone el JWT del usuario a otro proceso.
_NO_FORWARD = frozenset({"authorization", "cookie", "x-credential-id"})


def _require_session(request: Request) -> None:
    """Exige sesión de la app para tocar Grafana.

    El middleware de auth sólo cubre /api/*, así que este proxy quedaba abierto:
    con el 443 publicado y GF_AUTH_ANONYMOUS_ENABLED, cualquiera veía los
    dashboards con los datos de la cuenta. Acepta bearer (fetch del front) o la
    cookie de sesión (el iframe, que es un documento y no puede mandar headers).
    """
    if uid_from_request(request) is None:
        raise HTTPException(status_code=401, detail="Requiere sesión para ver Grafana.")


@router.get(_PREFIX, include_in_schema=False)
async def grafana_root(request: Request) -> RedirectResponse:
    """`/grafana` → `/grafana/` (Grafana sirve el SPA bajo el sub-path)."""
    _require_session(request)
    return RedirectResponse(url=f"{_PREFIX}/", status_code=307)


@router.api_route(
    f"{_PREFIX}/{{path:path}}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
)
async def grafana_proxy(path: str, request: Request) -> Response:
    """Forwardea `/grafana/{path}` al container interno de Grafana (eager)."""
    _require_session(request)
    target_url = f"{GRAFANA_INTERNAL}{_PREFIX}/{path}"
    if request.url.query:
        target_url += f"?{request.url.query}"

    fwd_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP and k.lower() not in _NO_FORWARD
    }
    fwd_headers["X-Forwarded-Host"] = request.headers.get("host", "")
    fwd_headers["X-Forwarded-Proto"] = request.url.scheme
    fwd_headers["X-Forwarded-Prefix"] = _PREFIX

    body = await request.body()
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0), follow_redirects=False) as client:
        resp = await client.request(request.method, target_url, headers=fwd_headers, content=body)

    resp_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP}
    # Reescribir Location absoluta del container → path relativo al proxy.
    loc = resp_headers.get("location")
    if loc and loc.startswith(GRAFANA_INTERNAL):
        resp_headers["location"] = loc[len(GRAFANA_INTERNAL):]

    return Response(content=resp.content, status_code=resp.status_code, headers=resp_headers)
