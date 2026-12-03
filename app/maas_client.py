"""
Client for Huawei Cloud MaaS using OpenAI-compatible API format.

MaaS exposes an endpoint compatible with the OpenAI chat completions API:
  POST {MAAS_BASE_URL}/chat/completions
  Authorization: Bearer {MAAS_API_KEY}

This client uses httpx directly to keep dependencies minimal.
For production, consider using the openai SDK with a custom base_url.
"""

import json
import logging
import os

import httpx

logger = logging.getLogger(__name__)

MAAS_BASE_URL = os.getenv("MAAS_BASE_URL", "").rstrip("/")
MAAS_API_KEY = os.getenv("MAAS_API_KEY", "")
MAAS_DEFAULT_MODEL = os.getenv("MAAS_DEFAULT_MODEL", "deepseek-v4.1-flash-1017")


def _check_config():
    if not MAAS_BASE_URL or not MAAS_API_KEY:
        raise ValueError(
            "MaaS no configurado. Definí MAAS_BASE_URL y MAAS_API_KEY en .env"
        )
    # SSRF/hardening: en prod exigir HTTPS para no mandar el API key (y los
    # prompts del usuario) en claro. Env-gated para no romper dev local (http).
    if os.getenv("MAAS_REQUIRE_HTTPS", "0") == "1" and not MAAS_BASE_URL.startswith("https://"):
        raise ValueError(
            f"MAAS_BASE_URL debe ser https:// en prod (MAAS_REQUIRE_HTTPS=1). Got: {MAAS_BASE_URL}"
        )


async def chat_completion(
    messages: list[dict],
    model: str | None = None,
    temperature: float = 0.7,
) -> str:
    """
    Send a chat completion request to MaaS.

    Args:
        messages: List of {"role": "...", "content": "..."} dicts.
        model: Model name override. Falls back to MAAS_DEFAULT_MODEL.
        temperature: Sampling temperature.

    Returns:
        The assistant's reply text.

    Raises:
        ValueError: If MaaS is not configured.
        httpx.HTTPStatusError: If the API returns a non-2xx status.
    """
    msg, usage = await chat_completion_message(messages, model=model, temperature=temperature)
    # Algunos modelos (p. ej. reasoning) devuelven content: null y ponen el texto
    # en reasoning_content; toleramos ambos para no romper el pipeline.
    answer = msg.get("content") or msg.get("reasoning_content") or ""
    if not isinstance(answer, str):
        answer = str(answer)
    used_model = model or MAAS_DEFAULT_MODEL
    tokens = usage.get("total_tokens", "?") if usage else "?"
    logger.info("MaaS response model=%s length=%d tokens=%s", used_model, len(answer), tokens)
    return answer


async def chat_completion_message(
    messages: list[dict],
    model: str | None = None,
    temperature: float = 0.7,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
) -> tuple[dict, dict]:
    """Igual que `chat_completion` pero devuelve el mensaje COMPLETO y el uso.

    Hace falta para function calling: `chat_completion` devuelve sólo el texto y
    ahí se pierden los `tool_calls`, que son justamente lo que el agente necesita
    para decidir. Devuelve `(message, usage)`; `usage` alimenta el presupuesto
    del loop y, más adelante, las métricas de costo por conversación.

    `tools`: definiciones estilo OpenAI. `tool_choice`: "auto" | "none" | dict.
    """
    _check_config()

    url = f"{MAAS_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {MAAS_API_KEY}",
        "Content-Type": "application/json",
    }
    payload: dict = {
        "model": model or MAAS_DEFAULT_MODEL,
        "messages": messages,
        "temperature": temperature,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"

    logger.info(
        "MaaS request to %s model=%s messages=%d tools=%d",
        url, payload["model"], len(messages), len(tools or []),
    )

    # Retry para errores transitorios (429 rate limit, 502/503 gateway). Sin
    # esto, un 502 momentáneo de MaaS le muestra al usuario "Error al consultar
    # el modelo" y pierde el turno. El self-heal ya tenía retry para 429; acá
    # se cubre el camino principal del chat.
    _RETRY_STATUS = {429, 502, 503}
    _MAX_RETRIES = 3

    from . import tracing
    with tracing.span("llm.chat_completion", model=payload["model"],
                      messages=len(messages), tools=len(tools or [])):
        async with httpx.AsyncClient(timeout=480.0) as client:
            for intento in range(_MAX_RETRIES):
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    resp.raise_for_status()
                    data = resp.json()
                    break
                except (httpx.HTTPStatusError, httpx.ConnectError,
                        httpx.RemoteProtocolError) as e:
                    # Los cortes de conexión (reset, connect refused, respuesta
                    # a medias) son tan transitorios como un 502; un
                    # ReadTimeout no: 480s esperando es que el modelo no viene.
                    es_status = isinstance(e, httpx.HTTPStatusError)
                    transitorio = (e.response.status_code in _RETRY_STATUS
                                   if es_status else True)
                    if transitorio and intento < _MAX_RETRIES - 1:
                        delay = 2.0 * (2 ** intento)  # 2s, 4s, 8s
                        logger.warning(
                            "MaaS %s (intento %d), reintentando en %.1fs",
                            e.response.status_code if es_status else type(e).__name__,
                            intento + 1, delay,
                        )
                        import asyncio as _aio
                        await _aio.sleep(delay)
                        continue
                    raise

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"MaaS devolvió choices vacío: {str(data)[:300]}")
    return choices[0].get("message", {}) or {}, data.get("usage") or {}


async def chat_completion_stream(
    messages: list[dict],
    model: str | None = None,
    temperature: float = 0.7,
):
    """Streaming variant of chat_completion. Yields token deltas (str).

    Uses the OpenAI-compatible SSE stream (stream=True). Some reasoning
    models emit content via reasoning_content; we yield whichever is present.
    """
    _check_config()
    url = f"{MAAS_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {MAAS_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model or MAAS_DEFAULT_MODEL,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    logger.info("MaaS stream request model=%s messages=%d", payload["model"], len(messages))
    # Fallback de reasoning_content: si el modelo pone toda su respuesta en
    # reasoning_content y nunca emite content, el stream sale vacío. Acumulamos
    # reasoning_content y, si no hubo content, lo cedemos al final.
    _reasoning_buf: list[str] = []
    _got_content = False
    async with httpx.AsyncClient(timeout=480.0) as client:
        async with client.stream("POST", url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta", {}) or {}
                # glm-5.2 (y modelos con thinking) emiten el razonamiento interno
                # en `reasoning_content` y la respuesta final en `content`. Si
                # cedemos reasoning_content, el CoT del modelo se filtra al chat
                # del usuario. Streamamos SOLO `content`; si un modelo pusiera
                # toda su respuesta en reasoning_content (content null), lo
                # tomamos recién al final como fallback (ver abajo).
                token = delta.get("content") or ""
                if token and isinstance(token, str):
                    _got_content = True
                    yield token
                rc = delta.get("reasoning_content") or ""
                if rc and isinstance(rc, str):
                    _reasoning_buf.append(rc)
            # Fallback: si el stream terminó sin nunca emitir content, ceder
            # el reasoning_content acumulado para que el chat no quede vacío.
            if not _got_content and _reasoning_buf:
                yield "".join(_reasoning_buf)
