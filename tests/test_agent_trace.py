"""Traza unificada: el turno de chat y la corrida en background son lo mismo.

Antes se registraban distinto —uno escribía ToolLog, el otro AgentRun— así que
no había forma de responder "qué hizo el agente en esta conversación" sin cruzar
tablas a mano. Y el turno no guardaba ni pasos ni tokens del loop.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_trace.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest

from app import metrics
from app.agent import runs
from app.agent.loop import Paso
from app.database import Base, SessionLocal, engine
from app.models import AgentRun


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def _pasos():
    return [Paso("bss_total_cost", {}, True, "412 USD", 1800),
            Paso("ecs_list_servers", {}, False, "timeout", 4200)]


def test_el_turno_de_chat_queda_como_corrida():
    run_id = runs.registrar_turno(1, 7, "cuánto gasté?", _pasos(), 3400, "Gastaste 412 USD.")
    assert run_id

    with SessionLocal() as db:
        r = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        d = runs.como_dict(r)

    assert d["status"] == "done"
    assert d["conversation_id"] == 7
    assert d["tokens"] == 3400
    assert [p["tool"] for p in d["steps"]] == ["bss_total_cost", "ecs_list_servers"]
    assert d["steps"][1]["ok"] is False
    assert d["result"] == "Gastaste 412 USD."


def test_un_turno_sin_herramientas_no_deja_corrida():
    """Una charla suelta no es una corrida: no hubo nada que trazar."""
    assert runs.registrar_turno(1, 7, "hola", [], 0, "hola!") is None
    with SessionLocal() as db:
        assert db.query(AgentRun).count() == 0


def test_la_traza_no_puede_tumbar_el_turno(monkeypatch):
    """Si la base falla al escribir la traza, el usuario igual recibe respuesta."""
    def rota():
        raise RuntimeError("la base se cayó")

    monkeypatch.setattr(runs, "SessionLocal", rota)
    assert runs.registrar_turno(1, 7, "x", _pasos(), 10, "y") is None


def _valor(nombre, **labels):
    return metrics.REGISTRY.get_sample_value(nombre, labels) or 0.0


def test_emite_las_metricas_del_agente():
    # Los tokens se cuentan por modelo. Buscar la serie sin el label devuelve
    # None (no hay muestra sin labels), que acá se lee como 0 y el assert falla
    # aunque la métrica esté bien. Un turno sin modelo declarado cae en
    # "unknown", igual que en el panel de Grafana, que agrupa `by (model)`.
    antes_runs = _valor("agent_runs_total", status="done")
    antes_tok = _valor("agent_tokens_total", model="unknown")
    antes_ok = _valor("agent_steps_total", tool="bss_total_cost", ok="true")
    antes_err = _valor("agent_steps_total", tool="ecs_list_servers", ok="false")

    runs.registrar_turno(1, 7, "cuánto gasté?", _pasos(), 3400, "ok")

    assert _valor("agent_runs_total", status="done") == antes_runs + 1
    assert _valor("agent_tokens_total", model="unknown") == antes_tok + 3400
    assert _valor("agent_steps_total", tool="bss_total_cost", ok="true") == antes_ok + 1
    assert _valor("agent_steps_total", tool="ecs_list_servers", ok="false") == antes_err + 1


def test_mide_la_duracion_de_cada_herramienta():
    antes = _valor("agent_step_duration_seconds_count", tool="bss_total_cost")
    runs.registrar_turno(1, 7, "x", _pasos(), 10, "y")
    assert _valor("agent_step_duration_seconds_count", tool="bss_total_cost") == antes + 1
    # 1800ms → el bucket de 2s tiene que contarlo
    assert _valor("agent_step_duration_seconds_bucket", tool="bss_total_cost", le="2.0") >= 1


def test_las_series_del_agente_salen_en_el_endpoint():
    runs.registrar_turno(1, 7, "x", _pasos(), 10, "y")
    texto = metrics.render_metrics().decode()
    for serie in ("agent_runs_total", "agent_steps_total", "agent_tokens_total",
                  "agent_step_duration_seconds"):
        assert serie in texto, f"falta {serie} en /api/metrics"


def test_las_corridas_de_un_usuario_no_son_de_otro():
    runs.registrar_turno(1, 7, "de uno", _pasos(), 10, "x")
    runs.registrar_turno(2, 8, "de otro", _pasos(), 10, "y")
    with SessionLocal() as db:
        mias = db.query(AgentRun).filter(AgentRun.user_id == 1).all()
    assert [r.goal for r in mias] == ["de uno"]


def test_al_recargar_cada_respuesta_sabe_que_herramientas_corrieron():
    """El chat muestra al pie de cada respuesta de dónde salió. En vivo lo
    trae el evento `done`; al recargar la conversación se reconstruye de la
    traza, cruzando por el mensaje del usuario (no por timestamp). El mismo
    pedido mandado dos veces consume una corrida por respuesta, en orden; y
    la respuesta que no tuvo corrida queda con la lista vacía — que es la
    que hay que poder ver."""
    from app.models import Conversation, Message

    with SessionLocal() as db:
        conv = Conversation(title="t", agent_id=1)
        db.add(conv); db.commit()
        cid = conv.id
        m = []
        for role, texto in [("user", "cuánto gasté?"), ("assistant", "63 USD."),
                            ("user", "How much did I spend in 2025-12?"),
                            ("assistant", "2.847 USD (inventado)."),
                            ("user", "cuánto gasté?"), ("assistant", "63 USD otra vez.")]:
            msg = Message(conversation_id=cid, role=role, content=texto)
            db.add(msg); db.commit(); m.append(msg.id)

    runs.registrar_turno(1, cid, "cuánto gasté?", [Paso("consultar_finops", {}, True, "63", 10)], 5, "")
    runs.registrar_turno(1, cid, "cuánto gasté?",
                         [Paso("consultar_finops", {}, True, "63", 10),
                          Paso("cotizar_ecs", {}, True, "", 10)], 5, "")

    with SessionLocal() as db:
        conv = db.query(Conversation).filter(Conversation.id == cid).first()
        por_msg = runs.herramientas_por_mensaje(db, cid, conv.messages)

    assert por_msg[m[1]] == ["consultar_finops"]
    assert por_msg[m[3]] == [], "la respuesta sin corrida tiene que verse sin herramientas"
    assert por_msg[m[5]] == ["consultar_finops", "cotizar_ecs"]
    assert m[0] not in por_msg, "los mensajes del usuario no llevan procedencia"
