"""Fixtures compartidas para los tests de Huawei IaC Studio."""
import sys
from pathlib import Path

# Hace importable el paquete `app` desde la raíz del repo.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import os

import pytest

# Los tests corren con secretos de juguete a propósito: la validación de arranque
# (app/config_check.py) rechazaría un JWT_SECRET corto o de ejemplo. conftest se
# importa antes que cualquier módulo de test, así que alcanza con setearlo acá.
os.environ.setdefault("HWC_ALLOW_INSECURE_SECRETS", "1")

# La suite SIEMPRE corre contra un SQLite propio. Los módulos de test hacen
# `os.environ.setdefault("DATABASE_URL", sqlite)` y `Base.metadata.drop_all()`
# en su teardown: si DATABASE_URL ya venía seteada (shell con el .env del
# stack, o pytest corrido adentro del container), el setdefault no hace nada
# y el drop_all borra las tablas de la base VIVA. Pasó el 2026-09-11 16:31
# -0300: usuarios, credenciales, conversaciones y cotizaciones perdidos.
# conftest se importa antes que cualquier módulo de test, así que pisar acá
# gana; y `_no_es_sqlite` corta si igual llegara a apuntar a otra cosa.
_DB_TESTS = Path(os.environ.get("PYTEST_DB_DIR", "/tmp")) / "hwc_tests_conftest.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_TESTS}"

# El .env de la raíz está pensado para los containers (app/main.py lo carga con
# load_dotenv). Un `MCP_HUAWEI_URL=http://hwc-ops-mcp:8080` no resuelve en el
# host, y peor: como cada módulo lee el env al importarse, el resultado dependía
# del orden de import y la suite pasaba o fallaba según qué test corriera primero.
# Los tests que necesitan estos valores los monkeypatchean explícitamente.
for _var in ("MCP_HUAWEI_URL", "MCP_TERRAFORM_URL", "MCP_HUAWEI_PER_REQUEST_CREDS",
             "MCP_HUAWEI_ACCOUNT_AK", "TF_WORK_DIR"):
    os.environ.pop(_var, None)

# El registro público se abre a la fuerza: varios tests crean un segundo usuario
# para verificar que una cotización ajena da 404 y no 403. `main.py` lee
# ALLOW_PUBLIC_REGISTRATION una sola vez al importarse, así que con el .env del
# deploy en 0 esos tests recibían 403 y fallaban con un KeyError oscuro
# ('access_token' no estaba en la respuesta). Qué política de registro tenga el
# deploy no puede decidir si la suite pasa; el test que quiera probar el gate lo
# monkeypatchea.
os.environ["ALLOW_PUBLIC_REGISTRATION"] = "1"

from app import credentials, database

if not database.DATABASE_URL.startswith("sqlite"):
    raise SystemExit(
        f"tests contra una base que no es SQLite ({database.DATABASE_URL.split('@')[-1]}): "
        "el teardown hace drop_all. Abortado."
    )


@pytest.fixture(autouse=True)
def logged_in():
    """Cada test arranca con una sesión AK/SK válida (la-mock-region)."""
    credentials.set_credentials("HPUATEST1234", "secret-test-key", "la-south-2")
    yield
    credentials.clear()


@pytest.fixture(autouse=True)
def sin_catalogo_local(tmp_path, monkeypatch):
    """`data/bss_catalog/bss_catalog.db` es el snapshot real de precios que baja
    el scraper. Si existe, `rate_on_demand` ratea desde ahí (`catalog_db`) antes
    de llamar a BSS, y los tests de BSS/catálogo pasaban o fallaban según si ese
    archivo estaba en la máquina. Por defecto la suite corre sin catálogo local;
    el test que lo necesite monkeypatchea `_DEFAULT_DB` con el suyo."""
    import app.bss_catalog as bc

    monkeypatch.setattr(bc, "_DEFAULT_DB", tmp_path / "sin_catalogo.db")


@pytest.fixture(autouse=True)
def sin_cache_de_recursos():
    """El cache de `list_resources` vive en el módulo y su key lleva la huella
    de la cuenta — que acá es SIEMPRE la misma, porque la pone `logged_in`.

    Desde que el cache guarda también las llamadas filtradas (antes sólo
    cacheaba `types is None`), un test se comía el resultado del anterior y su
    lister no llegaba a correr. Apareció como flake, no como falla: el TTL es
    de 20s y la suite tarda ~30s, así que pegaba o no según cuán rápido hubiera
    corrido esa vez. Un cache de módulo que sobrevive al test es siempre esto.
    """
    from app import observability_service as obs

    def _limpiar():
        obs._list_resources_cache.clear()
        obs._list_resources_locks.clear()

    _limpiar()
    yield
    _limpiar()


@pytest.fixture(autouse=True)
def sin_pool_de_sesiones_mcp():
    """El pool de sesiones MCP vive en el módulo y su key lleva la huella de
    cuenta, la misma en toda la suite: una sesión (con un cliente falso) que
    dejó un test la agarraría el siguiente. Se vacía sin cerrar: los clientes
    de test son dobles y no hay event loop entre tests para un aclose."""
    from app import mcp_client

    mcp_client._pool.clear()
    mcp_client._pool_lock = None
    yield
    mcp_client._pool.clear()
    mcp_client._pool_lock = None


@pytest.fixture(autouse=True)
def sin_cache_de_ratings():
    """Mismo problema que arriba pero con el caché de ratings de BSS de
    `quote_pricing`: la huella de cuenta es la misma en toda la suite, así que
    un test que rateó `s6.large.2` a 0.10/h le dejaría ese precio al siguiente
    y su cliente falso nunca llegaría a ser llamado."""
    from app import quote_pricing

    quote_pricing.clear_rating_cache()
    yield
    quote_pricing.clear_rating_cache()


@pytest.fixture(autouse=True)
def sin_descubrir_regiones_por_red(monkeypatch):
    """El descubrimiento de regiones (RMS → IAM) sale a internet con las
    credenciales de juguete de `logged_in`: cada test de inventario hacía un
    HTTPS real a Huawei que terminaba en 401 (APIGW.0301) y, sin red, en
    timeout. Acá se corta antes: la única región es la del login. Los tests
    de multi-región pisan `regiones_de_la_cuenta` con la suya."""
    from app import obs_client

    def _sin_red(creds):
        raise RuntimeError("descubrimiento de regiones deshabilitado en tests")

    monkeypatch.setattr(obs_client, "_regiones_por_rms", _sin_red)
    monkeypatch.setattr(obs_client, "_regiones_por_iam", _sin_red)


@pytest.fixture(autouse=True)
def sin_prewarm_de_bss(monkeypatch):
    """`POST /api/auth/login` lanza un thread que pre-calienta el cache de BSS
    con las credenciales recién guardadas. En tests esas credenciales son de
    juguete y el thread salía a internet igual: 12 ciclos × IAM real → 401
    (APIGW.0301), y como es daemon nadie lo espera: seguía vivo cuando el
    intérprete ya cerraba y llenaba el final de la corrida con tracebacks
    ("cannot schedule new futures after interpreter shutdown"). Acá el prewarm
    no hace nada; su lógica se testea llamándolo directo, no vía login."""
    from app import observability_service as obs

    monkeypatch.setattr(obs, "prewarm_bss_cache", lambda months=12: None)
