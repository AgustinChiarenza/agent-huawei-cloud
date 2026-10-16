"""Endpoints del cotizador: cotizar, guardar, listar, exportar.

Corre contra SQLite y sin credenciales de Huawei — o sea por el camino del
catálogo, que es justamente el que tiene que seguir funcionando cuando el
usuario todavía no conectó una cuenta. Cotizar es lo único de la app que no
exige credenciales: pedirlas para ver un precio de lista sería una barrera sin
motivo, y este archivo lo fija como contrato.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_quote_api_test.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app.database import Base, engine
from app.main import app


@pytest.fixture(autouse=True)
def fresh_db():
    from app import rate_limit
    rate_limit.reset()
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth(client):
    tok = client.post("/api/users/register",
                      json={"email": "quote@example.com", "password": "password123"}
                      ).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def _body(**kw):
    base = {"region": "la-south-2", "flavor": "s6.large.2",
            "system_disk": {"type": "GPSSD", "size_gb": 40}, "name": "Test"}
    base.update(kw)
    return base


# --- Auth ------------------------------------------------------------------


def test_cotizar_exige_estar_logueado(client):
    assert client.post("/api/quote", json=_body()).status_code == 401


def test_cotizar_no_exige_credenciales_de_huawei(client, auth):
    """Sin cuenta conectada se cotiza igual, con el catálogo, y se avisa."""
    r = client.post("/api/quote", json=_body(), headers=auth)
    assert r.status_code == 200
    data = r.json()
    assert data["source"] == "catalog"
    assert any("offline catalog" in w for w in data["warnings"])


# --- Cotizar ---------------------------------------------------------------


def test_sin_eip_no_devuelve_linea_de_eip(client, auth):
    lines = client.post("/api/quote", json=_body(), headers=auth).json()["lines"]
    assert not [ln for ln in lines if ln["kind"] == "eip"]


def test_con_eip_devuelve_las_dos_lineas(client, auth):
    """La IP y su ancho de banda son productos distintos para Huawei."""
    lines = client.post("/api/quote", json=_body(eip_mbps=10),
                        headers=auth).json()["lines"]
    ip = [ln for ln in lines if ln["kind"] == "eip"]
    bw = [ln for ln in lines if ln["kind"] == "eip_bw"]
    assert len(ip) == 1 and ip[0]["size"] is None
    assert len(bw) == 1 and bw[0]["size"] == 10


def test_se_puede_pedir_por_vcpu_y_ram_en_vez_de_flavor(client, auth, monkeypatch):
    """El que cotiza piensa en "2 vCPU y 4 GB", no en "s6.large.2"."""
    from app import flavor_resolver as fr

    def falso_resolve(region, vcpus, ram_gb, os_type="linux", **kw):
        elegido = fr.Candidato(fr.FlavorSpec("s6.large.2", 2, 4.0, "normal"), 0.054, "USD")
        burst = fr.Candidato(fr.FlavorSpec("t7.large.2", 2, 4.0, "entry"), 0.0096, "USD")
        return fr.Resolucion(elegido=elegido, alternativas=[], descartados=[burst])

    monkeypatch.setattr("app.routes.quote.flavor_resolver.resolve", falso_resolve)
    r = client.post("/api/quote", json=_body(flavor="", vcpus=2, ram_gb=4), headers=auth)
    assert r.status_code == 200
    data = r.json()
    assert data["flavor_choice"]["chosen"]["flavor"] == "s6.large.2"
    assert [d["flavor"] for d in data["flavor_choice"]["rejected"]] == ["t7.large.2"]
    ecs = [ln for ln in data["lines"] if ln["kind"] == "ecs"]
    assert ecs and ecs[0]["spec"].startswith("s6.large.2")


def test_lo_que_decidio_el_resolver_queda_en_la_cotizacion_guardada(client, auth, monkeypatch):
    """Se pidieron 2 vCPU / 3 GB y no existe: el resolver cede a 4 GB y lo
    dice en sus notas. Eso llegaba sólo a `flavor_choice` de la respuesta; el
    snapshot guardado —y por lo tanto el Excel que se manda— salía mudo."""
    from app import flavor_resolver as fr

    def falso_resolve(region, vcpus, ram_gb, os_type="linux", **kw):
        elegido = fr.Candidato(fr.FlavorSpec("s6.large.2", 2, 4.0, "normal"), 0.054, "USD")
        return fr.Resolucion(elegido=elegido, exacto=False, notas=[
            "No exact match for 2 vCPU / 3 GB in la-south-2; quoted the smallest "
            "general-computing one that covers it.",
            "asked 2 vCPU / 3 GB — quoted 2 vCPU / 4 GB",
        ])

    monkeypatch.setattr("app.routes.quote.flavor_resolver.resolve", falso_resolve)
    r = client.post("/api/quote?save=true", json=_body(flavor="", vcpus=2, ram_gb=3), headers=auth)
    assert r.status_code == 200
    data = r.json()
    assert any("No exact match" in w for w in data["warnings"])
    ecs = next(ln for ln in data["lines"] if ln["kind"] == "ecs")
    assert "asked 2 vCPU / 3 GB" in ecs["note"]
    # Y en el snapshot, que es lo que exporta el Excel.
    guardada = client.get(f"/api/quote/{data['id']}", headers=auth).json()
    ecs_g = next(ln for ln in guardada["lines"] if ln["kind"] == "ecs")
    assert "asked 2 vCPU / 3 GB" in ecs_g["note"]


def test_pedir_por_specs_sin_credenciales_es_400_y_lo_explica(client, auth):
    """Los specs salen de la API de ECS: sin cuenta no hay de dónde sacarlos.

    Es 400 y no 500 porque el pedido es válido; lo que falta es la cuenta, y el
    mensaje tiene que decir la salida (dar el flavor a mano). Se limpian las
    creds que pone el conftest: acá el caso ES no tener cuenta conectada.
    """
    from app import credentials
    credentials.clear()
    r = client.post("/api/quote", json=_body(flavor="", vcpus=2, ram_gb=4), headers=auth)
    assert r.status_code == 400
    assert "credentials" in r.json()["detail"]


def test_sin_flavor_ni_specs_es_400(client, auth):
    r = client.post("/api/quote", json=_body(flavor=""), headers=auth)
    assert r.status_code == 400


def test_el_disco_de_sistema_sin_tipo_cae_en_proposito_general(client, auth):
    """Vacío ya no es "sin elegir": el backend resuelve a GPSSD y sigue."""
    r = client.post("/api/quote", json=_body(system_disk={"type": "", "size_gb": 40}),
                    headers=auth)
    assert r.status_code == 200
    evs = [ln for ln in r.json()["lines"] if ln["kind"] == "evs"]
    assert evs and evs[0]["spec"] == "GPSSD"


def test_tipo_de_disco_invalido_es_400_no_500(client, auth):
    r = client.post("/api/quote", json=_body(system_disk={"type": "NVME", "size_gb": 40}),
                    headers=auth)
    assert r.status_code == 400
    assert "unknown disk type" in r.json()["detail"]


def test_meta_lista_las_opciones_validas(client, auth):
    m = client.get("/api/quote/meta", headers=auth).json()
    codes = {v["code"] for v in m["volume_types"]}
    assert {"SSD", "GPSSD", "SAS"} <= codes
    # spot entró con el modo de spot: el chat y el cotizador lo ofrecen, así que
    # meta lo tiene que listar o la UI no lo muestra en el combo.
    assert {v["code"] for v in m["billing_modes"]} == {"on_demand", "prepaid",
                                                       "reserved", "spot"}


# --- Persistencia ----------------------------------------------------------


def test_guardar_y_recuperar(client, auth):
    qid = client.post("/api/quote?save=true", json=_body(name="Mi cotización"),
                      headers=auth).json()["id"]
    got = client.get(f"/api/quote/{qid}", headers=auth).json()
    assert got["name"] == "Mi cotización"
    assert got["region"] == "la-south-2"
    # El pedido se guarda para poder recotizar más adelante.
    assert got["request"]["flavor"] == "s6.large.2"
    # Y el resultado, para poder exportar lo que se coteó entonces.
    assert got["lines"]


def test_cotizar_sin_save_no_persiste(client, auth):
    client.post("/api/quote", json=_body(), headers=auth)
    assert client.get("/api/quote", headers=auth).json()["items"] == []


def test_listar_devuelve_lo_guardado(client, auth):
    client.post("/api/quote?save=true", json=_body(name="A"), headers=auth)
    client.post("/api/quote?save=true", json=_body(name="B"), headers=auth)
    items = client.get("/api/quote", headers=auth).json()["items"]
    assert {i["name"] for i in items} == {"A", "B"}


def test_una_cotizacion_ajena_es_404(client, auth):
    qid = client.post("/api/quote?save=true", json=_body(), headers=auth).json()["id"]
    otro = client.post("/api/users/register",
                       json={"email": "otro@example.com", "password": "password123"}
                       ).json()["access_token"]
    r = client.get(f"/api/quote/{qid}", headers={"Authorization": f"Bearer {otro}"})
    assert r.status_code == 404      # 404 y no 403: no confirma que exista


def test_borrar(client, auth):
    qid = client.post("/api/quote?save=true", json=_body(), headers=auth).json()["id"]
    assert client.delete(f"/api/quote/{qid}", headers=auth).status_code == 200
    assert client.get(f"/api/quote/{qid}", headers=auth).status_code == 404


# --- Export ----------------------------------------------------------------

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_export_de_una_guardada(client, auth):
    qid = client.post("/api/quote?save=true", json=_body(name="Export test"),
                      headers=auth).json()["id"]
    r = client.get(f"/api/quote/{qid}/export.xlsx", headers=auth)
    assert r.status_code == 200
    assert r.headers["content-type"] == _XLSX
    assert r.content[:2] == b"PK"          # un xlsx es un zip
    assert "Export test.xlsx" in r.headers["content-disposition"]


def test_export_ad_hoc_sin_guardar(client, auth):
    r = client.post("/api/quote/export.xlsx", json=_body(name="Ad hoc"), headers=auth)
    assert r.status_code == 200 and r.content[:2] == b"PK"


def test_el_nombre_del_archivo_se_sanea(client, auth):
    """El nombre lo escribe el usuario y viaja en un header: comillas y saltos
    permitirían inyectar directivas en Content-Disposition."""
    qid = client.post("/api/quote?save=true",
                      json=_body(name='ma"lo\r\nX-Injected: 1'), headers=auth).json()["id"]
    cd = client.get(f"/api/quote/{qid}/export.xlsx", headers=auth).headers["content-disposition"]
    # Lo que importa no es que desaparezca el texto, sino que no queden los
    # caracteres que cortan un header: comillas y CR/LF. Sin ellos, lo que
    # sobrevive es sólo un nombre de archivo feo.
    assert '"' not in cd.split("filename=")[1][1:-1]
    assert "\r" not in cd and "\n" not in cd


def test_export_de_una_ajena_es_404(client, auth):
    qid = client.post("/api/quote?save=true", json=_body(), headers=auth).json()["id"]
    otro = client.post("/api/users/register",
                       json={"email": "otro2@example.com", "password": "password123"}
                       ).json()["access_token"]
    r = client.get(f"/api/quote/{qid}/export.xlsx",
                   headers={"Authorization": f"Bearer {otro}"})
    assert r.status_code == 404
