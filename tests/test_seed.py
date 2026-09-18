"""El seed borra los agentes legacy con sus conversaciones. Las cotizaciones y
las corridas del agente apuntan a esas conversaciones con FK: si no se
desprenden antes, en Postgres el DELETE de la conversación falla y la app no
arranca (SQLite no valida FKs por defecto, por eso el test mira el resultado
y no la excepción)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("JWT_SECRET", "test-secret")

import pytest

from app import seed
from app.database import Base, SessionLocal, engine
from app.models import Agent, AgentRun, Conversation, Message, Quote


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def test_borrar_un_agente_legacy_desprende_las_cotizaciones_en_vez_de_perderlas():
    with SessionLocal() as db:
        viejo = Agent(name="Cloud Architect (legacy)", description="", system_prompt="",
                      model_name="m", enabled=True)
        db.add(viejo); db.commit()
        conv = Conversation(title="vieja", agent_id=viejo.id)
        db.add(conv); db.commit()
        msg = Message(conversation_id=conv.id, role="assistant", content="cotizado")
        db.add(msg); db.commit()
        db.add(Quote(user_id=None, name="Web", region="la-south-2", request_json="{}",
                     lines_json="[]", totals_json='{"USD": 1}', source="bss",
                     conversation_id=conv.id, message_id=msg.id))
        db.add(AgentRun(goal="cotizar", status="done", conversation_id=conv.id))
        db.commit()
        cid, qid_esperado = conv.id, 1

    with SessionLocal() as db:
        seed.seed_agents(db)

    with SessionLocal() as db:
        assert db.query(Conversation).filter(Conversation.id == cid).first() is None
        assert db.query(Agent).filter(Agent.name.like("%legacy%")).first() is None
        q = db.query(Quote).filter(Quote.id == qid_esperado).first()
        assert q is not None and q.name == "Web", "la cotización sigue valiendo sin el chat"
        assert q.conversation_id is None and q.message_id is None
        run = db.query(AgentRun).first()
        assert run is not None and run.conversation_id is None
