"""Parche de credenciales por request del MCP hwc-ops (mcp-bss/).

La imagen base (`mcp-server-hwc-ops`) es de terceros y no se puede correr acá,
pero sí se puede verificar la parte que escribimos nosotros: el reemplazo de
`_get_credentials` y su comportamiento. Se arma un doble del paquete
`mcp_server_hwc_ops` con la misma forma que usa mcp-bss/bss_tools.py
(`from .server import mcp, _get_credentials`).
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = ROOT / "mcp-bss" / "per_request_creds.py"


def _cargar_modulo(monkeypatch, *, require: bool, headers: dict | None):
    """Carga per_request_creds.py con un paquete mcp_server_hwc_ops falso."""
    monkeypatch.setenv("HWC_REQUIRE_PER_REQUEST_CREDS", "1" if require else "0")
    monkeypatch.setenv("HUAWEI_ACCESS_KEY", "AK-DEL-CONTENEDOR")
    monkeypatch.setenv("HUAWEI_SECRET_KEY", "SK-DEL-CONTENEDOR")

    # Doble de la imagen base: server con _get_credentials leyendo el entorno,
    # y un módulo de tools que se quedó con la referencia vieja al importarla.
    paquete = types.ModuleType("mcp_server_hwc_ops")
    paquete.__path__ = []
    server = types.ModuleType("mcp_server_hwc_ops.server")

    def _get_credentials():
        import os
        return os.environ["HUAWEI_ACCESS_KEY"], os.environ["HUAWEI_SECRET_KEY"]

    server._get_credentials = _get_credentials
    tools = types.ModuleType("mcp_server_hwc_ops.tools")
    tools._get_credentials = _get_credentials  # `from .server import _get_credentials`
    paquete.server = server
    monkeypatch.setitem(sys.modules, "mcp_server_hwc_ops", paquete)
    monkeypatch.setitem(sys.modules, "mcp_server_hwc_ops.server", server)
    monkeypatch.setitem(sys.modules, "mcp_server_hwc_ops.tools", tools)

    # Doble de FastMCP: los headers del request en curso.
    fastmcp = types.ModuleType("fastmcp")
    fastmcp_server = types.ModuleType("fastmcp.server")
    deps = types.ModuleType("fastmcp.server.dependencies")
    deps.get_http_headers = lambda: headers
    monkeypatch.setitem(sys.modules, "fastmcp", fastmcp)
    monkeypatch.setitem(sys.modules, "fastmcp.server", fastmcp_server)
    monkeypatch.setitem(sys.modules, "fastmcp.server.dependencies", deps)

    spec = importlib.util.spec_from_file_location("per_request_creds_test", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, server, tools


_HEADERS_A = {"X-Huawei-Access-Key": "AK-USUARIO-A", "x-huawei-secret-key": "SK-A",
              "X-Huawei-Region": "la-south-2"}


def test_usa_las_creds_del_request(monkeypatch):
    mod, server, _ = _cargar_modulo(monkeypatch, require=False, headers=_HEADERS_A)
    mod.install()
    assert server._get_credentials() == ("AK-USUARIO-A", "SK-A")
    assert mod.request_region() == "la-south-2"


def test_reemplaza_las_referencias_ya_importadas(monkeypatch):
    """bss_tools hace `from .server import _get_credentials`: si sólo parcheáramos
    el módulo server, ese alias seguiría apuntando al original."""
    mod, _, tools = _cargar_modulo(monkeypatch, require=False, headers=_HEADERS_A)
    mod.install()
    assert tools._get_credentials() == ("AK-USUARIO-A", "SK-A")


def test_sin_headers_cae_a_las_del_entorno(monkeypatch):
    mod, server, _ = _cargar_modulo(monkeypatch, require=False, headers={})
    mod.install()
    assert server._get_credentials() == ("AK-DEL-CONTENEDOR", "SK-DEL-CONTENEDOR")


def test_en_modo_estricto_falla_en_vez_de_usar_otra_cuenta(monkeypatch):
    """Lo importante: si no llegan creds, cortar — nunca responder con la cuenta
    del operador haciéndola pasar por la del usuario."""
    mod, server, _ = _cargar_modulo(monkeypatch, require=True, headers={})
    mod.install()
    with pytest.raises(mod.MissingRequestCredentials):
        server._get_credentials()


def test_sin_soporte_de_headers_en_fastmcp_no_explota(monkeypatch):
    """FastMCP viejo sin get_http_headers → degradar, no romper."""
    mod, server, _ = _cargar_modulo(monkeypatch, require=False, headers=None)
    monkeypatch.delitem(sys.modules, "fastmcp.server.dependencies")
    monkeypatch.setitem(sys.modules, "fastmcp.server.dependencies", types.ModuleType("x"))
    mod.install()
    assert server._get_credentials() == ("AK-DEL-CONTENEDOR", "SK-DEL-CONTENEDOR")


def test_la_huella_de_cuenta_separa_tenants(monkeypatch):
    """Las keys de cache del MCP la usan: si dos cuentas colisionaran, la
    factura de una se le serviría a la otra."""
    mod_a, _, _ = _cargar_modulo(monkeypatch, require=False, headers=_HEADERS_A)
    huella_a = mod_a.account_fingerprint()

    mod_b, _, _ = _cargar_modulo(
        monkeypatch, require=False,
        headers={"x-huawei-access-key": "AK-USUARIO-B", "x-huawei-secret-key": "SK-B"},
    )
    huella_b = mod_b.account_fingerprint()

    assert huella_a != huella_b
    assert "AK-USUARIO-A" not in huella_a  # no reversible
    assert len(huella_a) == 16


def test_install_es_idempotente(monkeypatch):
    mod, server, _ = _cargar_modulo(monkeypatch, require=False, headers=_HEADERS_A)
    mod.install()
    primera = server._get_credentials
    mod.install()
    assert server._get_credentials is primera
