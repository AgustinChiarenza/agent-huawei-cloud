"""Tests de lo que hace falta para que una instalación nueva funcione sola.

Todo lo de acá se rompió de la misma forma: un archivo que estaba en la máquina
de desarrollo y no en el repo. No falla al arrancar —los containers levantan
igual—, falla después y en silencio: el cotizador devuelve "sin precio en
catálogo" y los dashboards quedan vacíos. Nada de eso aparece en un log.

El escenario que cubren es "cliente clona el repo y hace `make setup && make
up`", que es lo único que debería hacer falta además de cargar la AK/SK.
"""
import os
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

CATALOGO = ROOT / "data/bss_catalog/bss_catalog.db"
COMPOSE = (ROOT / "docker-compose.yml").read_text()
PROMYML = (ROOT / "prometheus/prometheus.yml").read_text()
MAKEFILE = (ROOT / "Makefile").read_text()


def test_el_catalogo_de_precios_viaja_en_el_repo():
    """Sin el catálogo el cotizador cae de 9469 precios a los 45 hardcodeados
    de `_KNOWN_PRICES` y cotiza mal sin dar error: devuelve "sin precio en
    catálogo" para casi todo. Es el fallo más caro de los tres porque parece
    que el producto funciona."""
    assert CATALOGO.exists(), f"falta el catálogo en {CATALOGO.relative_to(ROOT)}"

    con = sqlite3.connect(f"file:{CATALOGO}?mode=ro", uri=True)
    try:
        precios = con.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        flavors = con.execute("SELECT COUNT(*) FROM flavors").fetchone()[0]
    finally:
        con.close()

    # Umbrales bajos a propósito: lo que se chequea es que el catálogo esté
    # poblado, no cuánto creció. Un re-scrape no debería romper el test.
    assert precios > 5000, f"el catálogo tiene sólo {precios} precios"
    assert flavors > 5000, f"el catálogo tiene sólo {flavors} flavors"


def test_git_no_ignora_el_catalogo():
    """`*.db` está en .gitignore por buenos motivos —la base de la app no se
    versiona— y se llevaba puesto al catálogo de paso. La excepción tiene que
    seguir ahí: sin ella el archivo existe local y nunca llega al clone."""
    gitignore = (ROOT / ".gitignore").read_text()

    assert "!data/bss_catalog/bss_catalog.db" in gitignore


def test_el_catalogo_se_siembra_solo_en_el_primer_arranque():
    """No hay código de seeding: el truco es que `data/bss_catalog` sea a la vez
    el destino del `COPY data/` del Dockerfile y el mountpoint del volumen, que
    es lo que hace que Docker copie el contenido de la imagen al volumen vacío.
    Si alguien mueve cualquiera de los dos, el mecanismo desaparece sin ruido."""
    dockerfile = (ROOT / "Dockerfile").read_text()

    assert "COPY data/ data/" in dockerfile
    assert "bsscatalog:/app/data/bss_catalog" in COMPOSE


def test_el_token_de_scrape_sale_del_env_y_no_de_un_archivo_del_host():
    """Era un bind mount a ./prometheus/scrape_token, que está gitignoreado. En
    una clonada limpia el archivo no existe y Docker crea un DIRECTORIO en su
    lugar: Prometheus no puede leerlo, no autentica, y los dashboards quedan
    vacíos sin un error visible en ningún lado."""
    # Sin los comentarios: el compose explica ahí por qué el bind mount ya no
    # está, y nombrarlo para contar eso es correcto. Lo que no puede volver es
    # un montaje real.
    montajes = [ln for ln in COMPOSE.splitlines() if not ln.strip().startswith("#")]

    assert not any("./prometheus/scrape_token" in ln for ln in montajes), \
        "volvió el bind mount del token al host"
    assert "promtoken:/etc/prometheus/token" in COMPOSE
    assert "credentials_file: /etc/prometheus/token/scrape_token" in PROMYML


def test_prometheus_espera_a_que_el_token_exista():
    """El servicio que escribe el token corre y termina. Sin la dependencia,
    Prometheus puede arrancar antes y quedarse con el archivo ausente: después
    reintenta el scrape pero nunca relee el credentials_file."""
    assert "prom-token:" in COMPOSE
    assert "condition: service_completed_successfully" in COMPOSE


def test_el_compose_falla_fuerte_si_falta_el_token():
    """Un token vacío no da error: Prometheus manda `Bearer ` y la app contesta
    401 para siempre. Es preferible que no levante y diga por qué, que es lo que
    ya hace GRAFANA_ADMIN_PASSWORD."""
    assert re.search(r"\$\{PROM_SCRAPE_TOKEN:\?", COMPOSE), \
        "PROM_SCRAPE_TOKEN tiene que ser obligatorio en el compose"


def test_el_timeout_de_scrape_cubre_el_fanout():
    """El default de Prometheus son 10s y el fan-out a CES tarda ~20s, así que
    el target vivía en "context deadline exceeded". El timeout además no puede
    pasar al intervalo, o Prometheus rechaza la config al arrancar."""
    m = re.search(r"scrape_timeout:\s*(\d+)s", PROMYML)
    assert m, "falta scrape_timeout en el job del exporter"

    timeout = int(m.group(1))
    assert timeout > 20, f"scrape_timeout de {timeout}s no cubre el fan-out de ~20s"
    assert timeout <= 30, f"scrape_timeout de {timeout}s pasa el scrape_interval"


def test_el_cache_del_exporter_dura_mas_que_el_intervalo():
    """Un TTL igual al scrape_interval no sirve de cache: el scrape siguiente
    cae justo en el borde y siempre encuentra la entrada vencida, así que cada
    scrape dispara el fan-out completo."""
    from app.obs_prometheus import _CACHE_TTL

    intervalo = int(re.search(r"scrape_interval:\s*(\d+)s", PROMYML).group(1))

    assert intervalo < _CACHE_TTL, \
        f"TTL {_CACHE_TTL}s no supera el intervalo de {intervalo}s"


def test_el_exporter_no_hace_dos_fanouts_a_la_vez():
    """`_cache_lock` sólo protege el dict y se suelta antes del fan-out, así que
    no alcanza: dos scrapes concurrentes con el cache vencido salían los dos a
    CES. Son 20s cada uno y hay dos jobs pegándole al mismo endpoint."""
    from app import obs_prometheus

    assert hasattr(obs_prometheus, "_refresh_lock")


def test_make_setup_genera_los_cinco_secretos():
    """Si falta uno, el stack no levanta o levanta inseguro. Son justamente los
    que nadie quiere elegir a mano."""
    for clave in ("JWT_SECRET", "HWC_CRED_MASTER_KEY", "POSTGRES_PASSWORD",
                  "GRAFANA_ADMIN_PASSWORD", "PROM_SCRAPE_TOKEN"):
        assert clave in MAKEFILE, f"make setup no genera {clave}"


def test_make_setup_no_pisa_un_env_existente():
    """Regenerar HWC_CRED_MASTER_KEY deja las credenciales ya guardadas
    imposibles de desencriptar. Un `make setup` de más no puede costar eso."""
    assert "Ya existe .env" in MAKEFILE


def test_ningun_target_del_make_usa_el_compose_de_prod():
    """`docker-compose.prod.yml` rompe postgres. `down` y `logs` lo usaban, así
    que no operaban sobre el stack que levanta `up`: `make logs` no mostraba
    nada y `make down` no bajaba nada."""
    reglas = [ln for ln in MAKEFILE.splitlines()
              if ln.startswith("\t") and "docker compose" in ln]
    malas = [ln.strip() for ln in reglas if "docker-compose.prod.yml" in ln]

    assert malas == [], f"targets que usan el compose roto: {malas}"


def test_el_env_example_cubre_todo_lo_que_el_compose_exige():
    """Una variable obligatoria en el compose que no esté en el example deja al
    cliente con un error de interpolación y sin pista de qué poner."""
    ejemplo = (ROOT / ".env.example").read_text()
    exigidas = set(re.findall(r"\$\{([A-Z_]+):\?", COMPOSE))
    faltan = [v for v in exigidas if not re.search(rf"^{v}=", ejemplo, re.M)]

    assert faltan == [], f"obligatorias en el compose y ausentes del example: {faltan}"
