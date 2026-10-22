"""Tests del módulo de Landing Zone.

Lo que se cuida acá es el armado del árbol y el encadenado del alta de acceso:
son las dos cosas que el API no da servidas y donde un error se ve tarde (un
organigrama al que le falta media organización, o un permission set creado que
nadie sabe que quedó colgado).
"""
import json

import pytest

from app import credentials, landing_zone, landing_zone_service

# --- El árbol ---------------------------------------------------------------


def _ou(ou_id, nombre, padre, tipo="CUSTOM"):
    return {
        "organizational_unit_id": ou_id,
        "organizational_unit_name": nombre,
        "organizational_unit_type": tipo,
        "organizational_unit_status": "AVAILABLE",
        "parent_organizational_unit_id": padre,
    }


def test_el_arbol_anida_por_parent_id():
    """La lista de OUs viene plana; si no se anida por parent_id el organigrama
    sale como una lista y deja de ser un organigrama."""
    arbol = landing_zone_service._armar_arbol(
        [
            _ou("root", "Root", None, "ROOT"),
            _ou("work", "Workloads", "root"),
            _ou("prod", "Production", "work"),
        ],
        {},
    )
    assert arbol["id"] == "root"
    work = arbol["children"][0]
    assert work["id"] == "work"
    assert [h["id"] for h in work["children"]] == ["prod"]


def test_una_ou_huerfana_se_cuelga_de_la_raiz_y_no_desaparece():
    """Si el padre no vino —paginación cortada, permiso faltante— la OU tiene
    que seguir viéndose. Perderla en silencio es peor que mostrarla fuera de
    lugar: nadie audita lo que no sabe que existe."""
    arbol = landing_zone_service._armar_arbol(
        [_ou("root", "Root", None, "ROOT"), _ou("x", "Huérfana", "no-existe")],
        {},
    )
    assert [h["id"] for h in arbol["children"]] == ["x"]


def test_el_arbol_no_cicla_si_una_ou_es_su_propio_padre():
    """Un parent_id que apunta a sí mismo colgaría el recorrido recursivo."""
    arbol = landing_zone_service._armar_arbol(
        [_ou("root", "Root", None, "ROOT"), _ou("x", "X", "x")], {}
    )
    total_ous, _ = landing_zone_service._contar(arbol)
    assert total_ous == 2


def test_un_ciclo_de_dos_ous_no_cuelga_el_armado():
    """A es padre de B y B de A: colgar cada una de la otra arma `children`
    circulares y `_contar` se va en recursión infinita. El request quedaba
    colgado, que es peor que un árbol mal dibujado."""
    arbol = landing_zone_service._armar_arbol(
        [
            _ou("root", "Root", None, "ROOT"),
            _ou("a", "A", "b"),
            _ou("b", "B", "a"),
        ],
        {},
    )
    total_ous, _ = landing_zone_service._contar(arbol)
    assert total_ous == 3
    assert sorted(h["id"] for h in arbol["children"]) == ["a", "b"]


def test_el_core_se_ordena_antes_que_las_ou_custom():
    """Core (Log Archive y Security) es lo que RGC crea solo y lo que se mira
    primero en una auditoría; que quede mezclado alfabéticamente lo esconde."""
    arbol = landing_zone_service._armar_arbol(
        [
            _ou("root", "Root", None, "ROOT"),
            _ou("a", "AAA", "root"),
            _ou("core", "Core", "root", "CORE"),
        ],
        {},
    )
    assert [h["name"] for h in arbol["children"]] == ["Core", "AAA"]


def test_las_cuentas_se_cuentan_en_todo_el_arbol():
    arbol = landing_zone_service._armar_arbol(
        [_ou("root", "Root", None, "ROOT"), _ou("work", "Workloads", "root")],
        {
            "root": [{"account_id": "a1"}],
            "work": [{"account_id": "a2"}, {"account_id": "a3"}],
        },
    )
    ous, cuentas = landing_zone_service._contar(arbol)
    assert (ous, cuentas) == (2, 3)


# --- El modo demo -----------------------------------------------------------


def test_el_fixture_de_demo_arma_un_arbol_valido():
    """El fixture copia la forma del API real. Si se desincroniza, el
    organigrama de demo se rompe y nadie se entera hasta abrir la pantalla."""
    org = landing_zone_service.organigrama("la-south-2", demo=True)
    assert org["source"] == "demo"
    assert org["root"]["type"] == "ROOT"
    assert org["totals"]["ous"] >= 5
    assert org["totals"]["accounts"] >= 5
    assert org["identity_center"]["identity_store_id"]


def test_sin_landing_zone_cae_a_demo_pero_lo_dice(monkeypatch):
    """Caer a demo está bien; hacerlo pasar por dato real no. La respuesta
    tiene que marcar `source` y explicar por qué."""
    def explota(*a, **kw):
        raise landing_zone.SinAccesoAOrganizacion("No landing zone environment")

    monkeypatch.setattr(landing_zone_service, "listar_ous", explota)
    org = landing_zone_service.organigrama("la-south-2")
    assert org["source"] == "demo"
    assert any("demo data" in w for w in org["warnings"])


def test_una_ou_que_no_lista_cuentas_no_tumba_el_organigrama(monkeypatch):
    """Antes esto propagaba y dejaba la pantalla en blanco por una sola OU."""
    monkeypatch.setattr(landing_zone_service, "listar_ous",
                        lambda r: [_ou("root", "Root", None, "ROOT")])
    monkeypatch.setattr(landing_zone_service, "identity_center", lambda r: {})

    def explota(region, ou_id):
        raise landing_zone.LandingZoneError("403")

    monkeypatch.setattr(landing_zone_service, "listar_cuentas", explota)
    org = landing_zone_service.organigrama("la-south-2")
    assert org["source"] == "live"
    assert org["root"]["id"] == "root"
    assert any("Could not list accounts" in w for w in org["warnings"])


# --- El alta de acceso ------------------------------------------------------


def test_el_alta_encadena_permission_set_politicas_y_asignacion(monkeypatch):
    """Un permission set sin políticas no autoriza nada y sin asignación no se
    puede usar: los tres pasos o ninguno."""
    llamadas = []
    monkeypatch.setattr(landing_zone_service, "crear_permission_set",
                        lambda *a, **k: (llamadas.append("ps"),
                                         {"permission_set": {"permission_set_id": "ps-1"}})[1])
    monkeypatch.setattr(landing_zone_service, "agregar_politica_sistema",
                        lambda *a: (llamadas.append("pol"), {})[1])
    monkeypatch.setattr(landing_zone_service, "crear_asignacion",
                        lambda *a: (llamadas.append("asig"), {})[1])

    out = landing_zone_service.alta_de_acceso(
        "ins-1", "ReadOnly", ["p1", "p2"], "acc-1", "user-1"
    )
    assert out["ok"] is True
    assert llamadas == ["ps", "pol", "pol", "asig"]


def test_si_la_asignacion_falla_el_alta_dice_que_el_permission_set_quedo_creado(
    monkeypatch,
):
    """Sin esto el usuario reintenta, choca con un permission set homónimo que
    ya existe y no entiende por qué."""
    monkeypatch.setattr(landing_zone_service, "crear_permission_set",
                        lambda *a, **k: {"permission_set_id": "ps-9"})
    monkeypatch.setattr(landing_zone_service, "agregar_politica_sistema",
                        lambda *a: {})

    def explota(*a):
        raise landing_zone.LandingZoneError("409")

    monkeypatch.setattr(landing_zone_service, "crear_asignacion", explota)

    out = landing_zone_service.alta_de_acceso(
        "ins-1", "ReadOnly", ["p1"], "acc-1", "user-1"
    )
    assert out["ok"] is False
    assert out["permission_set_id"] == "ps-9"
    assert out["steps"][-1] == {"step": "create_assignment", "ok": False,
                                "error": "409"}


def test_si_no_vuelve_permission_set_id_el_alta_corta_antes_de_asignar(monkeypatch):
    """Seguir con un ID vacío arma una asignación contra `None` y el error sale
    tres llamadas más tarde, lejos de la causa."""
    monkeypatch.setattr(landing_zone_service, "crear_permission_set",
                        lambda *a, **k: {})
    llamo = []
    monkeypatch.setattr(landing_zone_service, "crear_asignacion",
                        lambda *a: llamo.append(1))

    out = landing_zone_service.alta_de_acceso("ins-1", "X", [], "acc", "usr")
    assert out["ok"] is False
    assert llamo == []


# --- La firma ---------------------------------------------------------------


def test_la_firma_usa_el_path_canonico_con_barra_final():
    """Huawei exige barra final en el URI canónico. Sin eso la firma no valida
    y todo devuelve 401, que es indistinguible de un AK/SK mal cargado."""
    a = landing_zone._firmar("AK", "SK", "GET", "h.example.com", "/v1/x")
    b = landing_zone._firmar("AK", "SK", "GET", "h.example.com", "/v1/x/")
    # Misma firma con y sin barra: el canónico las normaliza a la misma.
    assert a["Authorization"].split("Signature=")[0] == \
        b["Authorization"].split("Signature=")[0]


def test_la_firma_incluye_content_type_cuando_hay_body():
    """Si se manda Content-Type pero no se firma, Huawei rechaza el POST."""
    h = landing_zone._firmar("AK", "SK", "POST", "h.example.com", "/v1/x",
                             body=b'{"a":1}', content_type="application/json")
    assert "content-type" in h["Authorization"]
    assert h["Content-Type"] == "application/json"


# --- El mapeo de errores ----------------------------------------------------


class _Respuesta:
    """Lo mínimo de httpx.Response que mira `_pedir`."""

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        self.content = self.text.encode()

    def json(self):
        return self._payload


@pytest.mark.parametrize("code", ["RGC.1209", "Organizations.1015", "IIC.1223"])
def test_los_tres_servicios_dicen_lo_mismo_de_una_cuenta_sin_organizacion(
    monkeypatch, code
):
    """RGC, Organizations e Identity Center reportan el mismo hecho con códigos
    distintos. Si no se unifican, la UI muestra tres errores para un solo
    problema y ninguno de los tres se cae a demo.

    Este es el único guardián del mapeo: la API real no se puede probar desde
    una cuenta miembro, que es la que hay.
    """
    credentials.set_credentials("AK", "SK")
    monkeypatch.setattr(
        landing_zone.httpx, "request",
        lambda *a, **k: _Respuesta(404, {"error_code": code, "error_msg": "nope"}),
    )
    with pytest.raises(landing_zone.SinAccesoAOrganizacion):
        landing_zone._pedir("h.example.com", "GET", "/v1/x")


def test_un_error_que_no_es_de_organizacion_no_se_disfraza_de_demo(monkeypatch):
    """Si cualquier 4xx cayera en `SinAccesoAOrganizacion`, un AK/SK vencido o un
    nombre repetido mostrarían el organigrama de demo como si fuera real."""
    credentials.set_credentials("AK", "SK")
    monkeypatch.setattr(
        landing_zone.httpx, "request",
        lambda *a, **k: _Respuesta(
            403, {"error_code": "APIGW.0301", "error_msg": "incorrect IAM"}
        ),
    )
    with pytest.raises(landing_zone.LandingZoneError) as e:
        landing_zone._pedir("h.example.com", "GET", "/v1/x")
    assert not isinstance(e.value, landing_zone.SinAccesoAOrganizacion)


def test_sin_credenciales_no_sale_ninguna_llamada(monkeypatch):
    """Firmar con creds vacías mandaría un request que vuelve 401 y se lee como
    un problema del API en vez de una cuenta sin conectar."""
    monkeypatch.setattr(landing_zone.credentials, "resolve_creds", lambda: None)
    salio = []
    monkeypatch.setattr(landing_zone.httpx, "request",
                        lambda *a, **k: salio.append(1))
    with pytest.raises(landing_zone.LandingZoneError):
        landing_zone._pedir("h.example.com", "GET", "/v1/x")
    assert salio == []
