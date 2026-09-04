"""Limpieza de work dirs de Terraform.

`clean_work_dir` existía pero no la llamaba nadie: cada conversación dejaba su
work dir con el provider descargado adentro (cientos de MB) para siempre.
Mientras TF_WORK_DIR apuntaba a /tmp el restart del contenedor lo tapaba; sobre
el volumen persistente que hace falta para no perder el state, el disco se llena.
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

from app import terraform_executor as tf


def _work_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(tf, "TF_WORK_DIR", tmp_path)
    return tmp_path


def _crear(dir_padre: Path, nombre: str, edad_dias: float) -> Path:
    d = dir_padre / nombre
    d.mkdir(parents=True)
    (d / "main.tf").write_text("# x")
    viejo = time.time() - edad_dias * 86400
    os.utime(d / "main.tf", (viejo, viejo))
    os.utime(d, (viejo, viejo))
    return d


def test_borra_los_viejos_y_deja_los_recientes(monkeypatch, tmp_path):
    base = _work_dir(monkeypatch, tmp_path)
    viejo = _crear(base, "1", edad_dias=30)
    reciente = _crear(base, "2", edad_dias=1)

    borrados = tf.prune_work_dirs(ttl_days=7)

    assert borrados == ["1"]
    assert not viejo.exists()
    assert reciente.exists()


def test_no_toca_el_cache_de_plugins(monkeypatch, tmp_path):
    """El cache compartido vive en el mismo directorio y no es una conversación."""
    base = _work_dir(monkeypatch, tmp_path)
    cache = _crear(base, ".plugin-cache", edad_dias=90)
    _crear(base, "5", edad_dias=90)

    borrados = tf.prune_work_dirs(ttl_days=7)

    assert borrados == ["5"]
    assert cache.exists(), "borró el cache de providers"


def test_incluye_los_ids_sinteticos_negativos(monkeypatch, tmp_path):
    base = _work_dir(monkeypatch, tmp_path)
    _crear(base, "-40000123", edad_dias=30)
    assert tf.prune_work_dirs(ttl_days=7) == ["-40000123"]


def test_ttl_cero_desactiva_la_limpieza(monkeypatch, tmp_path):
    base = _work_dir(monkeypatch, tmp_path)
    d = _crear(base, "9", edad_dias=365)
    assert tf.prune_work_dirs(ttl_days=0) == []
    assert d.exists()


def test_un_dir_con_actividad_reciente_adentro_sobrevive(monkeypatch, tmp_path):
    """El dir puede tener mtime viejo y archivos nuevos: mira el más reciente."""
    base = _work_dir(monkeypatch, tmp_path)
    d = _crear(base, "3", edad_dias=30)
    (d / "nuevo.tf").write_text("# recién escrito")
    assert tf.prune_work_dirs(ttl_days=7) == []
    assert d.exists()


async def test_el_subprocess_recibe_el_cache_de_plugins(monkeypatch, tmp_path):
    """Sin TF_PLUGIN_CACHE_DIR cada init se baja el provider entero de nuevo."""
    monkeypatch.setattr(tf, "PLUGIN_CACHE_DIR", tmp_path / "cache")
    visto = {}

    class _Proc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_exec(*args, **kwargs):
        visto["env"] = kwargs.get("env", {})
        return _Proc()

    monkeypatch.setattr(tf.asyncio, "create_subprocess_exec", fake_exec)
    await tf.run_terraform("validate", tmp_path)

    assert visto["env"]["TF_PLUGIN_CACHE_DIR"] == str(tmp_path / "cache")
    assert (tmp_path / "cache").is_dir()
