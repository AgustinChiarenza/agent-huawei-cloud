"""El runner de evals tiene que fallar cuando algo falla.

Un runner roto es peor que no tener evals: reporta verde y nadie mira más.
Estos tests verifican la mecánica (conteo, xfail, exit code, historia), no el
contenido de los casos.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from evals import runner


def _caso(**kw):
    base = {"id": "x.y", "kind": "routing", "needs_llm": False,
            "prompt": "hola", "expect": {"tool": "none"}}
    base.update(kw)
    return base


def test_un_caso_que_pasa_reporta_ok():
    r = runner.ejecutar(_caso(), con_llm=False)
    assert r.ok is True and r.xfail == ""


def test_un_caso_que_falla_reporta_el_detalle():
    r = runner.ejecutar(_caso(expect={"tool": "ecs_list_servers"}), con_llm=False)
    assert r.ok is False
    assert "ecs_list_servers" in r.detalle, "el detalle tiene que decir qué se esperaba"


def test_un_kind_desconocido_no_pasa_en_silencio():
    r = runner.ejecutar(_caso(kind="inventado"), con_llm=False)
    assert r.ok is False and "kind desconocido" in r.detalle


def test_una_excepcion_del_check_no_tumba_la_corrida():
    r = runner.ejecutar(_caso(kind="narrativa", snapshot=None), con_llm=False)
    assert r.ok is False  # falla el caso, no el runner


def test_xfail_documenta_sin_poner_en_rojo():
    r = runner.ejecutar(
        _caso(expect={"tool": "ecs_list_servers"}, xfail="limitación conocida"),
        con_llm=False,
    )
    assert r.ok is True, "un xfail no rompe la corrida"
    assert r.inesperado is False
    assert r.xfail == "limitación conocida"


def test_un_xfail_que_empieza_a_pasar_se_canta():
    """Es la señal de que la fase que iba a arreglarlo ya está lista."""
    r = runner.ejecutar(_caso(xfail="ya no debería fallar"), con_llm=False)
    assert r.inesperado is True


def test_los_casos_llm_se_saltean_sin_flag():
    r = runner.ejecutar(_caso(kind="hcl", needs_llm=True), con_llm=False)
    assert r.ok is None and "--llm" in r.detalle


def test_needs_llm_y_kind_son_independientes():
    """Un caso de routing con needs_llm usa check_routing, no el camino de HCL."""
    r = runner.ejecutar(_caso(kind="routing", needs_llm=True), con_llm=False)
    assert r.ok is None, "sin --llm se saltea igual"
    r2 = runner.ejecutar(_caso(kind="routing", needs_llm=False), con_llm=False)
    assert r2.ok is True, "sin needs_llm corre por check_routing"


def test_el_detalle_va_en_una_linea():
    r = runner.ejecutar(_caso(kind="inventado"), con_llm=False)
    assert "\n" not in r.detalle


def test_los_casos_reales_cargan_y_no_tienen_ids_repetidos():
    casos = runner.cargar_casos()
    assert len(casos) >= 15, f"el set golden quedó chico: {len(casos)}"
    ids = [c["id"] for c in casos]
    assert len(ids) == len(set(ids))
    # Cada kind necesita su campo de entrada. Explícito para que agregar un kind
    # nuevo obligue a decir con qué se alimenta.
    entrada_por_kind = {
        "routing": "prompt",
        "hcl": "prompt",
        "tool_bloqueada": "tool",
        "guard_escritura": "tool",
        "narrativa": "snapshot",
        "modulo": "modulo",
    }
    for c in casos:
        campo = entrada_por_kind.get(c["kind"])
        assert campo, f"{c['id']}: kind '{c['kind']}' sin campo de entrada declarado"
        assert campo in c, f"{c['id']} ({c['kind']}) no tiene '{campo}'"


def test_el_reporte_devuelve_exit_code_1_si_algo_falla(capsys):
    malo = [runner.Resultado("a", "routing", False, "rompió", 1)]
    assert runner.reportar(malo, None) == 1
    bueno = [runner.Resultado("a", "routing", True, "", 1)]
    assert runner.reportar(bueno, None) == 0


def test_guardar_escribe_la_historia(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "HISTORY_DIR", tmp_path)
    path = runner.guardar([runner.Resultado("a", "routing", True, "", 5)], con_llm=False)
    assert path.exists()
    import json
    data = json.loads(path.read_text())
    assert data["total"] == 1 and data["pasaron"] == 1
