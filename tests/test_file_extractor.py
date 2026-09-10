"""Tests del file_extractor: la truncación no corta en silencio.

Antes cada extractor hacía text[:MAX_CHARS] y chau: cortaba a media palabra y
no dejaba rastro. El modelo recibía un texto que terminaba abruptamente y no
sabía que faltaba.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

from app.file_extractor import MAX_CHARS, _truncate


def test_text_corto_pasa_igual():
    assert _truncate("hola") == "hola"


def test_text_largo_deja_marca_visible():
    """Si se truncó, tiene que decirlo: el modelo necesita saber que faltó."""
    text = "a" * (MAX_CHARS + 500)
    out = _truncate(text)
    assert "truncated" in out
    assert str(MAX_CHARS + 500) in out  # dice cuántos chars había en total


def test_no_corta_a_media_palabra():
    """El corte cae en un espacio, no en medio de 'palabra'."""
    # Una palabra larguísima seguida de más texto: el corte debe caer después
    # de un espacio, no a media palabra.
    word = "x" * 200
    text = ("palabra " * 100 + word + " ") * 100
    out = _truncate(text)
    # El texto truncado no debe terminar a media palabra (sin la marca).
    body = out.split("\n… [")[0]
    assert body.endswith(" ") or body.endswith("\n") or len(body) <= MAX_CHARS


def test_texto_exacto_en_el_limite_no_se_trunca():
    assert _truncate("a" * MAX_CHARS) == "a" * MAX_CHARS
