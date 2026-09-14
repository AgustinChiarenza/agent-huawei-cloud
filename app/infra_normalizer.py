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


def _parsear_ec2(text: str) -> list[dict]:
    """Extrae instancias EC2 de tablas o bullet points."""
    items = []
    # Buscar tipos de instancia conocidos en el texto.
    for match in re.finditer(r'\b(t3a?\.\w+|t4g\.\w+|m5\.\w+|r5[b]?\.\w+|c?5\.\w+)\b',
                             text, re.IGNORECASE):
        inst_type = match.group(1).lower()
        spec = _AWS_INSTANCE_SPECS.get(inst_type)
        if spec is None:
            continue
        vcpus, ram_gb, burstable = spec
        # Determinar OS por contexto (Windows/Linux).
        window = re.search(r'windows', text[max(0, match.start()-80):match.end()+80],
                           re.IGNORECASE)
        os_type = "windows" if window else "linux"
        items.append({
            "kind": "ecs",
            "vcpus": vcpus,
            "ram_gb": ram_gb,
            "os_type": os_type,
            "spec": inst_type,
            "burstable": burstable,
        })
    # Deduplicar por (spec, os_type) y contar qty.
    unicos: dict[str, dict] = {}
    for it in items:
        key = f"{it['spec']}:{it['os_type']}"
        if key in unicos:
            unicos[key]["qty"] += 1
        else:
            unicos[key] = {**it, "qty": 1}
    return list(unicos.values())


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
    gb_match = re.search(r'(\d[\d,]*)\s*GB.*(?:S3|storage|almacen)', text, re.IGNORECASE)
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
    if has_lambda or func_match:
        funcs = int(func_match.group(1)) if func_match else 0
        inv = float(inv_match.group(1)) if inv_match else 0
        label = f"Lambda {funcs} funciones"
        if inv > 0:
            label += f", {inv}M invocaciones"
        items.append({
            "kind": "functiongraph",
            "source_cost": 35.0,  # estimate — BSS no ratea FunctionGraph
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
        "source_cost": 55.0,  # estimate — BSS no ratea DataArts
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
        lineas.append(f"[{i}] {label}")
        lineas.append(f"    → {', '.join(parts)}")
        if it.get("burstable"):
            lineas.append("    → Burstable. Equivalente Huawei: t7.large.2")
        lineas.append("")
    lineas.extend([
        "NOTA: Tráfico interno (Lambda↔S3 misma región, EC2→Internet mínimo) NO se cotiza.",
        "      Los ECS son burstable (t3/t3a) — NO usar flavors dedicados x0 a menos que",
        "      el usuario lo pida explícitamente.",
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
