"""El timeout de terraform tiene que MATAR el proceso, no sólo dejar de esperarlo.

Antes, al vencer `TF_TIMEOUT` sólo se cancelaba el `communicate()`: el proceso
seguía vivo creando o destruyendo infra real con el lock del state tomado,
mientras la app ya había respondido "timed out".
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

from app import terraform_executor as tf


def test_apply_y_destroy_tienen_timeout_propio():
    """120s alcanzan para un plan, no para un apply sobre infra real."""
    assert tf._timeout_for("plan") == tf.TF_TIMEOUT
    assert tf._timeout_for("init") == tf.TF_TIMEOUT
    assert tf._timeout_for("apply") == tf.TF_APPLY_TIMEOUT
    assert tf._timeout_for("destroy") == tf.TF_APPLY_TIMEOUT
    assert tf.TF_APPLY_TIMEOUT > tf.TF_TIMEOUT


async def test_terminate_mata_el_proceso():
    proc = await asyncio.create_subprocess_exec(
        "sleep", "60",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    assert proc.returncode is None  # vivo
    await tf._terminate(proc, grace=5)
    assert proc.returncode is not None, "el proceso quedó vivo después del timeout"


async def test_terminate_es_idempotente_con_proceso_muerto():
    proc = await asyncio.create_subprocess_exec(
        "true", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    await proc.wait()
    await tf._terminate(proc)  # no debe lanzar


async def test_terminate_tolera_none():
    await tf._terminate(None)


async def test_run_terraform_mata_el_proceso_al_vencer_el_timeout(monkeypatch, tmp_path):
    """Simulamos un terraform que no termina nunca y verificamos que quede muerto."""
    started = {}

    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(*args, **kwargs):
        proc = await real_exec("sleep", "60", **{k: v for k, v in kwargs.items() if k != "cwd"})
        started["proc"] = proc
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(tf, "TF_TIMEOUT", 1)

    result = await tf.run_terraform("validate", tmp_path)

    assert result.success is False
    assert "timeout" in result.stderr.lower()
    assert started["proc"].returncode is not None, "el proceso siguió vivo tras el timeout"
