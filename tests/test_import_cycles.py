"""Cada módulo de `app` tiene que poder importarse primero.

Había dos ciclos (observability_service ↔ obs_billing/obs_signals e
insights_service ↔ insights_detectors) que resolvían sólo si la cadena de
imports arrancaba por el módulo "facade". Importar cualquier otro primero
—un test, un script, un módulo nuevo— reventaba con el ImportError críptico
"cannot import name X from partially initialized module".

El test corre en un subproceso y limpia `sys.modules` entre módulo y módulo,
que es la única forma de reproducir "este import es el primero".
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_SCRIPT = """
import sys

MODULES = %r
fallos = []
for name in MODULES:
    for mod in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[mod]
    try:
        __import__(name)
    except Exception as e:
        fallos.append(f"{name}: {type(e).__name__}: {e}")
print("|".join(fallos))
"""


def _modulos_de_app() -> list[str]:
    return sorted(
        f"app.{p.stem}"
        for p in (ROOT / "app").glob("*.py")
        if p.stem != "__init__"
    )


def test_todos_los_modulos_importan_primero(tmp_path):
    modules = _modulos_de_app()
    assert len(modules) > 20, modules  # sanity: encontró el paquete

    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(ROOT),
        "JWT_SECRET": "test-jwt-secret-1234567890abcdef",
        "HWC_CRED_MASTER_KEY": "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=",
        "INSIGHTS_ENABLED": "0",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'imports.db'}",
    }
    out = subprocess.run(
        [sys.executable, "-c", _SCRIPT % (modules,)],
        capture_output=True, text=True, env=env, timeout=180,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    fallos = [f for f in out.stdout.strip().split("|") if f]
    assert not fallos, "módulos que no se pueden importar primero:\n" + "\n".join(fallos)
