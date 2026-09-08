"""Compactación del contexto: resumir en vez de truncar.

El corte duro en 50 mensajes se llevaba puesto lo primero que pidió el usuario
—que suele ser el objetivo— justo cuando el agente más lo necesita. Estos tests
verifican que sobreviva, que el resumen se calcule una sola vez, y que si el
modelo falla la conversación siga andando.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_compaction.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest

from app.agent import compaction
from app.database import Base, SessionLocal, engine
from app.models import Agent, Conversation, Message

SYSTEM = "sos un copiloto"


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def conv():
    with SessionLocal() as db:
        agent = Agent(name="Cloud Copilot", system_prompt=SYSTEM, model_name="glm-5.2")
        db.add(agent); db.commit(); db.refresh(agent)
        c = Conversation(title="t", agent_id=agent.id, user_id=1)
        db.add(c); db.commit(); db.refresh(c)
        return c.id


def _mensajes(conv_id, n, desde=0):
    with SessionLocal() as db:
        for i in range(desde, desde + n):
            db.add(Message(conversation_id=conv_id, role="user" if i % 2 == 0 else "assistant",
                           content=f"mensaje {i}"))
        db.commit()


@pytest.fixture
def modelo(monkeypatch):
    estado = {"llamadas": 0, "vio": []}

    async def fake(messages, model=None, temperature=0.7):
        estado["llamadas"] += 1
        estado["vio"].append(messages[-1]["content"])
        return "RESUMEN: el usuario pidió una VPC en la-south-2."

    # compaction importa maas_client adentro de la función, así que se parchea
    # el módulo real: el import lazy lo resuelve al llamar.
    import app.maas_client as mc
    monkeypatch.setattr(mc, "chat_completion", fake)
    return estado


async def _contexto(conv_id):
    with SessionLocal() as db:
        c = db.query(Conversation).filter(Conversation.id == conv_id).first()
        return await compaction.contexto_para(db, c, SYSTEM)


async def test_una_conversacion_corta_va_entera_y_sin_resumir(conv, modelo):
    _mensajes(conv, 6)
    ctx = await _contexto(conv)
    assert ctx[0]["role"] == "system" and ctx[0]["content"] == SYSTEM
    assert len(ctx) == 7
    assert modelo["llamadas"] == 0, "no tiene sentido resumir 6 mensajes"


async def test_una_larga_se_resume_y_conserva_los_recientes(conv, modelo):
    _mensajes(conv, 60)
    ctx = await _contexto(conv)

    assert modelo["llamadas"] == 1
    resumen = ctx[1]
    assert resumen["role"] == "system" and "RESUMEN" in resumen["content"]
    # Los últimos 20 van textuales.
    assert len(ctx) == 2 + compaction.MENSAJES_TEXTUALES
    assert ctx[-1]["content"] == "mensaje 59"


async def test_el_resumen_se_guarda_y_no_se_recalcula(conv, modelo):
    _mensajes(conv, 60)
    await _contexto(conv)
    await _contexto(conv)
    await _contexto(conv)
    assert modelo["llamadas"] == 1, "el resumen se calcula una vez, no en cada turno"

    with SessionLocal() as db:
        c = db.query(Conversation).filter(Conversation.id == conv).first()
        assert c.summary and c.summary_upto_id


async def test_se_rehace_cuando_quedan_muchos_mensajes_afuera(conv, modelo):
    _mensajes(conv, 60)
    await _contexto(conv)
    assert modelo["llamadas"] == 1

    _mensajes(conv, 30, desde=60)   # 30 nuevos → 30 más salen del contexto
    await _contexto(conv)
    assert modelo["llamadas"] == 2, "con suficientes mensajes nuevos afuera, se rehace"


async def test_el_resumen_previo_entra_en_el_nuevo(conv, modelo):
    """Rehacer no puede perder lo que ya se había resumido."""
    _mensajes(conv, 60)
    await _contexto(conv)
    _mensajes(conv, 30, desde=60)
    await _contexto(conv)
    assert any("[resumen previo]" in v for v in modelo["vio"])


async def test_si_el_modelo_falla_se_trunca_pero_el_chat_sigue(conv, monkeypatch):
    _mensajes(conv, 60)

    async def rota(*a, **kw):
        raise RuntimeError("MaaS caído")

    import app.maas_client as mc
    monkeypatch.setattr(mc, "chat_completion", rota)

    ctx = await _contexto(conv)
    assert ctx[0]["content"] == SYSTEM
    assert len(ctx) == 1 + compaction.MENSAJES_TEXTUALES, "cae al truncado de antes"
    assert ctx[-1]["content"] == "mensaje 59"


async def test_el_resumen_de_sesion_es_el_mismo_resumen(conv, modelo):
    _mensajes(conv, 60)
    await _contexto(conv)
    with SessionLocal() as db:
        c = db.query(Conversation).filter(Conversation.id == conv).first()
        assert "RESUMEN" in compaction.resumen_de_sesion(c)


async def test_sin_compactar_no_hay_resumen_de_sesion(conv):
    with SessionLocal() as db:
        c = db.query(Conversation).filter(Conversation.id == conv).first()
        assert compaction.resumen_de_sesion(c) is None
