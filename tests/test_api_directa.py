"""Crear y borrar recursos por API desde el chat, con el arnés de permisos.

Antes, "creá una ECS" terminaba siempre en Terraform: el modelo escribía HCL y
la app corría init → validate → plan, aunque el usuario sólo quisiera una
máquina. Las 17 tools de escritura del MCP existían pero estaban bloqueadas por
una allowlist fija. Ahora la mutación va por API y Terraform queda para cuando
se lo pide con esa palabra.

Lo que estos tests cuidan es que abrir la escritura no abra el control:

- el modelo no puede ejecutar una mutación llamando al MCP directo; sólo el
  gate (`api_tools.ejecutar`) pasa `permitir_escritura`;
- en modo `plan` (el default) una mutación se PROPONE y no se ejecuta;
- en `solo_lectura` se rechaza, y en `apply_auto` corre;
- la ECS se crea con GPSSD y on-demand, no con el SAS que trae el MCP;
- sin la palabra Terraform no se generan ni corren archivos .tf.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app import actions, chat_service, mcp_client, user_ctx
from app.agent import api_tools, permissions
from app.agent.permissions import Efecto, Modo
from app.database import Base, SessionLocal, engine
from app.models import ProposedAction


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def usuario():
    user_ctx.set_user_id(1)
    user_ctx.set_conversation_id(7)
    yield
    user_ctx.set_user_id(None)
    user_ctx.set_conversation_id(None)


_PARAMS = {
    "region": "la-south-2", "name": "demo", "flavor": "x0.2u.4g",
    "image_id": "img-1", "image_name": "Ubuntu 22.04 server 64bit",
    "vpc_id": "vpc-12345678", "subnet_id": "sub-12345678",
    "security_group_id": "sg-1", "system_disk_gb": 40, "eip_mbps": 0,
    "count": 1, "enterprise_project_id": None,
}


def _con_modo(monkeypatch, modo):
    monkeypatch.setattr(api_tools, "_modo_de_la_conversacion", lambda: modo)

    async def _resuelto(args):
        return dict(_PARAMS)
    monkeypatch.setattr(api_tools, "_resolver_crear_ecs", _resuelto)


def test_las_mutaciones_quedan_clasificadas_como_apply():
    """Una tool de escritura sin efecto declarado quedaría bloqueada por default
    deny; con efecto LECTURA, se ejecutaría sin aprobación. Tiene que ser APPLY."""
    assert permissions.efecto_de_tool("crear_ecs") is Efecto.APPLY
    assert permissions.efecto_de_tool("ecs_delete_server") is Efecto.APPLY
    assert permissions.efecto_de_tool("vpc_create_vpc") is Efecto.APPLY
    assert permissions.efecto_de_tool(api_tools.RECURSOS_EP) is Efecto.LECTURA
    # La del MCP con disco SAS y EIP que compra de más no se expone.
    assert permissions.efecto_de_tool("ecs_create_server") is None


def test_el_mcp_sigue_bloqueando_la_escritura_sin_el_gate(monkeypatch):
    """El modelo pide tools por nombre. Si `call_tool` dejara pasar una de
    escritura, el gate sería decorativo: cualquier tool_call la ejecutaría."""
    monkeypatch.setattr(mcp_client, "MCP_HUAWEI_URL", "http://hwc-ops:8080")
    monkeypatch.setattr(mcp_client, "_hwc_ops_allowed", lambda: True)

    async def _sin_red(*a, **k):
        raise AssertionError("no debía llegar al MCP")
    monkeypatch.setattr(mcp_client, "_mcp_session", _sin_red)

    r = asyncio.run(mcp_client.call_tool("http://hwc-ops:8080", "ecs_delete_server", {}))
    assert r["status"] == "skipped"
    # Ni con el flag: la de crear del MCP no está entre las habilitadas.
    r = asyncio.run(mcp_client.call_tool("http://hwc-ops:8080", "ecs_create_server", {},
                                         permitir_escritura=True))
    assert r["status"] == "skipped"


def test_en_modo_plan_se_propone_y_no_se_ejecuta(monkeypatch, usuario):
    _con_modo(monkeypatch, Modo.PLAN)

    async def _no(*a, **k):
        raise AssertionError("en modo plan no se ejecuta")
    monkeypatch.setattr(api_tools, "_correr", _no)
    eventos = []

    r = asyncio.run(api_tools.ejecutar("crear_ecs", {"vcpus": 2, "ram_gb": 4},
                                       on_artifact=eventos.append))

    assert r["ok"] and r["result"]["status"] == "pending_approval"
    with SessionLocal() as db:
        a = db.query(ProposedAction).one()
    assert a.kind == "api_crear_ecs" and a.status == "pending"
    assert json.loads(a.params_json)["args"]["flavor"] == "x0.2u.4g"
    # La tarjeta del chat muestra lo que se resolvió, no el pedido crudo.
    assert eventos[0]["type"] == "approval" and eventos[0]["action_id"] == a.id
    assert any("GPSSD" in linea for linea in eventos[0]["lines"])


def test_en_solo_lectura_se_rechaza(monkeypatch, usuario):
    _con_modo(monkeypatch, Modo.SOLO_LECTURA)
    r = asyncio.run(api_tools.ejecutar("ecs_delete_server", {"server_id": "x"}))
    assert not r["ok"]
    with SessionLocal() as db:
        assert db.query(ProposedAction).count() == 0


def test_en_apply_auto_corre_directo(monkeypatch, usuario):
    _con_modo(monkeypatch, Modo.APPLY_AUTO)
    corridas = []

    async def _correr(tool, p):
        corridas.append((tool, p))
        return {"ok": True, "server_ids": ["srv-1"]}
    monkeypatch.setattr(api_tools, "_correr", _correr)

    r = asyncio.run(api_tools.ejecutar("crear_ecs", {"vcpus": 2, "ram_gb": 4}))
    assert r["ok"] and corridas[0][0] == "crear_ecs"


def test_aprobar_ejecuta_la_operacion_propuesta(monkeypatch):
    """El botón del chat llama approve → apply. Si `execute` no conociera el kind
    `api_*`, la acción terminaba en 'kind desconocido' y la ECS no se creaba."""
    corridas = []

    async def _correr(tool, p):
        corridas.append(tool)
        return {"ok": True, "job_id": "job-1", "server_ids": ["srv-1"]}
    monkeypatch.setattr(api_tools, "_correr", _correr)
    with SessionLocal() as db:
        a = ProposedAction(user_id=1, kind="api_crear_ecs", target_type="api",
                           target_id="u1", reason="x", status="approved",
                           params_json=json.dumps({"tool": "crear_ecs", "args": _PARAMS}))
        db.add(a)
        db.commit()
        aplicada = asyncio.run(actions.execute(db, a.id, 1))
        assert aplicada.status == "applied"
    assert corridas == ["crear_ecs"]


def test_la_ecs_se_crea_con_gpssd_y_on_demand(monkeypatch):
    """El `ecs_create_server` del MCP fija el disco en SAS. El default de la app
    es GPSSD y pay-per-use, y sin IP pública si no se pidió."""
    capturado = {}

    class _Ecs:
        def create_servers(self, req):
            capturado["server"] = req.body.server
            return SimpleNamespace(job_id="job-1", server_ids=["srv-1"])

    from app import obs_client
    monkeypatch.setattr(obs_client, "client", lambda servicio: _Ecs())

    r = api_tools._crear_ecs(dict(_PARAMS))
    s = capturado["server"]
    assert r["server_ids"] == ["srv-1"]
    assert s.root_volume.volumetype == "GPSSD" and s.root_volume.size == 40
    assert s.extendparam.charging_mode == "postPaid"
    assert s.publicip is None


def test_sin_la_palabra_terraform_no_hay_terraform():
    assert not chat_service.quiere_terraform("creá una ECS de 2 vCPU y 4 GB")
    assert not chat_service.quiere_terraform("borrá la máquina demo")
    assert chat_service.quiere_terraform("armame el Terraform de una ECS")
    assert chat_service.quiere_terraform("generá el HCL para una VPC")
    assert chat_service.quiere_terraform("quiero esto como IaC")


def test_los_pedidos_de_crear_y_enterprise_project_llegan_al_agente():
    """`needs_tool` decide si el agente corre con tools. 'creá una máquina' no
    tenía ninguna palabra de la lista y el modelo contestaba sin herramientas."""
    assert mcp_client.needs_tool("creá una máquina chica")
    assert mcp_client.needs_tool("qué recursos hay en el enterprise project prod")
    assert mcp_client.needs_tool("borrá la demo")


_RMS = [
    {"id": "1", "name": "web", "service": "ecs", "type": "cloudservers", "region": "la-south-2",
     "ep_id": "ep-prod-0000-0000-0000-000000000000", "ep_name": "prod", "status": "ACTIVE"},
    {"id": "2", "name": "disk", "service": "evs", "type": "volumes", "region": "la-south-2",
     "ep_id": "ep-prod-0000-0000-0000-000000000000", "ep_name": "prod", "status": "ACTIVE"},
    {"id": "3", "name": "lab", "service": "ecs", "type": "cloudservers", "region": "sa-brazil-1",
     "ep_id": "0", "ep_name": "default", "status": "ACTIVE"},
]


def test_recursos_de_un_enterprise_project(monkeypatch):
    monkeypatch.setattr(api_tools, "_recursos_rms", lambda ep_id=None: list(_RMS))

    resumen = api_tools.listar_recursos_ep()
    assert resumen["total_resources"] == 3
    prod = next(e for e in resumen["enterprise_projects"] if e["name"] == "prod")
    assert prod["resources"] == 2 and prod["by_service"] == {"ecs": 1, "evs": 1}

    # Por nombre, sin distinguir mayúsculas: el usuario dice "Prod".
    r = api_tools.listar_recursos_ep("Prod")
    assert r["total"] == 2 and {x["name"] for x in r["resources"]} == {"web", "disk"}
    assert api_tools.listar_recursos_ep("prod", "evs")["total"] == 1

    r = api_tools.listar_recursos_ep("staging")
    assert "error" in r and "prod" in r["error"]


def test_la_imagen_por_default_es_la_base_y_no_la_de_gpu(monkeypatch):
    """Pasó probando contra la cuenta real: para una ECS de 2 vCPU eligió
    "Ubuntu 22.04 server 64bit with Tesla Driver ... and CUDA 12.2", porque
    también contiene "Ubuntu 22.04" y ordenaba por nombre."""
    imagenes = [
        {"id": "gpu", "name": "Ubuntu 22.04 server 64bit with Tesla Driver 535.183.01 and CUDA 12.2"},
        {"id": "arm", "name": "Ubuntu 22.04 server 64bit for ARM"},
        {"id": "base", "name": "Ubuntu 22.04 server 64bit"},
        {"id": "otra", "name": "Ubuntu 20.04 server 64bit"},
    ]

    async def _mcp(url, tool, args, **k):
        return {"status": "success", "result": json.dumps(imagenes)}
    monkeypatch.setattr(mcp_client, "call_tool", _mcp)

    assert asyncio.run(api_tools._imagen("la-south-2", {}))[0] == "base"
    # Si la pide, la tiene.
    assert asyncio.run(api_tools._imagen("la-south-2", {"image_name": "CUDA"}))[0] == "gpu"


def test_la_tarjeta_dice_que_hace_y_sobre_que():
    """En la prueba real la tarjeta de borrar decía "ecs delete server", sin
    nombrar la máquina: quien aprueba tiene que ver qué y sobre cuál."""
    titulo, _ = api_tools._resumen("ecs_delete_server", {"server_id": "90e1", "region": "la-south-2"})
    assert titulo == "Eliminar ECS 90e1"
    assert set(api_tools._TITULOS) == set(api_tools.MCP_ESCRITURA)


def test_el_seguimiento_espera_el_job_y_guarda_la_respuesta(monkeypatch):
    """Al aprobar, el modelo contesta recién cuando Huawei terminó: con el
    estado real del job y la IP de la máquina, no con "ya se está creando"."""
    from app import maas_client
    from app.models import Agent, Conversation, Message

    estados = iter([("RUNNING", None), ("SUCCESS", None)])
    monkeypatch.setattr(api_tools, "_estado_job", lambda job_id: next(estados))
    monkeypatch.setattr(api_tools, "_ESPERA_PASO_S", 0)
    monkeypatch.setattr(api_tools, "_detalle_servidores", lambda ids: [
        {"id": "srv-1", "name": "demo", "status": "ACTIVE", "flavor": "x0.2u.4g", "ips": ["10.1.0.5"]}])
    visto = {}

    async def _llm(messages, **k):
        visto["prompt"] = messages[-1]["content"]
        return "La ECS demo ya está ACTIVE con IP 10.1.0.5."
    monkeypatch.setattr(maas_client, "chat_completion", _llm)

    with SessionLocal() as db:
        agente = Agent(name="t", system_prompt="x", model_name="m")
        db.add(agente)
        db.commit()
        conv = Conversation(user_id=1, title="t", agent_id=agente.id)
        db.add(conv)
        db.commit()
        a = ProposedAction(
            user_id=1, kind="api_crear_ecs", target_type="api", target_id="u2", reason="x",
            status="applied",
            params_json=json.dumps({"tool": "crear_ecs", "args": _PARAMS, "conversation_id": conv.id}),
            result_json=json.dumps({"ok": True, "job_id": "job-1", "server_ids": ["srv-1"]}))
        db.add(a)
        db.commit()
        texto = asyncio.run(api_tools.seguimiento(db, a))
        guardado = db.query(Message).filter_by(conversation_id=conv.id).one()

    assert "SUCCESS" in visto["prompt"] and "10.1.0.5" in visto["prompt"]
    assert guardado.role == "assistant" and guardado.content == texto


def test_sin_modelo_el_seguimiento_igual_avisa_como_termino(monkeypatch):
    from app import maas_client

    monkeypatch.setattr(api_tools, "_estado_job", lambda job_id: ("FAIL", "quota exceeded"))

    async def _caido(*a, **k):
        raise RuntimeError("MaaS caído")
    monkeypatch.setattr(maas_client, "chat_completion", _caido)
    with SessionLocal() as db:
        a = ProposedAction(user_id=1, kind="api_crear_ecs", target_type="api", target_id="u3",
                           reason="x", status="applied",
                           params_json=json.dumps({"tool": "crear_ecs", "args": _PARAMS}),
                           result_json=json.dumps({"ok": True, "job_id": "job-1", "server_ids": []}))
        db.add(a)
        db.commit()
        assert "quota exceeded" in asyncio.run(api_tools.seguimiento(db, a))


def test_la_tarjeta_vuelve_al_recargar_con_su_estado(monkeypatch, usuario):
    """Como las cotizaciones: la tarjeta vivía sólo en el stream y al reabrir la
    conversación quedaba "Pendiente de aprobación" sin botón para aprobar."""
    _con_modo(monkeypatch, Modo.PLAN)
    eventos = []
    asyncio.run(api_tools.ejecutar("crear_ecs", {"vcpus": 2, "ram_gb": 4},
                                   on_artifact=eventos.append))
    with SessionLocal() as db:
        api_tools.vincular_al_mensaje(db, [eventos[0]["action_id"]], message_id=99)
        tarjetas = api_tools.tarjetas_por_mensaje(db, conversation_id=7, user_id=1)
        # Otra conversación u otro usuario no la ven.
        assert api_tools.tarjetas_por_mensaje(db, conversation_id=8, user_id=1) == {}
        assert api_tools.tarjetas_por_mensaje(db, conversation_id=7, user_id=2) == {}

    t = tarjetas[99][0]
    assert t["action_id"] == eventos[0]["action_id"] and t["status"] == "pending"
    assert t["title"] == eventos[0]["title"] and t["lines"] == eventos[0]["lines"]
