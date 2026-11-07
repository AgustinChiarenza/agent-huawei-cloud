"""Normaliza un análisis de infra de AWS a items estructurados para cotizar_factura.

El agente recibe el texto extraído de un archivo (PDF, TXT, Excel) y lo pasa a
cotizar_factura. Si el archivo es un análisis de infra de AWS, el modelo no
parsea bien las tablas y se equivoca: elige flavors dedicados caros en vez de
burstable, manda tipos de disco de AWS (gp3) en vez de Huawei (GPSSD), etc.

Esta capa se ejecuta en /api/extract después de extraer el texto. Detecta si
es un análisis de infra, parsea cada sección, mapea los recursos a su
equivalente de Huawei con el kind correcto, y devuelve un resumen estructurado
que se appenda al texto. El agente recibe ambos: el texto original (contexto)
y el resumen normalizado (instrucción directa con los kinds y specs correctos).
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# Mapeo de tipos de instancia de AWS a (vCPU, RAM GB, burstable)
_AWS_INSTANCE_SPECS: dict[str, tuple[int, float, bool]] = {
    "t3.nano": (2, 0.5, True), "t3.micro": (2, 1.0, True),
    "t3.small": (2, 2.0, True), "t3.medium": (2, 4.0, True),
    "t3.large": (2, 8.0, True), "t3.xlarge": (4, 16.0, True),
    "t3.2xlarge": (8, 32.0, True),
    "t3a.nano": (2, 0.5, True), "t3a.micro": (2, 1.0, True),
    "t3a.small": (2, 2.0, True), "t3a.medium": (2, 4.0, True),
    "t3a.large": (2, 8.0, True), "t3a.xlarge": (4, 16.0, True),
    "t3a.2xlarge": (8, 32.0, True),
    "t4g.nano": (2, 0.5, True), "t4g.micro": (2, 1.0, True),
    "t4g.small": (2, 2.0, True), "t4g.medium": (2, 4.0, True),
    "t4g.large": (2, 8.0, True), "t4g.xlarge": (4, 16.0, True),
    "m5.large": (2, 8.0, False), "m5.xlarge": (4, 16.0, False),
    "m5.2xlarge": (8, 32.0, False), "m5.4xlarge": (16, 64.0, False),
    "r5.large": (2, 16.0, False), "r5.xlarge": (4, 32.0, False),
    "c5.large": (2, 4.0, False), "c5.xlarge": (4, 8.0, False),
}

# Instancias con GPU. Van aparte porque el flag que importa no es burstable
# sino la GPU: sin esto, una g4dn.xlarge ni siquiera entraba al regex de
# `_parsear_ec2` y el ítem más caro del documento no aparecía en la lista
# normalizada —en el costeo de un piloto real eran USD 400 de USD 552—.
_AWS_GPU_SPECS: dict[str, tuple[int, float]] = {
    "g4dn.xlarge": (4, 16.0), "g4dn.2xlarge": (8, 32.0),
    "g4dn.4xlarge": (16, 64.0), "g4dn.8xlarge": (32, 128.0),
    "g4dn.12xlarge": (48, 192.0), "g4dn.16xlarge": (64, 256.0),
    "g5.xlarge": (4, 16.0), "g5.2xlarge": (8, 32.0),
    "g5.4xlarge": (16, 64.0), "g5.8xlarge": (32, 128.0),
    "g5.12xlarge": (48, 192.0), "g5.16xlarge": (64, 256.0),
    "g6.xlarge": (4, 16.0), "g6.2xlarge": (8, 32.0),
    "g6.4xlarge": (16, 64.0), "g6.8xlarge": (32, 128.0),
    "p3.2xlarge": (8, 61.0), "p3.8xlarge": (32, 244.0),
    "p3.16xlarge": (64, 488.0),
    "p4d.24xlarge": (96, 1152.0), "p5.48xlarge": (192, 2048.0),
    "inf1.xlarge": (4, 8.0), "inf1.2xlarge": (8, 16.0),
    "inf2.xlarge": (4, 16.0), "inf2.8xlarge": (32, 128.0),
    "trn1.2xlarge": (8, 32.0), "trn1.32xlarge": (128, 512.0),
}

# Mapeo de tipos de disco de AWS a Huawei
_AWS_DISK_MAP: dict[str, str] = {
    "gp3": "GPSSD", "gp2": "GPSSD",
    "io1": "SSD", "io2": "SSD",
    "st1": "SAS", "sc1": "SATA",
}


def _es_analisis_infra(text: str) -> bool:
    """Detecta si el texto es un análisis de infra (AWS u otra nube)."""
    markers = [
        "INFRAESTRUCTURA", "EC2", "EBS", "S3", "Lambda",
        "Transit Gateway", "ALB", "VPC Endpoint",
        "Athena", "Glue", "RDS",
    ]
    upper = text.upper()
    hits = sum(1 for m in markers if m.upper() in upper)
    # Si tiene al menos 3 markers, probablemente es un análisis de infra.
    return hits >= 3


# Una cantidad escrita justo antes del tipo de instancia: "2x t3.medium",
# "2 × t3.medium", "3 instancias t3.medium", "2 nodos g4dn.xlarge". Es lo único
# que se acepta como cantidad; cualquier otra cosa vale 1.
# El `(?<![A-Za-z])` no es decorativo: sin él, "EC2 g4dn.xlarge" daba qty=2,
# porque el 2 del propio "EC2" quedaba pegado al tipo de instancia. En este
# documento eso duplicaba la GPU y el backend.
_QTY_ANTES = re.compile(
    r'(?<![A-Za-z])(\d{1,4})\s*(?:x|×|unidades?|instancias?|nodos?|servidores?|m[áa]quinas?|vms?)?\s*$',
    re.IGNORECASE,
)


def _parsear_ec2(text: str) -> list[dict]:
    """Extrae instancias EC2 de tablas o bullet points.

    La cantidad sale de un número escrito al lado del tipo, no de cuántas veces
    el tipo aparece en el texto. Contar menciones era el bug más caro de este
    módulo: un documento nombra `t3.medium` en la tabla y otra vez en la prosa
    que la justifica, y salían dos máquinas; `t3.small`, mencionada tres veces
    y sólo como alternativa descartada, salía como tres servidores a cotizar.
    Nada de eso daba error — la lista normalizada se le entrega al modelo como
    dato bueno, así que el número inventado llegaba al Excel.
    """
    specs = [(k, v[0], v[1], v[2], False) for k, v in _AWS_INSTANCE_SPECS.items()]
    specs += [(k, v[0], v[1], False, True) for k, v in _AWS_GPU_SPECS.items()]
    por_nombre = {k: (vc, ram, burst, gpu) for k, vc, ram, burst, gpu in specs}

    # Alternancia con los nombres exactos del mapeo, ordenados de más largo a
    # más corto para que `g4dn.12xlarge` gane sobre `g4dn.1`. El regex anterior
    # era por familia (`m5\.\w+`) y no incluía ninguna familia con GPU, así que
    # las instancias aceleradas eran invisibles.
    patron = re.compile(
        r'\b(' + "|".join(re.escape(n) for n in sorted(por_nombre, key=len, reverse=True)) + r')\b',
        re.IGNORECASE,
    )

    encontrados: dict[str, dict] = {}
    for match in patron.finditer(text):
        inst_type = match.group(1).lower()
        vcpus, ram_gb, burstable, gpu = por_nombre[inst_type]
        # OS por contexto (Windows/Linux).
        ventana = text[max(0, match.start() - 80):match.end() + 80]
        os_type = "windows" if re.search(r'windows', ventana, re.IGNORECASE) else "linux"

        antes = text[max(0, match.start() - 24):match.start()]
        m_qty = _QTY_ANTES.search(antes)
        qty = int(m_qty.group(1)) if m_qty else 1

        key = f"{inst_type}:{os_type}"
        it = encontrados.get(key)
        if it is None:
            encontrados[key] = {
                "kind": "ecs", "vcpus": vcpus, "ram_gb": ram_gb,
                "os_type": os_type, "spec": inst_type,
                "burstable": burstable, "gpu": gpu, "qty": qty,
                "qty_explicita": m_qty is not None,
            }
            continue
        # Misma instancia nombrada de nuevo. Si esta vez trae cantidad explícita
        # y la anterior no, la explícita manda; si las dos la traen, gana la
        # mayor, que es la que el documento declara en la tabla de capacidad.
        if m_qty is not None:
            it["qty"] = max(it["qty"], qty) if it["qty_explicita"] else qty
            it["qty_explicita"] = True

    for it in encontrados.values():
        it.pop("qty_explicita", None)
    return list(encontrados.values())


def _parsear_s3(text: str) -> list[dict]:
    """Extrae almacenamiento S3 (total TB o GB)."""
    items = []
    # Buscar "29.7 TB" o "29,7 TB" o "30.413 GB"
    tb_match = re.search(r'(\d+\.?\d*)\s*TB', text, re.IGNORECASE)
    if tb_match:
        tb = float(tb_match.group(1))
        gb = int(tb * 1024)
        items.append({"kind": "obs_storage", "size": gb, "label": f"S3 Standard {tb}TB"})
        return items
    # El número y la palabra S3/storage tienen que estar en el mismo renglón y
    # a menos de 60 caracteres. Con `.*` el regex cruzaba líneas enteras y
    # agarraba cualquier número: en un costeo real devolvió "S3 size=13" para
    # un bucket de 500 GB, tomando el 13 de otra tabla. Además se exige `hasta
    # N GB`/`N GB` con el token cerca, en cualquiera de los dos órdenes.
    # Sólo `S3` o `bucket`, no "storage" ni "almacenamiento" sueltos, y el
    # número después del token. Con los genéricos y el orden invertido el regex
    # tomaba "13 GB mensuales de almacenamiento" —una línea de logs— para un
    # bucket declarado en 500 GB.
    gb_match = re.search(r'(?:S3|bucket)[^\n]{0,60}?(\d[\d,]*)\s*GB', text, re.IGNORECASE)
    if gb_match:
        gb = int(gb_match.group(1).replace(",", ""))
        items.append({"kind": "obs_storage", "size": gb, "label": "S3 Standard"})
    return items


def _parsear_ebs(text: str) -> list[dict]:
    """Extrae volúmenes EBS (tipo y total GB)."""
    items = []
    # Buscar "3 volúmenes gp3" o "gp3" con "1,075 GB" o "1075 GB"
    for disk_type_aws, disk_type_hw in _AWS_DISK_MAP.items():
        if disk_type_aws not in text.lower():
            continue
        # Buscar el total de GB cerca del tipo de disco.
        gb_match = re.search(
            r'(?:total|capacidad.*total|total.*capacidad)[:\s]*(\d[\d,]*)\s*GB',
            text, re.IGNORECASE,
        )
        if not gb_match:
            # Buscar "1,075 GB" o "1075 GB" en el contexto del disco.
            gb_match = re.search(r'(\d[\d,]*)\s*GB', text, re.IGNORECASE)
        if gb_match:
            gb = int(gb_match.group(1).replace(",", ""))
            if gb > 10:  # filtrar falsos positivos chicos
                items.append({
                    "kind": "evs",
                    "spec": disk_type_hw,
                    "size": gb,
                    "label": f"EBS {disk_type_aws} → EVS {disk_type_hw}",
                })
                break
    return items


def _parsear_s3_egress(text: str) -> list[dict]:
    """Extrae tráfico de salida S3 → Internet."""
    items = []
    # Buscar "S3 → Internet" o "S3 -> Internet" con GB.
    egress_match = re.search(
        r'S3\s*[→\-]>?\s*Internet.*?(\d+\.?\d*)\s*GB',
        text, re.IGNORECASE | re.DOTALL,
    )
    if egress_match:
        gb = int(float(egress_match.group(1)))
        items.append({"kind": "obs_bw", "size": gb, "label": "S3 egress"})
        return items
    # Fallback: buscar "~530 GB" cerca de "Internet" o "egress".
    egress_match = re.search(r'~?(\d+\.?\d*)\s*GB.*(?:internet|egress|salida)',
                             text, re.IGNORECASE)
    if egress_match:
        gb = int(float(egress_match.group(1)))
        items.append({"kind": "obs_bw", "size": gb, "label": "S3 egress"})
    return items


def _parsear_tgw(text: str) -> list[dict]:
    """Extrae Transit Gateway (attachments y tráfico)."""
    items = []
    # Buscar "2 attachments" o "Transit Gateway"
    attach_match = re.search(r'(\d+)\s*attachments?', text, re.IGNORECASE)
    qty = int(attach_match.group(1)) if attach_match else 1
    # Buscar tráfico total "42.6 GB"
    traffic_match = re.search(r'(?:total|~)?\s*(\d+\.?\d*)\s*GB',
                              text, re.IGNORECASE)
    has_tgw = bool(re.search(r'transit gateway|tgw', text, re.IGNORECASE))
    if has_tgw or attach_match:
        items.append({"kind": "er", "qty": qty, "label": "Transit Gateway → Enterprise Router"})
        if traffic_match:
            gb = int(float(traffic_match.group(1)))
            items.append({"kind": "er_data", "size": gb, "label": "ER tráfico"})
    return items


def _parsear_alb(text: str) -> list[dict]:
    """Extrae Load Balancers (ALB/NLB)."""
    items = []
    # Buscar "2 ALB" o tabla con ALB.
    alb_count = len(re.findall(r'\bALB\b', text, re.IGNORECASE))
    # También buscar "Application" en tabla de load balancers.
    if alb_count == 0:
        alb_count = len(re.findall(r'Application.*(?:Internal|Active)',
                                   text, re.IGNORECASE))
    if alb_count > 0:
        # Los ALB suelen aparecer 2 veces (en tabla y en texto). Dividir por 2
        # si parece que está duplicado.
        qty = max(1, alb_count // 2) if alb_count > 1 else alb_count
        items.append({"kind": "elb", "qty": qty, "label": f"{qty}x ALB → ELB"})
    return items


def _parsear_vpcep(text: str) -> list[dict]:
    """Extrae VPC Endpoints."""
    items = []
    # Buscar "VPC Endpoint" o "VPC Endpoints" con servicios.
    vpcep_match = re.search(r'(\d+)\s*VPC\s*Endpoints?', text, re.IGNORECASE)
    if vpcep_match:
        qty = int(vpcep_match.group(1))
        items.append({"kind": "vpcep", "qty": qty, "label": f"{qty}x VPC Endpoint"})
        return items
    # Fallback: contar servicios mencionados (Athena, Glue, S3) como endpoints.
    if re.search(r'vpc.*endpoint', text, re.IGNORECASE):
        servicios = sum(1 for s in ["Athena", "Glue", "S3"]
                        if re.search(s, text, re.IGNORECASE))
        if servicios > 0:
            items.append({"kind": "vpcep", "qty": servicios, "label": "VPC Endpoints"})
    return items


def _parsear_lambda(text: str) -> list[dict]:
    """Extrae Lambda (funciones e invocaciones)."""
    items = []
    func_match = re.search(r'(\d+)\s*(?:funciones|functions)', text, re.IGNORECASE)
    inv_match = re.search(r'(\d+\.?\d*)\s*[Mm]\s*(?:invocaciones|invocations)', text, re.IGNORECASE)
    has_lambda = bool(re.search(r'lambda', text, re.IGNORECASE))
    funcs = int(func_match.group(1)) if func_match else 0
    inv = float(inv_match.group(1)) if inv_match else 0
    # Hace falta Lambda Y alguna magnitud. Con sólo `has_lambda` alcanzaba que
    # la palabra apareciera en cualquier parte para emitir "Lambda 0 funciones"
    # en un documento que no tiene Lambda: un ítem con cero de todo que el
    # modelo tiene que cotizar y no puede.
    if (has_lambda or func_match) and (funcs > 0 or inv > 0):
        label = f"Lambda {funcs} funciones"
        if inv > 0:
            label += f", {inv}M invocaciones"
        items.append({
            "kind": "functiongraph",
            "label": label,
        })
    return items


def _parsear_athena_glue(text: str) -> list[dict]:
    """Extrae Athena (queries) y Glue (tablas)."""
    items = []
    has_athena = bool(re.search(r'athena', text, re.IGNORECASE))
    has_glue = bool(re.search(r'glue', text, re.IGNORECASE))
    if not has_athena and not has_glue:
        return items
    queries_match = re.search(r'~?(\d[\d,]*)\s*(?:consultas|queries)', text, re.IGNORECASE)
    tablas_match = re.search(r'(\d[\d,]*)\s*(?:tablas|tables)', text, re.IGNORECASE)
    queries = int(queries_match.group(1).replace(",", "")) if queries_match else 0
    tablas = int(tablas_match.group(1).replace(",", "")) if tablas_match else 0
    label_parts = []
    if has_athena and queries:
        label_parts.append(f"Athena {queries:,} queries")
    if has_glue and tablas:
        label_parts.append(f"Glue {tablas:,} tablas")
    label = " + ".join(label_parts) or "Athena/Glue"
    items.append({
        "kind": "dataarts",
        "label": label,
    })
    return items


def _formatear_items(items: list[dict]) -> str:
    """Formatea la lista de items como texto estructurado para el agente."""
    if not items:
        return ""
    lineas = [
        "═══ INFRAESTRUCTURA NORMALIZADA — items para cotizar_factura ═══",
        "",
    ]
    for i, it in enumerate(items, 1):
        kind = it["kind"]
        label = it.get("label", kind)
        parts = [f"kind={kind}"]
        for key in ("qty", "size", "spec", "vcpus", "ram_gb", "os_type", "source_cost"):
            if key in it:
                parts.append(f"{key}={it[key]}")
        if it.get("gpu"):
            parts.append("gpu=True")
        lineas.append(f"[{i}] {label}")
        lineas.append(f"    → {', '.join(parts)}")
        if it.get("gpu"):
            # Va antes del aviso de burstable y manda sobre la nota general de
            # "los ECS van a Flexus x0" del pie: un pedido con GPU no va a x0.
            lineas.append("    → GPU. Mandá gpu=True en el item: el flavor sale de "
                          "las familias G6/P2s/Pi2, NO de Flexus x0.")
        if it.get("burstable"):
            lineas.append("    → Burstable. Equivalente Huawei: Flexus x0 (ej: x0.2u.4g)")
        lineas.append("")
    lineas.append(
        "NOTA: Tráfico interno (Lambda↔S3 misma región, EC2→Internet mínimo) NO se cotiza.")
    # Antes esta línea era incondicional y contradecía al ítem con GPU que está
    # tres renglones más arriba.
    if any(it.get("gpu") for it in items):
        lineas.append("      Los ECS SIN GPU van a flavors Flexus x0 (NO flavors T como "
                      "t6/t7). Los que tienen gpu=True van a G6/P2s/Pi2.")
    else:
        lineas.append("      Los ECS van a flavors Flexus x0 (NO flavors T como t6/t7).")
    lineas.extend([
        "      Las cantidades salen del documento. Si un recurso del documento no "
        "figura acá, cotizalo igual leyendo el texto.",
        "═══════════════════════════════════════════════════════════════",
    ])
    return "\n".join(lineas)


def normalize(text: str) -> str | None:
    """Normaliza un análisis de infra a items estructurados para cotizar_factura.

    Devuelve un texto con la lista de items ya mapeados a kinds de Huawei,
    o None si no reconoce el formato (no es un análisis de infra).
    """
    if not text or len(text) < 50:
        return None
    if not _es_analisis_infra(text):
        return None

    items: list[dict] = []
    items.extend(_parsear_ec2(text))
    items.extend(_parsear_s3(text))
    items.extend(_parsear_ebs(text))
    items.extend(_parsear_s3_egress(text))
    items.extend(_parsear_tgw(text))
    items.extend(_parsear_alb(text))
    items.extend(_parsear_vpcep(text))
    items.extend(_parsear_lambda(text))
    items.extend(_parsear_athena_glue(text))

    if not items:
        return None

    resultado = _formatear_items(items)
    logger.info("infra_normalizer: %d items detectados", len(items))
    return resultado
