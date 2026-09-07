"""Headers de seguridad + CSP nonce-based.

Middleware que inyecta:
  - Strict-Transport-Security (HSTS)
  - X-Content-Type-Options: nosniff
  - X-Frame-Options: DENY
  - Referrer-Policy: strict-origin-when-cross-origin
  - Permissions-Policy (camera/mic/geo off)
  - Content-Security-Policy con nonce por request para el HTML servido en `/`.

El CSP usa `script-src 'self' 'nonce-<n>'` + `style-src 'self' 'unsafe-inline'`
(hay estilos inline en el front). Si rompe algo, pasar a Report-Only vía env
`CSP_REPORT_ONLY=1`.
"""
import logging
import os
import secrets

logger = logging.getLogger(__name__)

CSP_REPORT_ONLY = os.getenv("CSP_REPORT_ONLY", "0") == "1"

_BASE_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains; preload",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def _csp_header(nonce: str) -> tuple[str, str]:
    csp = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    name = "Content-Security-Policy-Report-Only" if CSP_REPORT_ONLY else "Content-Security-Policy"
    return name, csp


async def security_headers_middleware(request, call_next):
    nonce = secrets.token_urlsafe(16)
    # El nonce se expone al HTML servido en `/` vía request.state; main.py lo usa
    # al inyectar los <script> tags. Para los assets estáticos no aplica CSP.
    request.state.csp_nonce = nonce
    response = await call_next(request)
    # /grafana/* es un reverse proxy a Grafana, que setea sus propios headers
    # (CSP, X-Frame-Options con ALLOW_EMBEDDING). Si inyectamos los nuestros
    # (X-Frame-Options: DENY + CSP con nonce) rompemos el iframe y los scripts
    # del SPA. Pasamos los headers de Grafana sin tocarlos.
    if request.url.path.startswith("/grafana"):
        return response
    for k, v in _BASE_HEADERS.items():
        response.headers.setdefault(k, v)
    # CSP solo en documentos HTML (no en /static/* ni en /api/*).
    ctype = response.headers.get("content-type", "")
    if "text/html" in ctype:
        name, csp = _csp_header(nonce)
        response.headers.setdefault(name, csp)
    return response
