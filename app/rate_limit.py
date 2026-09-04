"""Rate limiting ligero (sliding window en memoria) vía middleware.

Evita decorar cada ruta con slowapi (que exigiría `request: Request` en todas las
signatures). En su lugar, un middleware aplica límites por path-prefix usando como
key el user_id (si autenticado) o la IP del cliente.

Límites configurados en `LIMITS`. Storage en memoria (dict). Para prod, cambiar a
Redis (mismo interface: incr + ttl). `RATELIMIT_STORAGE_URI` se respeta solo si
empieza con `redis://` (futuro); por ahora memory.

No es un limit exacto al milisegundo (suficiente para anti-abuso de login/chat/tf).
"""
import os
import time
import logging
from collections import defaultdict
from threading import Lock

logger = logging.getLogger(__name__)

# (path_prefix, max_calls, window_sec). Se evalúa en orden; primero que matchea.
LIMITS = [
    ("/api/users/login", 5, 60),       # 5/min  anti-bruteforce
    ("/api/users/register", 5, 60),    # 5/min
    ("/api/chat/stream", 20, 60),      # 20/min
    ("/api/chat-voice", 20, 60),       # 20/min
    ("/api/chat", 20, 60),             # 20/min
    ("/api/tf/pipeline", 10, 60),      # 10/min
    ("/api/tf/run", 10, 60),           # 10/min
    ("/api/tf/write", 10, 60),         # 10/min
    ("/api/insights/report/generate", 10, 60),
    ("/api/insights/ask", 10, 60),
]

_window: dict[tuple[str, str], list[float]] = defaultdict(list)
_lock = Lock()


def _match_limit(path: str) -> tuple[int, int] | None:
    for prefix, max_calls, window in LIMITS:
        if path == prefix or path.startswith(prefix + "/"):
            return max_calls, window
    return None


def reset() -> None:
    """Limpia todos los buckets (para tests)."""
    with _lock:
        _window.clear()


def _client_key(request) -> str:
    uid = getattr(request.state, "user_id", None)
    if uid is not None:
        return f"u:{uid}"
    # IP: x-forwarded-for (detrás de proxy) o client host
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return f"ip:{xff.split(',')[0].strip()}"
    return f"ip:{request.client.host if request.client else 'unknown'}"


def is_rate_limited(path: str, key: str, max_calls: int, window: int) -> bool:
    """True si la llamada excede el límite (y debe bloquearse)."""
    now = time.monotonic()
    bucket_key = (path, key)
    with _lock:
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
