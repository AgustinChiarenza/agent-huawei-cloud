"""El arnés de permisos en el endpoint: qué se ejecuta, qué se propone, qué se corta.

Es el test que importa de la fase 3: la tabla de permisos puede estar perfecta,
pero lo que protege la cuenta es que /api/tf/run la consulte antes de correr
terraform.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_permgate.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest
from fastapi.testclient import TestClient

from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Agent, Conversation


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
def sesion(client):
    tok = client.post("/api/users/register",
                      json={"email": "perm@example.com", "password": "password123"}
                      ).json()["access_token"]
    with SessionLocal() as db:
        agent = db.query(Agent).first()
        conv = Conversation(title="c", agent_id=agent.id, user_id=1)
        db.add(conv)
        db.commit()
        db.refresh(conv)
        conv_id = conv.id
    return {"Authorization": f"Bearer {tok}"}, conv_id


@pytest.fixture
def sin_terraform(monkeypatch):
    """Registra qué comando se habría ejecutado, sin correr terraform."""
    from app.routes import terraform as rutas

    corridos = []

    async def fake(conversation_id, *a, **kw):
        corridos.append(conversation_id)
        from app.terraform_executor import TFResult
        return TFResult(command="x", success=True, stdout="ok", stderr="",
                        returncode=0, working_dir="/tmp")

    for cmd in ("tf_init", "tf_validate", "tf_plan", "tf_apply_with_healing", "tf_destroy"):
        monkeypatch.setattr(rutas.terraform_executor, cmd, fake)
    return corridos


def _modo(client, headers, conv_id, modo):
    r = client.put(f"/api/conversations/{conv_id}/mode", json={"mode": modo}, headers=headers)
    assert r.status_code == 200, r.text


def _run(client, headers, conv_id, comando):
    return client.post("/api/tf/run", json={"conversation_id": conv_id, "command": comando},
                       headers=headers)


def test_el_default_es_plan(client, sesion):
    headers, conv_id = sesion
    r = client.get(f"/api/conversations/{conv_id}/mode", headers=headers)
    assert r.status_code == 200
    assert r.json()["mode"] == "plan", "el default preserva lo que la app ya hacía"


def test_en_modo_plan_se_planifica_sin_pedir_permiso(client, sesion, sin_terraform):
    headers, conv_id = sesion
    assert _run(client, headers, conv_id, "plan").status_code == 200
    assert sin_terraform == [conv_id], "plan tiene que ejecutarse"


def test_en_modo_plan_el_apply_se_propone_en_vez_de_correr(client, sesion, sin_terraform):
    headers, conv_id = sesion
    r = _run(client, headers, conv_id, "apply")
    assert r.status_code == 202, r.text
    detalle = r.json()["detail"]
    assert detalle["error"] == "requiere_aprobacion"
    assert detalle["action_id"]
    assert sin_terraform == [], "no puede haber tocado infra"


def test_el_destroy_tambien_se_propone(client, sesion, sin_terraform):
    """destroy es apply: antes ni siquiera pasaba por guardrails."""
    headers, conv_id = sesion
    r = _run(client, headers, conv_id, "destroy")
    assert r.status_code == 202
    assert sin_terraform == []


def test_en_solo_lectura_no_se_puede_ni_planificar(client, sesion, sin_terraform):
    headers, conv_id = sesion
    _modo(client, headers, conv_id, "solo_lectura")
    r = _run(client, headers, conv_id, "plan")
    assert r.status_code == 403
    assert r.json()["detail"]["error"] == "denegado_por_modo"
    assert sin_terraform == []


def test_en_solo_lectura_el_apply_se_deniega_no_se_propone(client, sesion, sin_terraform):
    """No es "pedí permiso": en este modo no se puede ni aprobando."""
    headers, conv_id = sesion
    _modo(client, headers, conv_id, "solo_lectura")
    r = _run(client, headers, conv_id, "apply")
    assert r.status_code == 403
    assert sin_terraform == []


def test_en_apply_auto_se_ejecuta_directo(client, sesion, sin_terraform):
    headers, conv_id = sesion
    _modo(client, headers, conv_id, "apply_auto")
    assert _run(client, headers, conv_id, "apply").status_code == 200
    assert sin_terraform == [conv_id]


def test_la_propuesta_aparece_en_las_acciones_pendientes(client, sesion, sin_terraform):
    headers, conv_id = sesion
    action_id = _run(client, headers, conv_id, "apply").json()["detail"]["action_id"]

    pendientes = client.get("/api/actions?status=pending", headers=headers).json()["actions"]
    ids = [a["id"] for a in pendientes]
    assert action_id in ids, "tiene que usar el mismo gate que las acciones FinOps"
    propuesta = next(a for a in pendientes if a["id"] == action_id)
    assert propuesta["kind"] == "tf_apply"
    assert propuesta["target_id"] == str(conv_id)


def test_pedir_dos_veces_no_duplica_la_propuesta(client, sesion, sin_terraform):
    headers, conv_id = sesion
    a1 = _run(client, headers, conv_id, "apply").json()["detail"]["action_id"]
    a2 = _run(client, headers, conv_id, "apply").json()["detail"]["action_id"]
    assert a1 == a2


def test_un_modo_invalido_se_rechaza(client, sesion):
    headers, conv_id = sesion
    r = client.put(f"/api/conversations/{conv_id}/mode", json={"mode": "dios"}, headers=headers)
    assert r.status_code == 400
    assert "solo_lectura" in str(r.json()["detail"])


def test_no_se_puede_cambiar_el_modo_de_una_conversacion_ajena(client, sesion):
    headers, conv_id = sesion
    otro = client.post("/api/users/register",
                       json={"email": "otro@example.com", "password": "password123"}
                       ).json()["access_token"]
    r = client.put(f"/api/conversations/{conv_id}/mode", json={"mode": "apply_auto"},
                   headers={"Authorization": f"Bearer {otro}"})
    assert r.status_code == 404


def test_la_conversacion_del_chat_queda_a_nombre_del_usuario(client, sesion, monkeypatch):
    """Regresión: handle_chat_with_terraform llamaba a handle_chat sin user_id.

    La conversación se creaba con user_id NULL, así que no aparecía en
    /api/conversations y todo chequeo de propiedad la rechazaba — el arnés de
    permisos incluido, que fue como se encontró.
    """
    from app import chat_service

    headers, _ = sesion

    async def fake_llm(messages, model=None, temperature=0.7):
        return "listo"

    monkeypatch.setattr(chat_service.maas_client, "chat_completion", fake_llm)

    r = client.post("/api/chat", json={"agent_id": 1, "message": "hola"}, headers=headers)
    assert r.status_code == 200, r.text
    conv_id = r.json()["conversation_id"]
    assert conv_id

    with SessionLocal() as db:
        conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
        assert conv.user_id == 1, "la conversación quedó huérfana"

    # Y el modo se puede leer, que es lo que falla si la conversación no es tuya.
    assert client.get(f"/api/conversations/{conv_id}/mode", headers=headers).status_code == 200


def test_el_chat_sin_agente_no_puede_dar_un_gasto_con_numero(client, sesion, monkeypatch):
    """El mismo invento, por el otro camino: un mensaje que no abre el agente
    va al modelo pelado, que no tiene tools. Si igual contesta un gasto de la
    cuenta con número, el aviso se pega antes de guardar y de mostrar."""
    from app import chat_service

    headers, _ = sesion

    async def fake_llm(messages, model=None, temperature=0.7):
        return "Tu gasto total fue de 2,847.23 USD: ECS 850.00, RDS 620.50."

    monkeypatch.setattr(chat_service.maas_client, "chat_completion", fake_llm)

    r = client.post("/api/chat", json={"agent_id": 1, "message": "hola, todo bien?"}, headers=headers)
    assert r.status_code == 200, r.text
    assert "no se ejecutó ninguna herramienta" in r.json()["answer"]


def test_cada_respuesta_dice_que_herramientas_corrieron(client, sesion, monkeypatch):
    """El chat muestra al pie de cada respuesta de dónde salió: en vivo lo
    trae la respuesta del POST, al recargar lo trae el GET de la conversación
    (reconstruido de la traza). Un turno con agente lista sus tools; uno sin
    agente lista vacío — que es el que hay que poder ver."""
    from app import chat_service, mcp_client
    from app.agent.loop import Paso

    headers, _ = sesion

    async def fake_llm(messages, model=None, temperature=0.7):
        return "63 USD este mes."

    async def fake_call_tool(url, tool_name, arguments, **kw):
        return {"status": "success", "result": {"total": 63.0},
                "_pasos": [Paso("consultar_finops", {}, True, "63", 10)], "_tokens": 5}

    monkeypatch.setattr(chat_service.maas_client, "chat_completion", fake_llm)
    monkeypatch.setattr(mcp_client, "MCP_TERRAFORM_URL", "http://mcp.test")
    monkeypatch.setattr(chat_service.mcp_client, "call_tool", fake_call_tool)

    r = client.post("/api/chat", json={"agent_id": 1, "message": "cuánto gasté?"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["tools"] == ["consultar_finops"]
    conv_id = r.json()["conversation_id"]

    r = client.post("/api/chat", json={"agent_id": 1, "message": "hola, todo bien?",
                                       "conversation_id": conv_id}, headers=headers)
    assert r.json()["tools"] == []

    msgs = client.get(f"/api/conversations/{conv_id}", headers=headers).json()["messages"]
    assert [(m["role"], m["tools"]) for m in msgs] == [
        ("user", []), ("assistant", ["consultar_finops"]), ("user", []), ("assistant", []),
    ]


def test_la_cotizacion_del_chat_sigue_ahi_al_reabrir_la_conversacion(client, sesion, monkeypatch):
    """El botón de descarga del Excel vivía sólo en el evento del stream: al
    salir y volver al chat, la tarjeta desaparecía. La cotización queda
    colgada de la respuesta en la que se hizo, y el GET de la conversación
    la devuelve con la misma forma que el evento en vivo."""
    from app import chat_service, mcp_client
    from app.agent import local_tools
    from app.agent.loop import Paso

    headers, _ = sesion

    async def fake_llm(messages, model=None, temperature=0.7):
        return "Cotizado: 2 ECS."

    async def fake_call_tool(url, tool_name, arguments, **kw):
        # El agente cotiza con la tool local, con el usuario y la conversación
        # del request ya en contexto — igual que en producción.
        r = await local_tools.ejecutar(
            "cotizar_ecs", {"region": "la-south-2", "flavor": "s6.large.2", "qty": 2, "name": "Web"})
        assert r["ok"], r
        return {"status": "success", "result": r["result"],
                "_pasos": [Paso("cotizar_ecs", {}, True, "", 10)], "_tokens": 5}

    monkeypatch.setattr(chat_service.maas_client, "chat_completion", fake_llm)
    monkeypatch.setattr(mcp_client, "MCP_TERRAFORM_URL", "http://mcp.test")
    monkeypatch.setattr(chat_service.mcp_client, "call_tool", fake_call_tool)

    r = client.post("/api/chat", json={"agent_id": 1, "message": "cotizame 2 ECS s6.large.2"},
                    headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["quotes"]) == 1, "la respuesta del POST trae la tarjeta"
    tarjeta = body["quotes"][0]
    assert tarjeta["name"] == "Web" and tarjeta["url"] == f"/api/quote/{tarjeta['quote_id']}/export.xlsx"
    assert tarjeta["totals"] and tarjeta["source"]
    conv_id = body["conversation_id"]

    # Un turno después sin cotizar: la tarjeta no se mueve de respuesta.
    r = client.post("/api/chat", json={"agent_id": 1, "message": "hola, todo bien?",
                                       "conversation_id": conv_id}, headers=headers)
    assert r.json()["quotes"] == []

    msgs = client.get(f"/api/conversations/{conv_id}", headers=headers).json()["messages"]
    assert [(m["role"], len(m["quotes"])) for m in msgs] == [
        ("user", 0), ("assistant", 1), ("user", 0), ("assistant", 0),
    ]
    assert msgs[1]["quotes"][0] == tarjeta, "al recargar se ve exactamente lo mismo que en vivo"

    # Y el Excel de esa tarjeta se baja con el bearer, como el botón lo hace.
    x = client.get(tarjeta["url"], headers=headers)
    assert x.status_code == 200 and x.content[:2] == b"PK"


def test_un_turno_por_stream_sube_la_conversacion_en_la_lista(client, sesion, monkeypatch):
    """El sidebar ordena por `updated_at`, pero el path con stream (el del
    Copilot) guardaba el mensaje sin tocar la conversación: una charla vieja
    con un mensaje nuevo seguía abajo, bajo la fecha de la última vez que se
    usó el path sin stream."""
    from datetime import UTC, datetime, timedelta

    from app import chat_service
    from app.models import Conversation

    headers, conv_id = sesion
    hace_una_semana = datetime.now(UTC) - timedelta(days=7)
    with SessionLocal() as db:
        conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
        conv.updated_at = hace_una_semana
        db.commit()

    async def fake_stream(*a, **kw):
        yield "Hola."

    monkeypatch.setattr(chat_service.maas_client, "chat_completion_stream", fake_stream)

    with client.stream("POST", "/api/chat/stream", headers=headers,
                       json={"agent_id": 1, "message": "hola, todo bien?",
                             "conversation_id": conv_id}) as r:
        assert r.status_code == 200
        cuerpo = "".join(r.iter_text())
    assert '"type": "done"' in cuerpo, cuerpo

    with SessionLocal() as db:
        conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
        assert conv.updated_at.replace(tzinfo=None) > hace_una_semana.replace(tzinfo=None) + timedelta(days=6)
