"""Tools que ejecuta la app, no el MCP.

`agent/tools.py` publica el catálogo del MCP —inventario, métricas, billing—.
Pero cotizar no es una consulta a Huawei: es lógica de esta app (arma el
paquete, elige la fuente de precio, arma el Excel). Vive acá y se enchufa en el
mismo `ejecutar` del loop, antes de que la llamada salga hacia el MCP.

El JSON Schema de abajo es lo único que el modelo va a leer, así que las dos
reglas del dominio están escritas ahí y no sólo en el código: si el schema no
dice que la EIP es opcional, el modelo va a inventarle una a cada cotización.
"""
from __future__ import annotations

import logging
from typing import Any

from .. import flavor_resolver
from ..flavor_resolver import FlavorError
from ..quote_pricing import PERIOD_MONTH, PERIOD_YEAR, VOLUME_TYPES
from ..quote_service import (
    DEFAULT_DISK_TYPE,
    DEFAULT_SYSTEM_DISK_GB,
    EIP_TYPES,
    OS_SUFFIX,
    Disk,
    EcsQuoteRequest,
    QuoteError,
    quote_ecs,
)

logger = logging.getLogger(__name__)

COTIZAR_ECS = "cotizar_ecs"

_DISK_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "description": (
                "Tipo de disco EVS. Cada tipo cuesta distinto por GB. Acepta el "
                f"código ({', '.join(sorted(VOLUME_TYPES))}) o como se dice "
                "hablando ('general purpose', 'high io', 'sata'). Si el usuario "
                "no dijo ninguno, OMITILO: se usa disco de propósito general "
                "(GPSSD), que es el criterio por defecto. Sólo poné otro si lo pidió."
            ),
        },
        "size_gb": {"type": "integer", "minimum": 1},
    },
    "required": ["size_gb"],
}

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "region": {"type": "string", "description": "Región de Huawei, ej. la-south-2"},
        "flavor": {
            "type": "string",
            "description": (
                "Código del flavor, ej. s6.large.2. Usalo SÓLO si el usuario "
                "nombró un flavor concreto. Si habló de vCPU y RAM ('4 vCPU con "
                "2 GB'), NO lo adivines: mandá vcpus y ram_gb y la tool elige el "
                "más barato que cumpla."
            ),
        },
        "vcpus": {
            "type": "integer", "minimum": 1,
            "description": (
                "Cantidad de vCPU pedidas. Alternativa a `flavor`: con vcpus + "
                "ram_gb la tool busca el flavor de cómputo general más barato de "
                "la región que cumpla, y te dice cuál eligió y por qué."
            ),
        },
        "ram_gb": {
            "type": "number", "minimum": 0.5,
            "description": "Memoria pedida en GB. Va junto con vcpus.",
        },
        "qty": {"type": "integer", "minimum": 1, "default": 1},
        "os_type": {"type": "string", "enum": sorted(OS_SUFFIX), "default": "linux"},
        "system_disk": dict(_DISK_SCHEMA, description=(
            "Disco de sistema. Si el usuario dijo un tamaño ('40gb de disco'), "
            "poné ese size_gb y omití el type. Si no dijo nada de disco, omitilo "
            "entero: se cotizan 40 GB de propósito general."
        )),
        "data_disks": {"type": "array", "items": _DISK_SCHEMA, "default": [],
                       "description": "Discos de datos adicionales. Vacío si no pidió."},
        "eip_mbps": {
            "type": ["integer", "null"], "minimum": 1,
            "description": (
                "Ancho de banda de la IP elástica en Mbps. OMITILO (o null) si la "
                "ECS no necesita IP pública — es un caso normal y frecuente "
                "(backend detrás de un balanceador, worker en subred privada). "
                "No le agregues una EIP a quien no la pidió: infla la cotización."
            ),
        },
        "eip_type": {"type": "string", "enum": sorted(EIP_TYPES), "default": "5_bgp"},
        "billing_mode": {
            "type": "string", "enum": ["on_demand", "prepaid", "reserved"],
            "default": "on_demand",
        },
        "period_type": {"type": ["integer", "null"], "enum": [PERIOD_MONTH, PERIOD_YEAR, None],
                        "description": f"Sólo con prepaid: {PERIOD_MONTH}=mensual, {PERIOD_YEAR}=anual."},
        "period_num": {"type": "integer", "minimum": 1, "default": 1},
    },
    # Ni `flavor` ni `system_disk` son obligatorios: se puede pedir por vCPU/RAM,
    # y el disco tiene tipo por defecto. Lo único sin default es la región.
    "required": ["region"],
}


def definiciones() -> list[dict]:
    """Definiciones en formato de function calling, para sumar al catálogo."""
    return [{
        "type": "function",
        "function": {
            "name": COTIZAR_ECS,
            "description": (
                "Cotiza el costo mensual de una o más ECS de Huawei Cloud, como paquete: "
                "compute + disco de sistema + discos de datos + IP elástica opcional. "
                "Usa el rating de BSS si hay credenciales conectadas (precio real de la "
                "cuenta) y el catálogo de lista si no. Devuelve el detalle por línea y el "
                "total por moneda. Las líneas que no se pudieron cotizar vuelven sin precio "
                "y con el motivo: no valen cero.\n\n"
                "Entiende pedidos hablados: 'che cotizame 3 ECS 2gb 4vCPU con 40gb de disco "
                "cada una' se traduce a qty=3, ram_gb=2, vcpus=4, system_disk.size_gb=40 "
                "(sin type, que toma el default). Reglas de criterio, aplicalas sin "
                "preguntar:\n"
                "1. Si habla de vCPU y RAM en vez de un flavor, mandá vcpus y ram_gb: la "
                "tool elige el más barato de cómputo general que cumpla. No inventes un "
                "código de flavor.\n"
                "2. Disco sin tipo = propósito general (GPSSD). No preguntes por el tipo.\n"
                "3. Sin IP pública salvo que la pida. Es lo normal, no un olvido.\n"
                "4. Los tamaños son POR MÁQUINA: '3 ECS con 40gb cada una' es qty=3 y "
                "size_gb=40, no 120.\n"
                "Cuando la respuesta traiga `flavor_elegido`, decí qué flavor salió y "
                "contra qué compitió — sobre todo si había uno más barato descartado por "
                "ser burstable: eso el que cotiza lo tiene que saber."
            ),
            "parameters": _SCHEMA,
        },
    }]


def es_local(nombre: str) -> bool:
    return nombre == COTIZAR_ECS


async def ejecutar(nombre: str, args: dict) -> dict:
    """Ejecuta una tool local. Misma forma de retorno que `mcp_client.call_tool`."""
    if nombre != COTIZAR_ECS:
        return {"ok": False, "error": f"tool local desconocida: {nombre}"}
    import asyncio
    try:
        flavor, notas_flavor = await asyncio.to_thread(_resolver_flavor, args)
    except FlavorError as e:
        return {"ok": False, "error": str(e)}
    try:
        req = _a_request(args, flavor)
    except QuoteError as e:
        # Un pedido mal armado es información para el modelo, no una falla: con
        # el motivo puede volver a pedir el dato que falta y reintentar.
        return {"ok": False, "error": str(e)}
    except (TypeError, ValueError) as e:
        return {"ok": False, "error": f"argumentos inválidos: {e}"}

    try:
        result = await asyncio.to_thread(quote_ecs, req, None, True)
    except QuoteError as e:
        return {"ok": False, "error": str(e)}
    salida = _a_dict(result)
    if notas_flavor:
        # Que el modelo pueda decir POR QUE eligio ese flavor y que descarto:
        # "el mas barato" sin mostrar contra que compitio no se puede defender.
        salida["flavor_elegido"] = notas_flavor
    return {"ok": True, "result": salida}


def _resolver_flavor(args: dict) -> tuple[str | None, dict | None]:
    """Si vinieron vcpus/ram_gb en vez de flavor, elige el mas barato que cumpla."""
    if args.get("flavor"):
        return args["flavor"], None
    vcpus, ram = args.get("vcpus"), args.get("ram_gb")
    if not vcpus or not ram:
        raise FlavorError(
            "falta el flavor. Pasá `flavor` si el usuario nombró uno, o `vcpus` "
            "y `ram_gb` si habló de CPU y memoria."
        )
    r = flavor_resolver.resolve(
        region=args.get("region", ""), vcpus=int(vcpus), ram_gb=float(ram),
        os_type=args.get("os_type") or "linux",
    )
    if r.elegido is None or r.elegido.flavor is None:
        raise FlavorError("; ".join(r.notas) or "no se encontró un flavor que cumpla")

    def breve(c) -> dict:
        d = {"flavor": c.flavor.name, "vcpus": c.flavor.vcpus,
             "ram_gb": round(c.flavor.ram_gb, 2), "hourly": c.hourly}
        if c.flavor.salvedad:
            d["salvedad"] = c.flavor.salvedad
        return d

    return r.elegido.flavor.name, {
        "elegido": breve(r.elegido),
        "criterio": "el más barato entre los de cómputo general que cumplen "
                    "los vCPU y la RAM pedidos",
        "alternativas": [breve(c) for c in r.alternativas],
        "descartados_por_familia": [breve(c) for c in r.descartados],
        "coincidencia_exacta": r.exacto,
        "notas": r.notas,
    }


def _a_request(args: dict, flavor: str | None = None) -> EcsQuoteRequest:
    sd = args.get("system_disk") or {}
    # El tamaño tiene default y el tipo tambien: pedir "3 ECS de 4 vCPU" sin
    # hablar de disco es un pedido completo, no uno al que le falta un dato.
    return EcsQuoteRequest(
        region=args.get("region", ""),
        flavor=flavor or args.get("flavor", ""),
        system_disk=Disk(sd.get("type") or DEFAULT_DISK_TYPE,
                         int(sd.get("size_gb") or DEFAULT_SYSTEM_DISK_GB)),
        qty=int(args.get("qty") or 1),
        os_type=args.get("os_type") or "linux",
        data_disks=[Disk(d.get("type") or DEFAULT_DISK_TYPE, int(d["size_gb"]))
                    for d in (args.get("data_disks") or [])],
        eip_mbps=args.get("eip_mbps"),
        eip_type=args.get("eip_type") or "5_bgp",
        billing_mode=args.get("billing_mode") or "on_demand",
        period_type=args.get("period_type"),
        period_num=int(args.get("period_num") or 1),
    )


def _a_dict(result) -> dict:
    """Forma compacta para el modelo: lo que necesita para redactar la respuesta,
    sin los campos internos del dataclass."""
    return {
        "lines": [{
            "servicio": ln.kind, "detalle": ln.label, "spec": ln.spec,
            "cantidad": ln.qty, "tamaño": ln.size,
            "subtotal_mensual": ln.amount, "moneda": ln.currency,
            "fuente": ln.source, "sin_precio_porque": ln.error,
        } for ln in result.lines],
        "totales_por_moneda": result.totals,
        "modo": result.billing_mode,
        "fuente": result.source,
        "avisos": result.warnings,
    }
