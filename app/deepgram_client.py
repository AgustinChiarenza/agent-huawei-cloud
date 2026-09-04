"""Deepgram STT and TTS client using httpx."""

import logging
import os

import httpx

logger = logging.getLogger(__name__)

DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY", "")
DEEPGRAM_STT_URL = "https://api.deepgram.com/v1/listen"
DEEPGRAM_TTS_URL = "https://api.deepgram.com/v1/speak"

STT_MODEL = os.getenv("DEEPGRAM_STT_MODEL", "nova-2")
TTS_MODEL = os.getenv("DEEPGRAM_TTS_MODEL", "aura-2-antonia-es")


def _check_config():
    if not DEEPGRAM_API_KEY:
        raise ValueError("DEEPGRAM_API_KEY no configurado. Definilo en .env")


async def transcribe(audio_bytes: bytes, mimetype: str = "audio/webm") -> str:
    """Send audio to Deepgram STT and return transcript text."""
    _check_config()

    headers = {
        "Authorization": f"Token {DEEPGRAM_API_KEY}",
    }
    params = {
        "model": STT_MODEL,
        "language": "es",
        "smart_format": "true",
        "punctuate": "true",
    }

    logger.info("Deepgram STT: mimetype=%s size=%d model=%s", mimetype, len(audio_bytes), STT_MODEL)

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            DEEPGRAM_STT_URL,
            headers=headers,
            params=params,
            content=audio_bytes,
        )
        resp.raise_for_status()
        data = resp.json()

    # Extract transcript from response
    try:
        transcript = data["results"]["channels"][0]["alternatives"][0]["transcript"]
    except (KeyError, IndexError):
        logger.warning("Unexpected Deepgram STT response: %s", data)
        transcript = ""

    logger.info("Deepgram STT transcript length=%d", len(transcript))
    return transcript


async def synthesize(text: str) -> bytes:
    """Send text to Deepgram TTS and return audio bytes (mp3)."""
    _check_config()

    headers = {
        "Authorization": f"Token {DEEPGRAM_API_KEY}",
        "Content-Type": "application/json",
    }
    params = {
        "model": TTS_MODEL,
    }
    payload = {
        "text": text,
    }

    logger.info("Deepgram TTS: text_length=%d model=%s", len(text), TTS_MODEL)

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            DEEPGRAM_TTS_URL,
            headers=headers,
            params=params,
            json=payload,
        )
        resp.raise_for_status()

    logger.info("Deepgram TTS audio size=%d", len(resp.content))
    return resp.content
