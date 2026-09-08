"""Progreso en vivo: el usuario tiene que ver qué está pasando.

El pipeline de Terraform tarda minutos (más con auto-curación) y el agente con
sub-agentes puede pasar de un minuto encadenando herramientas. Los dos eran un
`await` largo: el front mostraba una etiqueta fija y después el resultado.
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_progress.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest

from app import chat_service
from app.database import Base, SessionLocal, engine
from app.models import Agent, Conversation
from app.schemas import ChatRequest


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def conv():
    with SessionLocal() as db:
        agent = db.query(Agent).first() or Agent(
            name="Cloud Copilot", system_prompt="x", model_name="glm-5.2")
        if agent.id is None:
            db.add(agent); db.commit(); db.refresh(agent)
        c = Conversation(title="t", agent_id=agent.id, user_id=1)
        db.add(c); db.commit(); db.refresh(c)
        return c.id, agent.id


async def test_el_pipeline_avisa_cada_etapa_apenas_ocurre(conv, monkeypatch):
    conv_id, agent_id = conv
    avisos = []
    orden = []

    async def tf_falso(nombre):
        async def _f(cid, *a, **kw):
            orden.append(nombre)
            await asyncio.sleep(0.05)
            from app.terraform_executor import TFResult
            return TFResult(command=nombre, success=True, stdout="", stderr="",
                            returncode=0, working_dir="/tmp")
        return _f

    for nombre, attr in [("init", "tf_init"), ("validate", "tf_validate"), ("plan", "tf_plan_out")]:
        monkeypatch.setattr(chat_service.terraform_executor, attr, await tf_falso(nombre))

    with SessionLocal() as db:
        await chat_service.run_terraform_pipeline(
            db, conv_id, agent_id, on_progress=avisos.append)

    pasos = [(a["step"], a.get("pending", False)) for a in avisos]
    assert pasos == [
        ("init", True), ("init", False),
        ("validate", True), ("validate", False),
        ("plan", True), ("plan", False),
    ], pasos
    # Y el aviso de "empecé" llegó ANTES de que el comando terminara.
    assert avisos[0]["pending"] is True


async def test_avisa_los_intentos_de_auto_curacion(conv, monkeypatch):
    """La auto-curación era completamente invisible: el usuario veía un silencio
    de minutos sin saber que el sistema estaba arreglando el código."""
    conv_id, agent_id = conv
    avisos = []
    intentos = {"n": 0}

    from app.terraform_executor import TFResult

    async def ok(cid, *a, **kw):
        return TFResult(command="init", success=True, stdout="", stderr="",
                        returncode=0, working_dir="/tmp")

    async def validate_falla_la_primera(cid, *a, **kw):
        intentos["n"] += 1
        bien = intentos["n"] > 1
        return TFResult(command="validate", success=bien, stdout="",
                        stderr="" if bien else "Error: algo",
                        returncode=0 if bien else 1, working_dir="/tmp")

    async def cura(*a, **kw):
        return True

    monkeypatch.setattr(chat_service.terraform_executor, "tf_init", ok)
    monkeypatch.setattr(chat_service.terraform_executor, "tf_validate", validate_falla_la_primera)
    monkeypatch.setattr(chat_service.terraform_executor, "tf_plan_out", ok)
    monkeypatch.setattr(chat_service, "_self_heal", cura)

    with SessionLocal() as db:
        await chat_service.run_terraform_pipeline(
            db, conv_id, agent_id, on_progress=avisos.append)

    curaciones = [a for a in avisos if a["step"] == "heal"]
    assert curaciones, "el intento de auto-curación tiene que verse"
    assert "intento 1" in curaciones[0]["label"]


async def test_un_observador_roto_no_corta_el_pipeline(conv, monkeypatch):
    conv_id, agent_id = conv
    from app.terraform_executor import TFResult

    async def ok(cid, *a, **kw):
        return TFResult(command="x", success=True, stdout="", stderr="",
                        returncode=0, working_dir="/tmp")

    for attr in ("tf_init", "tf_validate", "tf_plan_out"):
        monkeypatch.setattr(chat_service.terraform_executor, attr, ok)

    def roto(ev):
        raise RuntimeError("el cliente cortó")

    with SessionLocal() as db:
        res = await chat_service.run_terraform_pipeline(
            db, conv_id, agent_id, on_progress=roto)
    assert res.init.success is True


async def test_sin_observador_el_pipeline_funciona_igual(conv, monkeypatch):
    """on_progress es opcional: handle_chat_with_terraform no lo pasa."""
    conv_id, agent_id = conv
    from app.terraform_executor import TFResult

    async def ok(cid, *a, **kw):
        return TFResult(command="x", success=True, stdout="", stderr="",
                        returncode=0, working_dir="/tmp")

    for attr in ("tf_init", "tf_validate", "tf_plan_out"):
        monkeypatch.setattr(chat_service.terraform_executor, attr, ok)

    with SessionLocal() as db:
        res = await chat_service.run_terraform_pipeline(db, conv_id, agent_id)
    assert res.init.success is True
