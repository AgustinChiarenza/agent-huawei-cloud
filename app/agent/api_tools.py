"""Operaciones directas por API de Huawei Cloud desde el chat.

Hasta acá toda mutación de infra iba por Terraform: el agente escribía HCL y
corría init → validate → plan aunque el pedido fuera "creá una ECS". Para el
uso diario eso es lento y deja un work dir por cada máquina suelta. Ahora un
pedido de crear o borrar va por API, y Terraform queda para cuando el usuario
lo pide explícitamente.

Lo que NO cambia es el control: una mutación pasa por el mismo arnés que el
`terraform apply`. En modo `plan` (el default) no se ejecuta, se PROPONE —
queda como `ProposedAction` y el chat muestra un botón para aprobarla—; en
`apply_auto` corre directo; en `solo_lectura` se rechaza. El modelo nunca
decide si algo se ejecuta: decide qué pedir, y el arnés decide si corre.

Tres familias de tools:

- `crear_ecs`, propia de la app. El `ecs_create_server` del MCP crea el disco
  como SAS (el default de esta app es GPSSD) y su `eip_id` no asocia la EIP
  que se le pasa sino que compra una nueva, así que no se expone.
- Las de escritura del MCP para todo lo demás (borrar ECS, VPC, subred,
  security group, EVS, EIP, start/stop/reboot), detrás del mismo gate.

Y una de lectura: `listar_recursos_enterprise_project`, vía RMS, que es global
y devuelve cada recurso con su enterprise project en una sola llamada.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections import Counter

logger = logging.getLogger(__name__)

CREAR_ECS = "crear_ecs"
RECURSOS_EP = "listar_recursos_enterprise_project"

# Escritura del MCP que sí se expone, siempre detrás del gate. `ecs_create_server`
# NO está: la reemplaza `crear_ecs`.
MCP_ESCRITURA: frozenset[str] = frozenset({
    "ecs_delete_server", "ecs_batch_start_servers", "ecs_batch_stop_servers", "ecs_batch_reboot_servers",
    "ecs_update_server",
    "vpc_create_vpc", "vpc_delete_vpc", "vpc_create_subnet", "vpc_delete_subnet",
    "vpc_create_security_group",
    "eip_create_public_ip", "eip_bind_public_ip",
    "evs_create_volume", "evs_delete_volume", "evs_attach_volume",
    "ims_create_image",
})

_LOCALES_MUTACION = frozenset({CREAR_ECS})

# Lo que ve quien aprueba en la tarjeta; el nombre de la tool no dice nada.
_TITULOS = {
    "ecs_delete_server": "Eliminar ECS",
    "ecs_batch_start_servers": "Encender ECS",
    "ecs_batch_stop_servers": "Apagar ECS",
    "ecs_batch_reboot_servers": "Reiniciar ECS",
    "ecs_update_server": "Modificar ECS",
    "vpc_create_vpc": "Crear VPC",
    "vpc_delete_vpc": "Eliminar VPC",
    "vpc_create_subnet": "Crear subred",
    "vpc_delete_subnet": "Eliminar subred",
    "vpc_create_security_group": "Crear security group",
    "eip_create_public_ip": "Crear IP pública",
    "eip_bind_public_ip": "Asociar IP pública",
    "evs_create_volume": "Crear disco EVS",
    "evs_delete_volume": "Eliminar disco EVS",
    "evs_attach_volume": "Montar disco EVS",
    "ims_create_image": "Crear imagen",
}

# Imagen por default cuando el usuario no nombra una. Ubuntu LTS pública: es la
# que menos sorpresas da para una máquina de prueba.
_IMAGEN_DEFAULT = "Ubuntu 22.04"
_DISCO_DEFAULT_GB = 40
_TIPO_DISCO = "GPSSD"
_MAX_RECURSOS = 200
_VARIANTES = re.compile(r"tesla|cuda|gpu|driver|nvidia|arm|kunpeng|ascend|sap|for ", re.IGNORECASE)


def es_api(nombre: str) -> bool:
    """Tool propia de este módulo (no del MCP)."""
    return nombre in (CREAR_ECS, RECURSOS_EP)


def es_mutacion(nombre: str) -> bool:
    return nombre in _LOCALES_MUTACION or nombre in MCP_ESCRITURA


def definiciones() -> list[dict]:
    """Schemas de function calling de las tools propias."""
    return [
        {"type": "function", "function": {
            "name": CREAR_ECS,
            "description": (
                "Crea una o más ECS en Huawei Cloud POR API (sin Terraform). Usala "
                "cuando el usuario pide crear/levantar una máquina y NO pidió "
                "Terraform. Completa sola lo que falte: imagen (Ubuntu 22.04), "
                "VPC/subred y security group (los primeros de la región), disco "
                f"de sistema {_TIPO_DISCO} de {_DISCO_DEFAULT_GB} GB, flavor Flexus "
                "x0 para los vCPU/RAM pedidos. Si el usuario no dijo el tamaño, "
                "preguntale antes (vCPU y RAM, o un flavor). La operación queda "
                "PENDIENTE de aprobación salvo que la conversación esté en "
                "apply_auto: no digas que ya se creó si la tool no lo confirma."
            ),
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "Nombre de la ECS."},
                "vcpus": {"type": "integer", "description": "vCPU pedidos."},
                "ram_gb": {"type": "number", "description": "RAM en GB."},
                "flavor": {"type": "string", "description": (
                    "Flavor exacto (ej. x0.2u.4g). Si viene, manda sobre vcpus/ram_gb.")},
                "region": {"type": "string", "description": "Región; default la de la cuenta."},
                "image_id": {"type": "string", "description": "ID de imagen, si el usuario dio uno."},
                "image_name": {"type": "string", "description": (
                    "Texto a buscar en el nombre de la imagen pública (ej. 'CentOS 7', "
                    "'Windows Server 2022'). Default Ubuntu 22.04.")},
                "vpc_id": {"type": "string"},
                "subnet_id": {"type": "string"},
                "security_group_id": {"type": "string"},
                "system_disk_gb": {"type": "integer", "description": f"Default {_DISCO_DEFAULT_GB}."},
                "eip_mbps": {"type": "integer", "description": (
                    "Si el usuario pide IP pública, ancho de banda en Mbps. 0 = sin IP pública (default).")},
                "count": {"type": "integer", "description": "Cantidad, default 1."},
                "enterprise_project_id": {"type": "string", "description": (
                    "Enterprise project donde crearla, si el usuario lo nombra (ID).")},
            }, "required": []},
        }},
        {"type": "function", "function": {
            "name": RECURSOS_EP,
            "description": (
                "Lista los recursos asociados a un ENTERPRISE PROJECT, de todas las "
                "regiones y servicios, vía RMS. Sin `enterprise_project` devuelve los "
                "enterprise projects de la cuenta con cuántos recursos tiene cada uno."
            ),
            "parameters": {"type": "object", "properties": {
                "enterprise_project": {"type": "string", "description": (
                    "Nombre o ID del enterprise project ('default' es el de por defecto).")},
                "type": {"type": "string", "description": "Filtrar por servicio: ecs, evs, vpc, rds…"},
            }, "required": []},
        }},
    ]


# --- Lectura: enterprise projects --------------------------------------------

def _recursos_rms(ep_id: str | None = None) -> list[dict]:
    """Toda la cuenta vía RMS (global: no hace falta región)."""
    from huaweicloudsdkrms.v1 import ListAllResourcesRequest

    from .. import obs_client

    cli = obs_client.client("rms")
    out: list[dict] = []
    marker = None
    for _ in range(25):  # tope: 5000 recursos
        resp = cli.list_all_resources(ListAllResourcesRequest(
            ep_id=ep_id, limit=200, marker=marker))
        for r in getattr(resp, "resources", None) or []:
            out.append({
                "id": r.id,
                "name": r.name,
                "service": getattr(r, "provider", None) or "",
                "type": r.type,
                "region": r.region_id,
                "ep_id": getattr(r, "ep_id", None) or "0",
                "ep_name": getattr(r, "ep_name", None) or "default",
                "status": getattr(r, "provisioning_state", None),
            })
        page = getattr(resp, "page_info", None)
        marker = getattr(page, "next_marker", None) if page else None
        if not marker:
            break
    return out


def listar_recursos_ep(enterprise_project: str | None = None,
                       tipo: str | None = None) -> dict:
    """Sin EP: el resumen por enterprise project. Con EP: sus recursos.

    El EP se acepta por nombre o por ID porque el usuario dice el nombre ("el
    de producción") y RMS filtra por ID. Para resolver el nombre hay que traer
    la cuenta entera una vez; con el ID, la consulta ya va filtrada.
    """
    pedido = (enterprise_project or "").strip()
    es_id = len(pedido) == 36 and pedido.count("-") == 4
    recursos = _recursos_rms(pedido if es_id else None)

    if not pedido:
        por_ep: dict[tuple[str, str], Counter] = {}
        for r in recursos:
            por_ep.setdefault((r["ep_id"], r["ep_name"]), Counter())[r["service"]] += 1
        return {
            "enterprise_projects": [
                {"id": ep_id, "name": nombre, "resources": sum(c.values()),
                 "by_service": dict(c.most_common())}
                for (ep_id, nombre), c in sorted(por_ep.items(), key=lambda x: -sum(x[1].values()))
            ],
            "total_resources": len(recursos),
        }

    if not es_id:
        buscado = pedido.lower()
        recursos = [r for r in recursos
                    if r["ep_name"].lower() == buscado or r["ep_id"] == pedido]
        if not recursos:
            nombres = sorted({r["ep_name"] for r in _recursos_rms()})
            return {"error": f"No hay un enterprise project '{pedido}' con recursos. "
                             f"Los que tienen recursos son: {', '.join(nombres) or 'ninguno'}."}
    if tipo:
        recursos = [r for r in recursos if r["service"].lower() == tipo.lower()]

    servicios = Counter(r["service"] for r in recursos)
    return {
        "enterprise_project": recursos[0]["ep_name"] if recursos else pedido,
        "enterprise_project_id": recursos[0]["ep_id"] if recursos else pedido,
        "total": len(recursos),
        "by_service": dict(servicios.most_common()),
        "resources": [
            {k: r[k] for k in ("name", "service", "type", "region", "status", "id")}
            for r in recursos[:_MAX_RECURSOS]
        ],
        "truncated": len(recursos) > _MAX_RECURSOS,
    }


# --- Resolución de crear_ecs (al proponer, para que se apruebe lo exacto) -----

def _flavor(region: str, args: dict) -> str:
    from huaweicloudsdkecs.v2 import ListFlavorsRequest

    from .. import obs_client

    disponibles = {f.name for f in (obs_client.client("ecs").list_flavors(
        ListFlavorsRequest()).flavors or [])}
    if args.get("flavor"):
        if args["flavor"] not in disponibles:
            raise ValueError(f"El flavor {args['flavor']} no está disponible en {region}.")
        return args["flavor"]
    if not args.get("vcpus") or not args.get("ram_gb"):
        raise ValueError("Falta el tamaño: decime vCPU y RAM, o un flavor.")
    from .. import flavor_resolver

    r = flavor_resolver.resolve(region=region, vcpus=int(args["vcpus"]),
                                ram_gb=float(args["ram_gb"]))
    for c in [r.elegido, *r.alternativas]:
        if c is not None and c.flavor.name in disponibles:
            return c.flavor.name
    raise ValueError(f"No hay un flavor disponible en {region} para "
                     f"{args['vcpus']} vCPU / {args['ram_gb']} GB.")


def _red(args: dict) -> tuple[str, str, str]:
    """VPC, subred y security group: los pedidos, o los primeros de la región."""
    from huaweicloudsdkvpc.v2 import ListSecurityGroupsRequest, ListSubnetsRequest

    from .. import obs_client

    vpc = obs_client.client("vpc")
    subnet_id, vpc_id = args.get("subnet_id"), args.get("vpc_id")
    if not subnet_id:
        subredes = [s for s in (vpc.list_subnets(ListSubnetsRequest(vpc_id=vpc_id)).subnets or [])
                    if (s.status or "").upper() == "ACTIVE"]
        if not subredes:
            raise ValueError("No hay ninguna subred en la región: creá una VPC y una "
                             "subred primero (vpc_create_vpc y vpc_create_subnet).")
        subnet_id, vpc_id = subredes[0].id, subredes[0].vpc_id
    elif not vpc_id:
        from huaweicloudsdkvpc.v2 import ShowSubnetRequest

        vpc_id = vpc.show_subnet(ShowSubnetRequest(subnet_id=subnet_id)).subnet.vpc_id
    sg_id = args.get("security_group_id")
    if not sg_id:
        grupos = vpc.list_security_groups(ListSecurityGroupsRequest()).security_groups or []
        if not grupos:
            raise ValueError("No hay security groups en la región.")
        sg_id = next((g.id for g in grupos if g.name == "default"), grupos[0].id)
    return vpc_id, subnet_id, sg_id


async def _imagen(region: str, args: dict) -> tuple[str, str]:
    """ID y nombre de la imagen pública. Vía el MCP: la app no trae el SDK de IMS."""
    if args.get("image_id"):
        return args["image_id"], args["image_id"]
    from .. import mcp_client

    res = await mcp_client.call_tool(mcp_client.MCP_HUAWEI_URL, "ims_list_images", {
        "region": region, "image_type": "gold", "status": "active", "limit": 1000})
    crudo = res.get("result")
    if isinstance(crudo, str):
        try:
            crudo = json.loads(crudo)
        except ValueError:
            crudo = []
    imagenes = crudo if isinstance(crudo, list) else (crudo or {}).get("images", [])
    buscado = (args.get("image_name") or _IMAGEN_DEFAULT).lower()

    def _variante(nombre: str) -> bool:
        # "Ubuntu 22.04 ... with Tesla Driver and CUDA" también dice Ubuntu 22.04:
        # ordenando por nombre salía primera y una máquina común arrancaba con la
        # imagen de GPU. Las variantes sólo entran si el usuario las nombra.
        return bool(_VARIANTES.search(nombre)) and not _VARIANTES.search(buscado)

    candidatas = sorted(
        (i for i in imagenes if buscado in (i.get("name") or "").lower()
         and not _variante(i.get("name") or "")),
        # La base es la de nombre más corto: "Ubuntu 22.04 server 64bit".
        key=lambda i: len(i.get("name") or ""))
    if not candidatas:
        raise ValueError(f"No encontré una imagen pública que diga '{buscado}' en {region}.")
    return candidatas[0]["id"], candidatas[0]["name"]


async def _resolver_crear_ecs(args: dict) -> dict:
    from .. import credentials

    base = credentials.resolve_creds()
    if base is None:
        raise ValueError("No hay credenciales de Huawei conectadas.")
    region = args.get("region") or base.region
    flavor = await asyncio.to_thread(credentials.en_region(lambda: _flavor(region, args), region))
    vpc_id, subnet_id, sg_id = await asyncio.to_thread(
        credentials.en_region(lambda: _red(args), region))
    image_id, image_name = await _imagen(region, args)
    return {
        "region": region,
        "name": args.get("name") or f"ecs-copilot-{uuid.uuid4().hex[:4]}",
        "flavor": flavor,
        "image_id": image_id,
        "image_name": image_name,
        "vpc_id": vpc_id,
        "subnet_id": subnet_id,
        "security_group_id": sg_id,
        "system_disk_gb": int(args.get("system_disk_gb") or _DISCO_DEFAULT_GB),
        "eip_mbps": int(args.get("eip_mbps") or 0),
        "count": max(1, int(args.get("count") or 1)),
        "enterprise_project_id": args.get("enterprise_project_id") or None,
    }


# --- Ejecución (sólo después del gate) ----------------------------------------

def _crear_ecs(p: dict) -> dict:
    from huaweicloudsdkecs.v2 import (
        CreateServersRequest,
        CreateServersRequestBody,
        PrePaidServer,
        PrePaidServerEip,
        PrePaidServerEipBandwidth,
        PrePaidServerExtendParam,
        PrePaidServerNic,
        PrePaidServerPublicip,
        PrePaidServerRootVolume,
        PrePaidServerSecurityGroup,
    )

    from .. import obs_client

    server = PrePaidServer(
        name=p["name"],
        image_ref=p["image_id"],
        flavor_ref=p["flavor"],
        vpcid=p["vpc_id"],
        nics=[PrePaidServerNic(subnet_id=p["subnet_id"])],
        root_volume=PrePaidServerRootVolume(volumetype=_TIPO_DISCO, size=p["system_disk_gb"]),
        security_groups=[PrePaidServerSecurityGroup(id=p["security_group_id"])],
        count=p["count"],
        extendparam=PrePaidServerExtendParam(
            charging_mode="postPaid",
            enterprise_project_id=p.get("enterprise_project_id") or None,
        ),
    )
    if p.get("eip_mbps"):
        server.publicip = PrePaidServerPublicip(eip=PrePaidServerEip(
            iptype="5_bgp",
            bandwidth=PrePaidServerEipBandwidth(size=p["eip_mbps"], sharetype="PER",
                                                chargemode="traffic"),
        ))
    resp = obs_client.client("ecs").create_servers(
        CreateServersRequest(body=CreateServersRequestBody(server=server)))
    return {"ok": True, "job_id": resp.job_id, "server_ids": list(resp.server_ids or []),
            "name": p["name"], "region": p["region"]}



async def _correr(tool: str, p: dict) -> dict:
    """Ejecuta una mutación ya autorizada (por aprobación o por apply_auto)."""
    from .. import credentials, mcp_client

    if tool in MCP_ESCRITURA:
        res = await mcp_client.call_tool(mcp_client.MCP_HUAWEI_URL, tool, p,
                                         permitir_escritura=True)
        return {"ok": res.get("status") == "success", "tool": tool, "result": res.get("result")}
    return await asyncio.to_thread(credentials.en_region(lambda: _crear_ecs(p), p["region"]))


async def ejecutar_aprobada(a) -> dict:
    """Lo que corre `actions.execute` para una `ProposedAction` de kind `api_*`."""
    params = json.loads(a.params_json or "{}")
    return await _correr(params["tool"], params["args"])


# --- El gate ------------------------------------------------------------------

def _modo_de_la_conversacion():
    from .. import user_ctx
    from ..database import SessionLocal
    from ..models import Conversation
    from . import permissions

    cid = user_ctx.get_conversation_id()
    if cid is None:
        return permissions.MODO_DEFAULT
    with SessionLocal() as db:
        conv = db.get(Conversation, cid)
        return permissions.modo_de(getattr(conv, "permission_mode", None))


def _resumen(tool: str, p: dict) -> tuple[str, list[str]]:
    """Título y renglones que ve quien aprueba: qué se va a hacer, sin JSON."""
    if tool == CREAR_ECS:
        lineas = [
            f"{p['count']} × {p['flavor']} en {p['region']}",
            f"Imagen: {p['image_name']}",
            f"Disco de sistema: {p['system_disk_gb']} GB {_TIPO_DISCO}",
            f"Red: VPC {p['vpc_id'][:8]}…, subred {p['subnet_id'][:8]}…",
            f"IP pública: {p['eip_mbps']} Mbps" if p.get("eip_mbps") else "Sin IP pública",
        ]
        if p.get("enterprise_project_id"):
            lineas.append(f"Enterprise project: {p['enterprise_project_id']}")
        return f"Crear ECS «{p['name']}»", lineas
    verbo = _TITULOS.get(tool, tool.replace("_", " "))
    objetivo = next((p[k] for k in ("server_id", "name", "vpc_id", "subnet_id", "volume_id",
                                    "publicip_id") if p.get(k)), None)
    if not objetivo and p.get("server_ids"):
        objetivo = ", ".join(map(str, p["server_ids"]))
    titulo = f"{verbo} {objetivo}" if objetivo else verbo
    return titulo, [f"{k}: {v}" for k, v in p.items()][:8]


async def ejecutar(nombre: str, args: dict, on_artifact=None) -> dict:
    """Punto de entrada desde el loop del agente. Devuelve {ok, result}."""
    from ..observability_service import ObsError

    if nombre == RECURSOS_EP:
        try:
            res = await asyncio.to_thread(
                _con_creds(listar_recursos_ep), args.get("enterprise_project"), args.get("type"))
            return {"ok": "error" not in res, "result": res}
        except ObsError as e:
            return {"ok": False, "result": str(e)}

    from .. import user_ctx
    from . import permissions

    modo = _modo_de_la_conversacion()
    try:
        permissions.verificar(modo, permissions.Efecto.APPLY, nombre)
    except permissions.Denegado as d:
        return {"ok": False, "result": d.motivo}

    try:
        params = await _resolver_crear_ecs(args) if nombre == CREAR_ECS else dict(args)
    except ValueError as e:
        return {"ok": False, "result": str(e)}

    if not permissions.requiere_aprobacion(modo, permissions.Efecto.APPLY):
        res = await _correr(nombre, params)
        return {"ok": res.get("ok", False), "result": res}

    user_id = user_ctx.get_user_id()
    if user_id is None:
        return {"ok": False, "result": "Sin usuario no se puede proponer la operación."}
    titulo, lineas = _resumen(nombre, params)
    action_id = _proponer(user_id, user_ctx.get_conversation_id(), nombre, params, titulo)
    if on_artifact is not None:
        on_artifact({"type": "approval", "action_id": action_id,
                     "title": titulo, "lines": lineas})
    return {"ok": True, "result": {
        "status": "pending_approval",
        "action_id": action_id,
        "summary": titulo,
        "details": lineas,
        "message": ("NO se ejecutó todavía: quedó propuesto y el usuario lo aprueba con "
                    "el botón que apareció en el chat. Decíselo así; no digas que ya está hecho."),
    }}


def _con_creds(fn):
    from .. import credentials

    return credentials.bind_creds(fn)


def _proponer(user_id: int, conversation_id: int | None, tool: str,
              params: dict, titulo: str) -> int:
    from ..database import SessionLocal
    from ..models import ProposedAction

    with SessionLocal() as db:
        a = ProposedAction(
            user_id=user_id,
            kind=f"api_{tool}"[:32],
            target_type="api",
            # Único por propuesta: dos pedidos iguales son dos máquinas, no uno
            # repetido. El UniqueConstraint de dedup es para los hallazgos FinOps.
            target_id=uuid.uuid4().hex,
            target_name=titulo[:255],
            reason=f"Pedido por API desde la conversación {conversation_id}",
            params_json=json.dumps({"tool": tool, "args": params,
                                    "conversation_id": conversation_id}, ensure_ascii=False),
            status="pending",
        )
        db.add(a)
        db.commit()
        db.refresh(a)
        logger.info("api_tools: propuesto %s (action %d)", tool, a.id)
        return a.id


# --- Seguimiento: después de aprobar, esperar a Huawei y contestar -------------
#
# Cuando una operación queda para aprobar, el chat muestra sólo la tarjeta: un
# texto del modelo arriba diciendo "quedó pendiente, apretá el botón" repetía lo
# que la tarjeta ya dice. La respuesta del modelo llega acá, cuando el recurso
# está desplegado (o falló), con los datos reales: IP, estado, flavor.

_ESPERA_MAX_S = 300
_ESPERA_PASO_S = 5


def _job_id(resultado: dict) -> str | None:
    if resultado.get("job_id"):
        return resultado["job_id"]
    crudo = resultado.get("result")
    if isinstance(crudo, str):
        try:
            crudo = json.loads(crudo)
        except ValueError:
            return None
    return crudo.get("job_id") if isinstance(crudo, dict) else None


def _estado_job(job_id: str) -> tuple[str, str | None]:
    from huaweicloudsdkecs.v2 import ShowJobRequest

    from .. import obs_client

    job = obs_client.client("ecs").show_job(ShowJobRequest(job_id=job_id))
    return (job.status or "").upper(), getattr(job, "fail_reason", None)


def _detalle_servidores(ids: list[str]) -> list[dict]:
    from huaweicloudsdkecs.v2 import ShowServerRequest

    from .. import obs_client

    out = []
    for sid in ids:
        try:
            s = obs_client.client("ecs").show_server(ShowServerRequest(server_id=sid)).server
        except Exception as e:  # noqa: BLE001 — el detalle es un extra, no el resultado
            out.append({"id": sid, "error": str(e)[:200]})
            continue
        ips = [d.get("addr") if isinstance(d, dict) else getattr(d, "addr", None)
               for red in (s.addresses or {}).values() for d in red]
        out.append({"id": s.id, "name": s.name, "status": s.status,
                    "flavor": getattr(s.flavor, "id", None), "ips": [i for i in ips if i]})
    return out


async def esperar_resultado(tool: str, params: dict, resultado: dict) -> dict:
    """Espera el job de Huawei (si lo hay) y junta lo que el usuario quiere saber."""
    from .. import credentials

    region = params.get("region") or getattr(credentials.resolve_creds(), "region", None)
    job_id = _job_id(resultado) if resultado.get("ok") else None
    estado, motivo = ("SUCCESS" if resultado.get("ok") else "FAIL"), None
    if job_id and (tool == CREAR_ECS or tool.startswith("ecs_")):
        transcurrido = 0
        while transcurrido < _ESPERA_MAX_S:
            estado, motivo = await asyncio.to_thread(
                credentials.en_region(lambda: _estado_job(job_id), region))
            if estado in ("SUCCESS", "FAIL"):
                break
            await asyncio.sleep(_ESPERA_PASO_S)
            transcurrido += _ESPERA_PASO_S
        else:
            estado = "RUNNING"
    final = {"tool": tool, "job_id": job_id, "job_status": estado, "fail_reason": motivo,
             "params": params, "result": resultado}
    if tool == CREAR_ECS and estado == "SUCCESS" and resultado.get("server_ids"):
        final["servers"] = await asyncio.to_thread(credentials.en_region(
            lambda: _detalle_servidores(resultado["server_ids"]), region))
    return final


_PROMPT_SEGUIMIENTO = (
    "Sos Cloud Copilot. El usuario aprobó una operación en su cuenta de Huawei Cloud y "
    "abajo está el resultado real. Contale en español rioplatense (voseo), en 2 a 6 "
    "renglones, qué pasó: si se desplegó, con los datos útiles (nombre, estado, IP "
    "privada, flavor); si falló, el motivo; si sigue en curso, que todavía está "
    "terminando. No inventes nada que no esté en el resultado. Sin títulos ni JSON."
)


def _texto_de_respaldo(final: dict) -> str:
    titulo = _TITULOS.get(final["tool"], "La operación")
    if final["job_status"] == "SUCCESS":
        srv = ", ".join(f"{s.get('name')} ({s.get('status')}, IP {', '.join(s.get('ips') or []) or '—'})"
                        for s in final.get("servers") or [])
        return f"Listo: {srv}." if srv else f"Listo: {titulo.lower()} terminó bien."
    if final["job_status"] == "RUNNING":
        return "Huawei todavía está terminando la operación; en un rato debería quedar lista."
    return f"No se pudo completar: {final.get('fail_reason') or final['result']}"


async def seguimiento(db, a) -> str:
    """Espera la operación aprobada y guarda en la conversación la respuesta del modelo."""
    from datetime import UTC, datetime

    from .. import maas_client
    from ..models import Conversation, Message

    params = json.loads(a.params_json or "{}")
    resultado = json.loads(a.result_json or "{}")
    final = await esperar_resultado(params.get("tool", ""), params.get("args", {}), resultado)
    try:
        texto = await maas_client.chat_completion(messages=[
            {"role": "system", "content": _PROMPT_SEGUIMIENTO},
            {"role": "user", "content": json.dumps(final, ensure_ascii=False, default=str)[:12000]},
        ], temperature=0.2)
    except Exception as e:  # noqa: BLE001 — sin modelo igual hay que avisar cómo terminó
        logger.warning("api_tools: seguimiento sin LLM: %s", e)
        texto = ""
    texto = (texto or "").strip() or _texto_de_respaldo(final)

    cid = params.get("conversation_id")
    conv = db.get(Conversation, cid) if cid else None
    if conv is not None and conv.user_id == a.user_id:
        db.add(Message(conversation_id=conv.id, role="assistant", content=texto))
        conv.updated_at = datetime.now(UTC)
        db.commit()
    return texto


# --- Tarjetas al recargar la conversación --------------------------------------
#
# Como las cotizaciones: la tarjeta de aprobación vivía sólo en el evento del
# stream y al reabrir el chat quedaba una línea "Pendiente de aprobación" sin
# botón. La propuesta se cuelga del mensaje del turno y se redibuja con su
# estado actual, así una pendiente se puede aprobar después.

def vincular_al_mensaje(db, action_ids: list[int], message_id: int) -> None:
    from ..models import ProposedAction

    for a in db.query(ProposedAction).filter(ProposedAction.id.in_(action_ids)).all():
        params = json.loads(a.params_json or "{}")
        params["message_id"] = message_id
        a.params_json = json.dumps(params, ensure_ascii=False)
    db.commit()


def tarjeta(a) -> dict:
    """La misma forma que el evento `approval` del stream, más el estado."""
    params = json.loads(a.params_json or "{}")
    tool, args = params.get("tool", ""), params.get("args", {})
    try:
        titulo, lineas = _resumen(tool, args)
    except (KeyError, TypeError):
        titulo, lineas = a.target_name or tool, []
    resultado = json.loads(a.result_json) if a.result_json else None
    return {"type": "approval", "action_id": a.id, "title": titulo, "lines": lineas,
            "status": a.status, "result": resultado}


def tarjetas_por_mensaje(db, conversation_id: int, user_id: int) -> dict[int, list[dict]]:
    from ..models import ProposedAction

    out: dict[int, list[dict]] = {}
    filas = (db.query(ProposedAction)
             .filter(ProposedAction.user_id == user_id, ProposedAction.kind.like("api_%"))
             .order_by(ProposedAction.id).all())
    for a in filas:
        params = json.loads(a.params_json or "{}")
        if params.get("conversation_id") == conversation_id and params.get("message_id"):
            out.setdefault(params["message_id"], []).append(tarjeta(a))
    return out
