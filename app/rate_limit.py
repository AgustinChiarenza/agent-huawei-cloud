"""Rate limiting ligero (sliding window en memoria) vía middleware.

Evita decorar cada ruta con slowapi (que exigiría `request: Request` en todas las
signatures). En su lugar, un middleware aplica límites por path-prefix usando como
key el user_id (si autenticado) o la IP del cliente.

Límites configurados en `LIMITS`. Storage en memoria (dict). Para prod, cambiar a
Redis (mismo interface: incr + ttl). `RATELIMIT_STORAGE_URI` se respeta solo si
empieza con `redis://` (futuro); por ahora memory.

No es un limit exacto al milisegundo (suficiente para anti-abuso de login/chat/tf).
"""
import logging
import os
import time
from collections import defaultdict
from threading import Lock

logger = logging.getLogger(__name__)

# (path_prefix, max_calls, window_sec). Se evalúa en orden; primero que matchea.
LIMITS = [
    ("/api/users/login", 5, 60),       # 5/min  anti-bruteforce
    # El cambio de password verifica la actual, así que es otra superficie de
    # bruteforce — con la ventaja para el atacante de que ya tiene un token.
    ("/api/users/password", 5, 60),    # 5/min
    ("/api/users/register", 5, 60),    # 5/min
    ("/api/chat/stream", 20, 60),      # 20/min
    ("/api/chat-voice", 20, 60),       # 20/min
    ("/api/chat", 20, 60),             # 20/min
    ("/api/tf/pipeline", 10, 60),      # 10/min
    ("/api/tf/run", 10, 60),           # 10/min
    ("/api/tf/write", 10, 60),         # 10/min
    ("/api/insights/report/generate", 10, 60),
    ("/api/insights/ask", 10, 60),
    # Deepgram factura por llamada y /api/extract parsea PDFs (CPU): sin límite,
    # una pestaña en loop se traduce directo en gasto y en el worker saturado.
    ("/api/stt", 20, 60),
    ("/api/tts", 20, 60),
    ("/api/extract", 10, 60),
]

# Confiar en X-Forwarded-For SÓLO detrás de un proxy propio. Expuesto directo
# (que es como corre hoy: 443 → uvicorn, sin reverse proxy en el compose),
# cualquiera manda un XFF distinto por request y se saltea el límite de login
# entero — es decir, bruteforce libre contra /api/users/login.
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "0") == "1"

_window: dict[tuple[str, str], list[float]] = defaultdict(list)
_lock = Lock()

# Los buckets se podaban por dentro pero nunca se borraban: una key por IP que no
# vuelve más quedaba en el dict para siempre. Barrido periódico de los vacíos.
_MAX_WINDOW = max(w for _, _, w in LIMITS)
_SWEEP_EVERY = 500
_calls_since_sweep = 0


def _match_limit(path: str) -> tuple[int, int] | None:
    for prefix, max_calls, window in LIMITS:
        if path == prefix or path.startswith(prefix + "/"):
            return max_calls, window
    return None


def reset() -> None:
    """Limpia todos los buckets (para tests)."""
    global _calls_since_sweep
    with _lock:
        _window.clear()
        _calls_since_sweep = 0


def _client_key(request) -> str:
    uid = getattr(request.state, "user_id", None)
    if uid is not None:
        return f"u:{uid}"
    # IP: x-forwarded-for sólo si declaramos que hay un proxy de confianza
    # adelante (TRUST_PROXY_HEADERS=1); si no, el header lo controla el cliente.
    if TRUST_PROXY_HEADERS:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return f"ip:{xff.split(',')[0].strip()}"
    return f"ip:{request.client.host if request.client else 'unknown'}"


def _sweep(now: float) -> None:
    """Borra buckets sin actividad reciente. Llamar con el lock tomado."""
    cutoff = now - _MAX_WINDOW
    stale = [k for k, v in _window.items() if not v or v[-1] < cutoff]
    for k in stale:
        del _window[k]
    if stale:
        logger.debug("rate limit: %d buckets liberados", len(stale))


def is_rate_limited(path: str, key: str, max_calls: int, window: int) -> bool:
    """True si la llamada excede el límite (y debe bloquearse)."""
    global _calls_since_sweep
    now = time.monotonic()
    bucket_key = (path, key)
    with _lock:
        _calls_since_sweep += 1
        if _calls_since_sweep >= _SWEEP_EVERY:
            _calls_since_sweep = 0
            _sweep(now)
        bucket = _window[bucket_key]
        # poda de entradas fuera de ventana
        cutoff = now - window
        while bucket and bucket[0] < cutoff:
            bucket.pop(0)
        if len(bucket) >= max_calls:
            return True
        bucket.append(now)
        return False


async def rate_limit_middleware(request, call_next):
    """Aplica rate limiting a los paths en LIMITS. 429 si excede."""
    path = request.url.path
    limit = _match_limit(path)
    if limit is not None:
        max_calls, window = limit
        key = _client_key(request)
        if is_rate_limited(path, key, max_calls, window):
            from fastapi.responses import JSONResponse
            logger.warning("rate limit exceeded path=%s key=%s max=%d/%ds", path, key, max_calls, window)
            return JSONResponse(
                status_code=429,
                content={"detail": f"Demasiadas solicitudes. Límite: {max_calls} por {window}s."},
                headers={"Retry-After": str(window)},
            )
    return await call_next(request)
