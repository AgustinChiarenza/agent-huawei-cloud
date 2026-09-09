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

from ..quote_pricing import PERIOD_MONTH, PERIOD_YEAR, VOLUME_TYPES
from ..quote_service import EIP_TYPES, OS_SUFFIX, Disk, EcsQuoteRequest, QuoteError, quote_ecs

logger = logging.getLogger(__name__)

COTIZAR_ECS = "cotizar_ecs"

_DISK_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string", "enum": sorted(VOLUME_TYPES),
            "description": "Tipo de disco EVS. Cada tipo cuesta distinto por GB.",
        },
        "size_gb": {"type": "integer", "minimum": 1},
    },
    "required": ["type", "size_gb"],
}

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "region": {"type": "string", "description": "Región de Huawei, ej. la-south-2"},
        "flavor": {"type": "string", "description": "Flavor de la ECS, ej. s6.large.2. "
                                                    "Si no lo sabés, buscalo con ecs_list_flavors."},
        "qty": {"type": "integer", "minimum": 1, "default": 1},
        "os_type": {"type": "string", "enum": sorted(OS_SUFFIX), "default": "linux"},
        "system_disk": dict(_DISK_SCHEMA, description=(
            "Disco de sistema. OBLIGATORIO: el tipo cambia el precio, así que no "
            "lo asumas — si el usuario no lo dijo, preguntáselo."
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
    "required": ["region", "flavor", "system_disk"],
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
                "y con el motivo: no valen cero."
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
        req = _a_request(args)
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
    return {"ok": True, "result": _a_dict(result)}


def _a_request(args: dict) -> EcsQuoteRequest:
    sd = args.get("system_disk") or {}
    if not sd.get("type") or not sd.get("size_gb"):
        raise QuoteError(
            "falta el disco de sistema (type y size_gb). El tipo cambia el precio: "
            f"preguntale al usuario cuál quiere entre {', '.join(sorted(VOLUME_TYPES))}."
        )
    return EcsQuoteRequest(
        region=args.get("region", ""),
        flavor=args.get("flavor", ""),
        system_disk=Disk(sd["type"], int(sd["size_gb"])),
        qty=int(args.get("qty") or 1),
        os_type=args.get("os_type") or "linux",
        data_disks=[Disk(d["type"], int(d["size_gb"])) for d in (args.get("data_disks") or [])],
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
