"""Export de una cotización a Excel con la forma exacta del export de la
calculadora pública de Huawei (Price Calculator → Export).

El usuario recibe de Huawei planillas con ese layout y quiere que las nuestras
se lean igual: título en banda azul, cabecera gris, una fila por producto con
su subtotal en rojo y, debajo, las sub-líneas en gris claro con el detalle;
al pie "Total Price" y la leyenda de "for reference only". Se copian anchos de
columna, altos de fila, fuente, colores y formatos numéricos del export real
(`Pcnt MaaS.xlsx`, 2026-09-15). Lo que no está en la calculadora —fuente del
precio, horas/mes, líneas sin precio, costo de origen— se agrega sin romper
esa forma.

Tres decisiones que importan y que la calculadora resuelve peor:

- **Los totales van por moneda.** Si el paquete mezcla monedas, hay una fila de
  total por cada una. Sumar USD con CNY da un número que no significa nada.
- **Las líneas sin precio no valen 0.** Van al detalle con la celda vacía y el
  motivo escrito, y quedan fuera del total. Un 0 se suma y hace que la
  cotización parezca más barata de lo que es.
- **Se declara la fuente del precio.** BSS (con el descuento de la cuenta) o
  catálogo de lista: la misma configuración da distinto y el que recibe el
  Excel tiene que poder saber cuál está leyendo.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import UTC, datetime

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .quote_pricing import HOURS_PER_MONTH, PERIOD_MONTH, PERIOD_YEAR, QuoteLine, QuoteResult

# --- Estilo: calcado del export de la calculadora ---------------------------
# La calculadora usa 微软雅黑 (Microsoft YaHei). En Windows es la misma fuente
# con cualquiera de los dos nombres; en Mac Excel sustituye por la default.
_FONT = "Microsoft YaHei"
_AZUL_TITULO = "1874CD"
_GRIS_CABECERA = "DBDBDB"
_GRIS_SUBLINEA = "F5F5F5"
_TEXTO_SUBLINEA = "8F8F8F"
_ROJO_TOTAL = "CD2626"
_VERDE_DESCUENTO = "00CD00"

_F_TITULO = Font(name=_FONT, size=14, color="FFFFF0")
_F_NORMAL = Font(name=_FONT, size=12)
_F_NEGRITA = Font(name=_FONT, size=12, bold=True)
_F_SUB = Font(name=_FONT, size=12, color=_TEXTO_SUBLINEA)
_F_ROJO = Font(name=_FONT, size=12, color=_ROJO_TOTAL)
_F_VERDE = Font(name=_FONT, size=12, color=_VERDE_DESCUENTO)

_FILL_TITULO = PatternFill("solid", fgColor=_AZUL_TITULO)
_FILL_CABECERA = PatternFill("solid", fgColor=_GRIS_CABECERA)
_FILL_SUB = PatternFill("solid", fgColor=_GRIS_SUBLINEA)

# La calculadora dibuja los bordes en blanco: separan sin que se vean líneas.
_LADO = Side(style="thin", color="FFFFFF")
_BORDE_LR = Border(left=_LADO, right=_LADO)
_BORDE_R = Border(right=_LADO)
_BORDE_LRB = Border(left=_LADO, right=_LADO, bottom=_LADO)

_IZQ = Alignment(horizontal="left", vertical="center", wrap_text=True)
_DER = Alignment(horizontal="right", vertical="center", wrap_text=True)
_CENTRO = Alignment(horizontal="center", vertical="center", wrap_text=True)

_NUM = "#,##0.00"
_NUM_LARGO = "#,##0.00######"   # sub-líneas y totales: hasta 8 decimales, como la calculadora

_ALTO_TITULO = 50
_ALTO_CABECERA = 50
_ALTO_PRODUCTO = 40
_ALTO_TOTAL = 40
_ALTO_SIMPLIFICADO = 100

_LEYENDA = ("The preceding price is for reference only and may vary from the "
            "final price in your bill")

# --- Etiquetas -----------------------------------------------------------------
_KIND_LABEL = {"ecs": "ECS", "evs": "EVS", "eip": "EIP", "eip_bw": "EIP Bandwidth",
               "windows_license": "Windows License",
               "obs_storage": "OBS", "obs_bw": "OBS Outbound Traffic",
               "nat": "NAT Gateway", "nat_data": "NAT Gateway Data",
               "vpcep": "VPC Endpoint", "vpcep_data": "VPC Endpoint Data",
               "er": "Enterprise Router", "er_data": "Enterprise Router Data",
               "rds": "RDS", "rds_storage": "RDS Storage",
               "elb": "ELB", "elb_data": "ELB Data",
               "cce": "CCE", "cbr": "CBR", "vpn": "VPN", "vpn_gateway": "VPN Gateway",
               "functiongraph": "FunctionGraph", "dataarts": "DataArts Studio",
               "dcs": "DCS", "dds": "DDS", "dms_kafka": "DMS for Kafka",
               "dms_rabbitmq": "DMS for RabbitMQ", "sfs": "SFS Turbo", "waf": "WAF",
               "waf_dedicated": "WAF Dedicated", "apig": "API Gateway",
               "modelarts": "ModelArts", "gaussdb": "GaussDB", "geminidb": "GeminiDB",
               "css": "Cloud Search Service",
               "css_storage": "Cloud Search Storage",
               "taurusdb": "TaurusDB", "taurusdb_storage": "TaurusDB Storage",
               "mariadb": "RDS for MariaDB",
               "mariadb_storage": "RDS for MariaDB Storage",
               "esw": "Enterprise Switch",
               "dws": "DWS", "dws_storage": "DWS Storage",
               "rds_proxy": "RDS Proxy", "cse": "Cloud Service Engine",
               "nat_private": "Private NAT Gateway", "mas": "MAS",
               "ga_accelerator": "Global Accelerator Instance",
               "dds_storage": "DDS Storage",
               "gaussdb_storage": "GaussDB Storage",
               "geminidb_storage": "GeminiDB Storage",
               "modelarts_storage": "ModelArts Storage",
               "workspace_storage": "Workspace Storage",
               "evs_snapshot": "EVS Snapshot",
               "dis": "DIS", "dli": "DLI", "lts": "LTS",
               "kms": "KMS", "mrs": "MRS", "drs": "DRS", "cdn": "CDN",
               "ga": "Global Accelerator", "workspace": "Workspace", "eg": "EventGrid",
               "hss": "HSS", "sdrs": "SDRS", "apm": "APM", "cdm": "CDM", "cfw": "CFW",
               "servicestage": "ServiceStage", "image_rec": "Image Recognition",
               "cbs": "CBS", "ddm": "DDM", "vod": "VOD", "des": "DES",
               "passthrough": "Not quoted"}
_KIND_UNIT = {"evs": "GB", "eip_bw": "Mbps", "obs_storage": "GB", "obs_bw": "GB",
              "nat_data": "GB", "vpcep_data": "GB", "er_data": "GB",
              "rds_storage": "GB", "elb_data": "GB", "sfs": "GB", "cbr": "GB",
              "dli": "GB", "lts": "GB", "cdn": "GB", "ga": "GB", "vod": "GB"}

_MODE_LABEL = {
    "on_demand": "Pay-per-use",
    "prepaid": "Yearly/Monthly",
    "reserved": "Reserved Instance",
    # El spot no es un precio de Huawei sino el on-demand con descuento (ver
    # SPOT_DISCOUNT): el rótulo lo dice para que no se lea como precio cotizado.
    "spot": "Spot (estimated)",
    "mixed": "Mixed",
}
_PERIOD_LABEL = {PERIOD_MONTH: "month", PERIOD_YEAR: "year"}

_SOURCE_LABEL = {
    "bss": "BSS rating (account price, contract discount applied)",
    # Snapshot local de los ratings de BSS de la cuenta: precio de cuenta a la
    # fecha del scrape, sin rating en vivo y sin el precio de lista al lado.
    "catalog_db": "Local BSS catalog snapshot (account price at scrape time, no live rating)",
    "catalog": "Offline list catalog (no account discount)",
    "cloud_bill": "Cloud bill (passthrough — no Huawei rating)",
    "mixed": "Mixed (see the source of each line)",
}

# Nombre comercial de la región, como lo escribe la calculadora.
_REGION_LABEL = {
    "la-south-2": "LA-Santiago", "sa-brazil-1": "LA-Sao Paulo1",
    "la-north-2": "LA-Mexico City2", "na-mexico-1": "LA-Mexico City1",
    "sa-peru-1": "LA-Lima1", "sa-chile-1": "LA-Santiago",
    "ap-southeast-1": "CN-Hong Kong", "ap-southeast-3": "AP-Singapore",
    "ap-southeast-2": "AP-Bangkok", "af-south-1": "AF-Johannesburg",
    "eu-west-101": "EU-Dublin", "tr-west-1": "TR-Istanbul",
    "me-east-1": "ME-Riyadh", "cn-north-4": "CN North-Beijing4",
}


def _region_text(region: str) -> str:
    return _REGION_LABEL.get(region, region)


def _modo(result: QuoteResult, ln: QuoteLine | None = None) -> tuple[str, int | None, int]:
    """(billing_mode, period_type, period_num) de una línea: el suyo si el
    pricer lo dejó escrito, si no el de la cotización (snapshots viejos). En
    un inventario "mixed" la cotización no sabe cuál servidor es prepago; la
    línea sí."""
    if ln is not None and ln.billing_mode:
        return ln.billing_mode, ln.period_type, ln.period_num or 1
    return result.billing_mode, result.period_type, result.period_num or 1


def _periodo(result: QuoteResult, ln: QuoteLine | None = None) -> str:
    """Lo que compra una línea en este modo: "730 hours" en pago por uso, "1
    year" / "3 months" en prepago. El `amount` prepago es el total DEL PERIODO;
    escribirle "730 hours" al lado lo hace leer como un mensual que no es."""
    modo, period_type, n = _modo(result, ln)
    if modo == "prepaid" and period_type is not None:
        per = _PERIOD_LABEL.get(period_type, str(period_type))
        return f"{n} {per}" + ("s" if n != 1 else "")
    return f"{HOURS_PER_MONTH} hours"


def _mode_text(result: QuoteResult, ln: QuoteLine | None = None) -> str:
    modo, period_type, _ = _modo(result, ln)
    txt = _MODE_LABEL.get(modo, modo)
    if modo == "prepaid" and period_type is not None:
        txt += f" ({_periodo(result, ln)})"
    return txt


def _moneda(result: QuoteResult) -> str:
    """La moneda que va en las cabeceras "(USD)". Con varias, la primera cotizada."""
    for totals in (result.quoted_totals, result.totals):
        if totals:
            return sorted(totals)[0]
    for ln in result.lines:
        if ln.currency:
            return ln.currency
    return "USD"


def _nota(ln: QuoteLine) -> str:
    return " · ".join(p for p in (ln.note, ln.error) if p)


_NOTA_MAX = 140


def _corta(nota: str) -> str:
    """Primera oración de la nota, acotada: lo que entra en una fila prolija.

    El resolver de flavors escribe tres veces "t7.x is cheaper … but was not
    chosen: burstable …"; en la celda va la primera y el resto en comentario.
    """
    if not nota:
        return nota
    primera = nota.split(" · ")[0].strip()
    if len(primera) > _NOTA_MAX:
        # El "…" del corte ya dice que sigue; sumarle " (…)" lo duplicaba.
        return primera[:_NOTA_MAX - 1].rstrip() + "…"
    if primera != nota.strip():
        primera += " (…)"
    return primera


# Servicios que se cobran por consumo (tráfico, requests), no por tiempo: no
# llevan "730 hours" al lado.
_KINDS_POR_CONSUMO = {"obs_bw", "dli", "cdn", "ga", "vod", "eg", "image_rec"}


def _detalle(ln: QuoteLine, periodo: str) -> str:
    """Descripción de una sub-línea: spec, tamaño y periodo, como la calculadora
    escribe "DeepSeek-V4-Pro | 100million tokens". El periodo sólo va en una
    línea con precio de Huawei: un costo de origen no compró 730 horas de nada."""
    partes = [ln.spec or _KIND_LABEL.get(ln.kind, ln.kind)]
    if ln.size is not None:
        unidad = _KIND_UNIT.get(ln.kind, "")
        partes.append(f"{ln.size} {unidad}".strip())
    if _precio_huawei(ln) and ln.kind not in _KINDS_POR_CONSUMO:
        partes.append(periodo)
    return " | ".join(partes)


# --- Agrupación en productos --------------------------------------------------
# La calculadora muestra un producto (ECS 1, MaaS 2) con sus sub-líneas. Acá:
# si la cotización es de una infra con servidores, el producto es el servidor
# y sus líneas son las sub-líneas; si es un paquete suelto, cada línea es un
# producto con una única sub-línea (que es donde se ve spec, tamaño y horas).


@dataclass
class _Producto:
    nombre: str          # "ECS 1"
    servicio: str        # "ECS"
    lineas: list[QuoteLine] = field(default_factory=list)

    @property
    def cotizado(self) -> bool:
        return any(_precio_huawei(ln) for ln in self.lineas)

    @property
    def status(self) -> str:
        if self.cotizado:
            return "QUOTED"
        return self.lineas[0].status or "" if self.lineas else ""

    @property
    def lineas_con_precio(self) -> list[QuoteLine]:
        """Las que suman al precio del producto. Un producto cotizado suma SÓLO
        sus precios de Huawei: si la ECS quedó passthrough (amount = costo de
        AWS) y el disco sí se cotizó, sumar los dos da un número en rojo que
        no es ni una cosa ni la otra."""
        if self.cotizado:
            return [ln for ln in self.lineas if _precio_huawei(ln)]
        return [ln for ln in self.lineas if ln.amount is not None]

    @property
    def qty(self) -> int:
        # Un servidor con 2 réplicas tiene todas sus líneas con qty=2; si las
        # líneas difieren (ECS ×2 + EIP ×1), la cantidad del producto es 1 y
        # cada sub-línea muestra la suya.
        qs = {ln.qty for ln in self.lineas}
        return qs.pop() if len(qs) == 1 else 1

    @property
    def moneda(self) -> str:
        for ln in self.lineas:
            if ln.currency:
                return ln.currency
        return ""

    @property
    def costo_origen(self) -> float:
        return round(sum(ln.source_cost for ln in self.lineas if ln.source_cost), 2)


def _precio_huawei(ln: QuoteLine) -> bool:
    """Una línea passthrough trae `amount` = costo de origen (para que la
    reconciliación cierre), pero eso NO es un precio de Huawei: en la planilla
    no puede ir en rojo al lado de los cotizados como si lo fuera."""
    return ln.amount is not None and (ln.status or "QUOTED") == "QUOTED"


_BILLING_SIN_PRECIO = {"PASSTHROUGH": "Source cost (not quoted)",
                       "NOT_COVERED": "Not covered (no mapping)"}


# Líneas que `build_lines` genera junto a la ECS de un paquete suelto (disco,
# IP, licencia): en la calculadora son parte de la misma configuración de ECS.
_ANEXOS_ECS = {"evs", "eip", "eip_bw", "windows_license"}


def _productos(result: QuoteResult) -> list[_Producto]:
    """Agrupa las líneas en productos como los muestra la calculadora.

    - Con `group` (un servidor de una infra, o la instancia de una factura), las
      líneas del mismo grupo van bajo un producto "ECS n" cuya descripción es el
      nombre del grupo.
    - Sin grupo, una ECS abre un producto y el disco/IP/licencia que la siguen
      se le pegan (es un paquete suelto de `quote_ecs`).
    - Cualquier otra línea suelta es su propio producto: "WAF 1", "LTS 1", …
    """
    productos: list[_Producto] = []
    por_grupo: dict[str, _Producto] = {}
    contador: dict[str, int] = {}
    ecs_abierta: _Producto | None = None

    def _nombre(servicio: str) -> str:
        contador[servicio] = contador.get(servicio, 0) + 1
        return f"{servicio} {contador[servicio]}"

    for ln in result.lines:
        if ln.group:
            ecs_abierta = None
            prod = por_grupo.get(ln.group)
            if prod is None:
                prod = _Producto(nombre=_nombre("ECS"), servicio=ln.group)
                por_grupo[ln.group] = prod
                productos.append(prod)
            prod.lineas.append(ln)
            continue
        if ln.kind in _ANEXOS_ECS and ecs_abierta is not None:
            ecs_abierta.lineas.append(ln)
            continue
        servicio = _KIND_LABEL.get(ln.kind, ln.kind)
        prod = _Producto(nombre=_nombre(servicio), servicio=ln.label or servicio, lineas=[ln])
        productos.append(prod)
        ecs_abierta = prod if ln.kind == "ecs" else None
    return productos


# --- Helpers de celda ---------------------------------------------------------

def _celda(ws: Worksheet, row: int, col: int, value, font=_F_NORMAL, fill=None,
           align=_IZQ, border=None, num=None):
    c = ws.cell(row=row, column=col, value=value)
    c.font = font
    c.alignment = align
    if fill is not None:
        c.fill = fill
    if border is not None:
        c.border = border
    if num is not None:
        c.number_format = num
    return c


def _titulo(ws: Worksheet, name: str, ncols: int) -> None:
    ws.row_dimensions[1].height = _ALTO_TITULO
    for col in range(1, ncols + 1):
        _celda(ws, 1, col, name if col == 1 else None, font=_F_TITULO, fill=_FILL_TITULO,
               align=_CENTRO, border=_BORDE_R if col == ncols else None)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncols)


def _cabecera(ws: Worksheet, cols: list[tuple[str, float | None, str]]) -> None:
    """cols: (título, ancho, "l"|"r")."""
    ws.row_dimensions[2].height = _ALTO_CABECERA
    for i, (titulo, ancho, lado) in enumerate(cols, start=1):
        _celda(ws, 2, i, titulo, fill=_FILL_CABECERA,
               align=_DER if lado == "r" else _IZQ,
               border=_BORDE_R if i == len(cols) else None)
        if ancho:
            ws.column_dimensions[get_column_letter(i)].width = ancho


def _fila_producto(ws: Worksheet, row: int, valores: list, precio_cols: tuple[int, int, int],
                   ncols: int, sin_precio: bool) -> None:
    ws.row_dimensions[row].height = _ALTO_PRODUCTO
    c_orig, c_desc, c_final = precio_cols
    for col in range(1, ncols + 1):
        v = valores[col - 1] if col - 1 < len(valores) else None
        es_precio = col in precio_cols
        font = _F_SUB if sin_precio else (_F_ROJO if col == c_final else _F_NORMAL)
        _celda(ws, row, col, v, font=font, align=_DER if es_precio else _IZQ,
               border=_BORDE_R if col == ncols else (_BORDE_LR if col < c_desc else None),
               num=_NUM if es_precio else None)


def _fila_sub(ws: Worksheet, row: int, etiqueta: str, detalle: str, spec: str, qty,
              orig, desc, final, precio_cols: tuple[int, int, int], ncols: int,
              col_spec: int, col_qty: int, gris: bool = False) -> None:
    """Sub-línea gris: etiqueta indentada, detalle mergeado B:D, spec donde la
    calculadora pone el ProductId. Con `gris` los importes también van en gris:
    es un costo de origen o no hay precio, no un precio de Huawei."""
    c_orig, c_desc, c_final = precio_cols
    f_precio = _F_SUB if gris else _F_VERDE
    for col in range(1, ncols + 1):
        _celda(ws, row, col, None, fill=_FILL_SUB,
               border=_BORDE_R if col == ncols else None)
    _celda(ws, row, 1, f"  {etiqueta}", font=_F_SUB, fill=_FILL_SUB)
    _celda(ws, row, 2, detalle, font=_F_SUB, fill=_FILL_SUB)
    ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=col_spec - 1)
    _celda(ws, row, col_spec, spec, font=_F_SUB, fill=_FILL_SUB)
    _celda(ws, row, col_qty, qty, font=_F_SUB, fill=_FILL_SUB)
    _celda(ws, row, c_orig, orig, font=_F_SUB if gris else _F_NORMAL, fill=_FILL_SUB,
           align=_DER, num=_NUM_LARGO)
    _celda(ws, row, c_desc, desc, font=f_precio, fill=_FILL_SUB, align=_DER, num=_NUM_LARGO)
    _celda(ws, row, c_final, final, font=f_precio, fill=_FILL_SUB, align=_DER,
           border=_BORDE_R, num=_NUM_LARGO)


def _precios(ln_o_prod) -> tuple[float | None, float | None, float | None]:
    """(original, descuento, final). Sin precio de lista distinto, descuento 0.

    `official_amount` es el precio de lista que BSS devuelve junto al precio de
    la cuenta; si vino y es mayor, la diferencia es el descuento del contrato —
    exactamente lo que la calculadora muestra en "Discount Amount".
    """
    if isinstance(ln_o_prod, _Producto):
        # Sumar los "original" línea por línea. Sumar `official_amount` crudo
        # perdía el descuento en cuanto una sub-línea no lo traía: el original
        # del producto quedaba por debajo del final y el descuento salía en 0
        # mientras la sub-línea de abajo mostraba 20.
        trios = [_precios(ln) for ln in ln_o_prod.lineas_con_precio]
        if not trios:
            return None, None, None
        orig = round(sum(t[0] for t in trios), 2)
        final = round(sum(t[2] for t in trios), 2)
        return orig, round(orig - final, 2), final
    final = ln_o_prod.amount
    orig = ln_o_prod.official_amount
    if final is None:
        return None, None, None
    if orig is None or orig < final:
        orig = final
    return orig, round(orig - final, 2), final


def _totales(ws: Worksheet, row: int, etiqueta: str, totales: dict[str, float],
             precio_cols: tuple[int, int, int], ncols: int, descuentos: dict[str, float],
             negrita: bool, gris: bool = False) -> int:
    """Filas de total, una por moneda. La calculadora pone dos: la última de la
    tabla y una remarcada en gris; acá la primera es por moneda y la remarcada
    es la moneda principal. `gris`: el total no es precio de Huawei (costo de
    origen sin cotizar) y no va en rojo como el de verdad."""
    c_orig, c_desc, c_final = precio_cols
    f_texto = _F_SUB if gris else (_F_NEGRITA if negrita else _F_NORMAL)
    f_num = _F_SUB if gris else _F_NORMAL
    for cur, total in sorted(totales.items()):
        ws.row_dimensions[row].height = _ALTO_TOTAL
        fill = _FILL_CABECERA if negrita else None
        for col in range(1, ncols + 1):
            _celda(ws, row, col, None, fill=fill, border=_BORDE_LRB)
        texto = etiqueta if len(totales) == 1 else f"{etiqueta} ({cur})"
        _celda(ws, row, 1, texto, font=f_texto, fill=fill, border=_BORDE_LRB)
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=c_orig - 1)
        desc = round(descuentos.get(cur, 0.0), 2)
        _celda(ws, row, c_orig, round(total + desc, 2), font=f_num, fill=fill, align=_DER,
               border=_BORDE_LRB, num=_NUM_LARGO)
        _celda(ws, row, c_desc, desc, font=_F_SUB if gris else _F_VERDE, fill=fill,
               align=_DER, border=_BORDE_LRB, num=_NUM_LARGO)
        _celda(ws, row, c_final, round(total, 2), font=_F_SUB if gris else _F_ROJO, fill=fill,
               align=_DER, border=_BORDE_LRB, num=_NUM_LARGO)
        row += 1
    return row


def _pie(ws: Worksheet, row: int, result: QuoteResult, region: str,
         created_at: datetime | None, ncols: int) -> int:
    """Leyenda de la calculadora + lo que ella no dice y acá importa."""
    ws.row_dimensions[row].height = _ALTO_TOTAL
    _celda(ws, row, 1, _LEYENDA, font=_F_SUB)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
    row += 1
    extras = [
        f"Region: {_region_text(region)} ({region})",
        f"Billing mode: {_mode_text(result)} · {HOURS_PER_MONTH} hours/month (Huawei standard)",
        f"Price source: {_SOURCE_LABEL.get(result.source, result.source)}",
    ]
    if result.coverage_pct:
        extras.append(f"Coverage of source bill: {result.coverage_pct}%")
    extras.append("Generated: " + (created_at or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC"))
    extras.extend(f"Note: {w}" for w in result.warnings)
    for texto in extras:
        _celda(ws, row, 1, texto, font=_F_SUB)
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
        row += 1
    return row


def _descuentos_por_moneda(productos: list[_Producto]) -> dict[str, float]:
    acc: dict[str, float] = {}
    for p in productos:
        orig, desc, final = _precios(p)
        if desc:
            acc[p.moneda or "USD"] = acc.get(p.moneda or "USD", 0.0) + desc
    return acc


# --- Hoja 1: Detailed --------------------------------------------------------

# Anchos calcados del export, salvo Description: la calculadora pone ahí el
# nombre del servicio ("MaaS") y nosotros la etiqueta del item ("WAF Cloud
# Mode Professional - 1 dominio"); con el ancho default se partía en 4 renglones.
_COLS_DETALLE = [
    ("Service", 30, "l"), ("Description", 32, "l"), ("Region", 50, "l"),
    ("AZ", 25, "l"), ("Billing Mode", 26, "l"), ("Purchase Amount", None, "l"),
    ("Original Price ({cur})", 20, "r"), ("Discount Amount ({cur})", 25, "r"),
    ("Discounted Price ({cur})", 20, "r"),
]


def _build_detailed_sheet(wb: Workbook, result: QuoteResult, name: str, region: str,
                          created_at: datetime | None) -> None:
    ws = wb.active
    ws.title = "Price Calculator (Detailed)"
    ws.sheet_view.showGridLines = False
    cur = _moneda(result)
    cols = [(t.format(cur=cur), w, a) for t, w, a in _COLS_DETALLE]
    ncols = len(cols)
    precio_cols = (7, 8, 9)
    _titulo(ws, name, ncols)
    _cabecera(ws, cols)

    productos = _productos(result)
    row = 3
    for p in productos:
        orig, desc, final = _precios(p)
        sin_precio = not p.cotizado
        billing = (_BILLING_SIN_PRECIO.get(p.status, "Not quoted") if sin_precio
                   else _mode_text(result, p.lineas[0]))
        _fila_producto(ws, row, [
            p.nombre, p.servicio, _region_text(region),
            p.lineas[0].availability_zone or "General AZ", billing, p.qty,
            orig, desc, final,
        ], precio_cols, ncols, sin_precio)
        row += 1
        for ln in p.lineas:
            o, d, f = _precios(ln)
            etiqueta = _KIND_LABEL.get(ln.kind, ln.kind)
            detalle = _detalle(ln, _periodo(result, ln))
            nota = _nota(ln)
            if ln.amount is None:
                # Sin precio: se dice por qué, y en la columna de precio no va
                # nada — un 0 se sumaría.
                detalle = f"{detalle} — no price: {_corta(nota) or 'not rateable'}"
            elif nota:
                detalle = f"{detalle} — {_corta(nota)}"
            spec = f"Spec: {ln.spec}" if ln.spec else ""
            if ln.source_cost:
                spec = f"{spec} · Source cost: {ln.source_cost:,.2f}".strip(" ·")
            _fila_sub(ws, row, etiqueta, detalle, spec, ln.qty, o, d, f,
                      precio_cols, ncols, col_spec=5, col_qty=6,
                      gris=not _precio_huawei(ln))
            if nota and _corta(nota) != nota:
                # El resto de la nota (las alternativas descartadas del resolver,
                # p. ej.) queda en un comentario: se lee al pasar el mouse y no
                # ensancha la fila.
                ws.cell(row=row, column=2).comment = Comment(nota, "Cloud Copilot")
            row += 1

    descuentos = _descuentos_por_moneda(productos)
    if result.quoted_totals:
        row = _totales(ws, row, "Total Price", result.quoted_totals, precio_cols, ncols,
                       descuentos, negrita=False)
        row = _totales(ws, row, "Total Price", result.quoted_totals, precio_cols, ncols,
                       descuentos, negrita=True)
    else:
        # Sin ninguna línea con precio no se inventa un total de 0: se dice.
        ws.row_dimensions[row].height = _ALTO_TOTAL
        _celda(ws, row, 1, "No priced lines — all lines are missing a price.",
               font=_F_NEGRITA, fill=_FILL_CABECERA, border=_BORDE_LRB)
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
        row += 1
    # Lo que la calculadora no tiene: costo de origen que no se cotizó. Va
    # aparte del total para que nunca se mezcle con lo cotizado en Huawei.
    if result.passthrough_totals:
        row = _totales(ws, row, "Not quoted (source cost)", result.passthrough_totals,
                       precio_cols, ncols, {}, negrita=False, gris=True)
    if result.not_covered_totals:
        row = _totales(ws, row, "Not covered (no mapping)", result.not_covered_totals,
                       precio_cols, ncols, {}, negrita=False, gris=True)
    _pie(ws, row, result, region, created_at, ncols)


# --- Hoja 2: Simplified -------------------------------------------------------

_COLS_SIMPLE = [
    ("Service", 30, "l"), ("Description", 32, "l"), ("Region", 20, "l"),
    ("AZ", 22, "l"), ("Billing Mode", None, "l"), ("Purchase Amount", None, "l"),
    ("Unit", 20, "l"), ("Quantity", None, "l"), ("Specifications", 50, "l"),
    ("Unit Price ({cur})", 20, "r"), ("Discounted Unit Price ({cur})", 22, "r"),
    ("Original Price ({cur})", None, "r"), ("Discount Amount ({cur})", None, "r"),
    ("Discounted Price ({cur})", None, "r"),
]


def _build_simplified_sheet(wb: Workbook, result: QuoteResult, name: str, region: str,
                            created_at: datetime | None) -> None:
    ws = wb.create_sheet("Price Calculator (Simplified)")
    ws.sheet_view.showGridLines = False
    cur = _moneda(result)
    cols = [(t.format(cur=cur), w, a) for t, w, a in _COLS_SIMPLE]
    ncols = len(cols)
    precio_cols = (12, 13, 14)
    _titulo(ws, name, ncols)
    _cabecera(ws, cols)

    productos = _productos(result)
    row = 3
    for p in productos:
        orig, desc, final = _precios(p)
        sin_precio = not p.cotizado
        qty = p.qty
        # Precio unitario = total del producto / cantidad, que es como lo
        # muestra la calculadora (por unidad comprada, no por hora).
        unit = round(orig / qty, 2) if orig is not None and qty else None
        unit_desc = round(final / qty, 2) if final is not None and qty else None
        specs = "; ".join(_detalle(ln, _periodo(result, ln))
                          + (f" — {_corta(_nota(ln))}" if _nota(ln) else "")
                          for ln in p.lineas)
        # La calculadora escribe la unidad de compra: por hora en pago por uso,
        # el periodo en prepago.
        unidad = "" if sin_precio else (
            "Per hour" if _modo(result, p.lineas[0])[0] != "prepaid"
            else f"Per {_periodo(result, p.lineas[0])}")
        billing = (_BILLING_SIN_PRECIO.get(p.status, "Not quoted") if sin_precio
                   else _mode_text(result, p.lineas[0]))
        ws.row_dimensions[row].height = _ALTO_SIMPLIFICADO
        valores = [p.nombre, p.servicio, _region_text(region),
                   p.lineas[0].availability_zone or "General AZ", billing, qty, unidad, qty,
                   specs, unit, unit_desc, orig, desc, final]
        for col in range(1, ncols + 1):
            es_precio = col >= 10
            font = _F_SUB if sin_precio else (
                _F_ROJO if col == 14 else _F_VERDE if col == 13 else _F_NORMAL)
            _celda(ws, row, col, valores[col - 1], font=font,
                   align=_DER if es_precio else _IZQ,
                   border=_BORDE_R if col == ncols else (_BORDE_LR if col <= 9 else None),
                   num=_NUM_LARGO if es_precio else None)
        row += 1

    descuentos = _descuentos_por_moneda(productos)
    if result.quoted_totals:
        row = _totales(ws, row, "Total Price", result.quoted_totals, precio_cols, ncols,
                       descuentos, negrita=False)
        row = _totales(ws, row, "Total Price", result.quoted_totals, precio_cols, ncols,
                       descuentos, negrita=True)
    if result.passthrough_totals:
        row = _totales(ws, row, "Not quoted (source cost)", result.passthrough_totals,
                       precio_cols, ncols, {}, negrita=False, gris=True)
    if result.not_covered_totals:
        row = _totales(ws, row, "Not covered (no mapping)", result.not_covered_totals,
                       precio_cols, ncols, {}, negrita=False, gris=True)
    _pie(ws, row, result, region, created_at, ncols)


# --- Hoja 3: Reconciliation (sólo migraciones con costo de origen) -------------

def _build_reconciliation_sheet(wb: Workbook, result: QuoteResult, name: str) -> None:
    """Todas las líneas con status y costo de origen: sirve para probar que no
    se perdió nada — la suma de source cost tiene que cerrar con la factura."""
    ws = wb.create_sheet("Reconciliation")
    ws.sheet_view.showGridLines = False
    cols = [("Source ref", 14, "l"), ("Service", 30, "l"), ("Description", 50, "l"),
            ("Status", 20, "l"), ("Source cost (USD)", 20, "r"),
            ("Huawei price", 20, "r"), ("Currency", 12, "l"), ("Delta", 20, "r"),
            ("Note", 60, "l")]
    ncols = len(cols)
    _titulo(ws, f"{name} — reconciliation", ncols)
    _cabecera(ws, cols)
    row = 3
    for ln in result.lines:
        delta = round(ln.source_cost - ln.amount, 2) if ln.source_cost and ln.amount is not None else None
        valores = [ln.source_ref or "", _KIND_LABEL.get(ln.kind, ln.kind), ln.label or "",
                   ln.status or "", ln.source_cost or None,
                   ln.amount, ln.currency or "", delta, _nota(ln)]
        for col in range(1, ncols + 1):
            es_num = col in (5, 6, 8)
            font = _F_SUB if ln.amount is None else (
                _F_VERDE if col == 8 and delta and delta > 0 else
                _F_ROJO if col == 8 and delta and delta < 0 else _F_NORMAL)
            _celda(ws, row, col, valores[col - 1], font=font, align=_DER if es_num else _IZQ,
                   border=_BORDE_R if col == ncols else _BORDE_LR, num=_NUM if es_num else None)
        row += 1

    total_origen = round(sum(ln.source_cost for ln in result.lines if ln.source_cost), 2)
    cotizado_origen = round(sum(ln.source_cost for ln in result.lines
                                if ln.status == "QUOTED" and ln.source_cost), 2)
    cotizado = result.quoted_totals.get("USD", 0.0)
    ws.row_dimensions[row].height = _ALTO_TOTAL
    for col in range(1, ncols + 1):
        _celda(ws, row, col, None, fill=_FILL_CABECERA, border=_BORDE_LRB)
    _celda(ws, row, 1, "Total source cost", font=_F_NEGRITA, fill=_FILL_CABECERA, border=_BORDE_LRB)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    _celda(ws, row, 5, total_origen, fill=_FILL_CABECERA, align=_DER, border=_BORDE_LRB, num=_NUM)
    _celda(ws, row, 6, round(cotizado, 2), font=_F_ROJO, fill=_FILL_CABECERA, align=_DER,
           border=_BORDE_LRB, num=_NUM)
    _celda(ws, row, 7, "USD", fill=_FILL_CABECERA, border=_BORDE_LRB)
    if cotizado_origen > 0 and cotizado > 0:
        ahorro = round(cotizado_origen - cotizado, 2)
        pct = round(ahorro / cotizado_origen * 100, 1)
        _celda(ws, row, 8, ahorro, font=_F_VERDE if ahorro >= 0 else _F_ROJO, fill=_FILL_CABECERA,
               align=_DER, border=_BORDE_LRB, num=_NUM)
        _celda(ws, row, 9, f"Savings on quoted lines only: {pct}%", font=_F_SUB,
               fill=_FILL_CABECERA, border=_BORDE_LRB)
    row += 1


def build_workbook(result: QuoteResult, name: str, region: str,
                   created_at: datetime | None = None) -> Workbook:
    wb = Workbook()
    _build_detailed_sheet(wb, result, name, region, created_at)
    _build_simplified_sheet(wb, result, name, region, created_at)
    # La reconciliación sólo tiene sentido cuando hay una factura de origen
    # contra la cual cerrar; en un paquete cotizado desde cero sería una hoja
    # vacía.
    if any(ln.source_cost for ln in result.lines):
        _build_reconciliation_sheet(wb, result, name)
    return wb


def to_bytes(result: QuoteResult, name: str, region: str,
             created_at: datetime | None = None) -> bytes:
    buf = io.BytesIO()
    build_workbook(result, name, region, created_at).save(buf)
    return buf.getvalue()
