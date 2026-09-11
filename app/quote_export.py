"""Export de una cotización a Excel, con la forma del export de la calculadora
pública de Huawei: bloque de configuración arriba, detalle por línea, total abajo.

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
from datetime import UTC, datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .quote_pricing import HOURS_PER_MONTH, PERIOD_MONTH, PERIOD_YEAR, QuoteResult, period_label

# Huawei red — la misma marca del producto.
_BRAND = "C7000B"
_HEAD_FILL = PatternFill("solid", fgColor=_BRAND)
_HEAD_FONT = Font(color="FFFFFF", bold=True, size=11)
_TITLE_FONT = Font(bold=True, size=14)
_LABEL_FONT = Font(bold=True, color="595959")
_TOTAL_FONT = Font(bold=True, size=11)
_MUTED = Font(color="808080", italic=True, size=9)
_THIN = Side(style="thin", color="D9D9D9")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)

_COLS = [
    ("Service", 16),
    ("Description", 46),
    ("Specification", 20),
    ("Quantity", 10),
    ("Size", 10),
    ("Unit", 9),
    ("Unit price", 16),
    ("Subtotal", 18),
    ("Currency", 10),
    ("Source", 11),
    ("Status", 14),
    ("AWS cost", 12),
    ("Delta", 12),
    ("Delta %", 10),
    ("Arch", 10),
    ("Note", 52),
]

# La columna del servidor sólo aparece cuando la cotización es de una infra con
# varios servidores. En una cotización de un paquete suelto sería una columna
# repetida y vacía.
_GROUP_COL = ("Server", 20)


def _cols_for(lines) -> list[tuple[str, int]]:
    return ([_GROUP_COL] + _COLS) if any(getattr(ln, "group", "") for ln in lines) else list(_COLS)


_KIND_LABEL = {"ecs": "ECS", "evs": "EVS (disk)", "eip": "EIP (IP)",
               "eip_bw": "EIP (bandwidth)", "windows_license": "Windows license",
               "obs_storage": "OBS (storage)", "obs_bw": "OBS (bandwidth)",
               "nat": "NAT gateway", "nat_data": "NAT data",
               "vpcep": "VPC endpoint", "vpcep_data": "VPC endpoint data",
               "er": "Enterprise router", "er_data": "Enterprise router data",
               "rds": "RDS", "rds_storage": "RDS storage",
               "elb": "ELB", "elb_data": "ELB data",
               "cce": "CCE (cluster)",
               "cbr": "CBR (backup)",
               "passthrough": "Passthrough (AWS cost)"}
_KIND_UNIT = {"evs": "GB", "eip_bw": "Mbps", "obs_storage": "GB", "obs_bw": "GB",
              "nat_data": "GB", "vpcep_data": "GB", "er_data": "GB",
              "rds_storage": "GB", "elb_data": "GB"}

_MODE_LABEL = {
    "on_demand": "Pay per use (on-demand)",
    "prepaid": "Prepaid",
    "reserved": "Reserved instance (RI)",
    "mixed": "Mixed (on-demand + prepaid)",
}
_PERIOD_LABEL = {PERIOD_MONTH: "monthly", PERIOD_YEAR: "yearly"}

_SOURCE_LABEL = {
    "bss": "BSS rating (account price, contract discount applied)",
    "catalog": "Offline list catalog (no account discount)",
    "cloud_bill": "Cloud bill (passthrough — no Huawei rating)",
}


def _periodo(result: QuoteResult) -> str:
    return period_label(result.billing_mode, result.period_type,
                        result.period_num)


def _mode_text(result: QuoteResult) -> str:
    txt = _MODE_LABEL.get(result.billing_mode, result.billing_mode)
    if result.billing_mode == "prepaid" and result.period_type is not None:
        per = _PERIOD_LABEL.get(result.period_type, str(result.period_type))
        txt += f" — {per} × {result.period_num}"
    return txt


def _per_server(ws, result, row: int, ix: dict[str, int]) -> int:
    """Bloque de subtotal por servidor.

    Es la pregunta que se hace primero al recibir la cotización de una infra:
    no "cuánto sale todo" —eso está abajo— sino "cuánto me sale la base de
    datos". Con 30 renglones sueltos hay que sumarlos a mano.
    """
    porservidor: dict[str, dict[str, float]] = {}
    for ln in result.lines:
        if ln.amount is None:
            continue
        acc = porservidor.setdefault(ln.group or "—", {})
        cur = ln.currency or "?"
        acc[cur] = acc.get(cur, 0.0) + ln.amount
    if not porservidor:
        return row

    row += 1
    ws.cell(row=row, column=1, value="Cost per server").font = _LABEL_FONT
    row += 1
    for nombre, totales in porservidor.items():
        for currency, total in sorted(totales.items()):
            total = round(total, 2)
            ws.cell(row=row, column=1, value=nombre)
            c = ws.cell(row=row, column=ix["Subtotal"], value=total)
            c.number_format = "#,##0.00"
            c.alignment = Alignment(horizontal="right")
            ws.cell(row=row, column=ix["Currency"], value=currency)
            row += 1
    return row


def build_workbook(result: QuoteResult, name: str, region: str,
                   created_at: datetime | None = None) -> Workbook:
    wb = Workbook()

    # --- Hoja 1: Summary -------------------------------------------------
    _build_summary_sheet(wb, result, name, region, created_at)

    # --- Hoja 2: Quote (detalle) -----------------------------------------
    _build_quote_sheet(wb, result, name, region, created_at)

    # --- Hoja 3: Reconciliation ------------------------------------------
    _build_reconciliation_sheet(wb, result)

    return wb


def _build_summary_sheet(wb: Workbook, result: QuoteResult, name: str,
                         region: str, created_at: datetime | None) -> None:
    """Hoja resumen: cobertura, tres totales separados, ahorro sobre cotizado."""
    ws = wb.active
    ws.title = "Summary"

    ws["A1"] = name
    ws["A1"].font = _TITLE_FONT
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=4)

    meta: list[tuple[str, Any]] = [
        ("Region", region),
        ("Billing mode", _mode_text(result)),
        ("Price source", _SOURCE_LABEL.get(result.source, result.source)),
        ("Billing hours/month", f"{HOURS_PER_MONTH} (Huawei standard)"),
        ("Coverage", f"{result.coverage_pct}%" if result.coverage_pct else "n/a"),
        ("Generated", (created_at or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")),
    ]
    row = 3
    for label, value in meta:
        ws.cell(row=row, column=1, value=label).font = _LABEL_FONT
        ws.cell(row=row, column=2, value=value)
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=4)
        row += 1

    # Tres totales separados — nunca uno solo que mezcle cotizado con passthrough.
    row += 1
    ws.cell(row=row, column=1, value="Totals").font = _TITLE_FONT
    row += 1
    for label, totals in [
        ("Quoted in Huawei", result.quoted_totals),
        ("Passthrough (AWS cost, not quoted)", result.passthrough_totals),
        ("Not covered (no mapping)", result.not_covered_totals),
    ]:
        ws.cell(row=row, column=1, value=label).font = _LABEL_FONT
        # Cada currency ocupa 2 columnas (valor + label). Sin el *2, la 2da
        # currency sobreescribe el label de la 1ra.
        for ci, (cur, val) in enumerate(sorted(totals.items())):
            col_val = 2 + ci * 2
            c = ws.cell(row=row, column=col_val, value=val)
            c.number_format = "#,##0.00"
            c.alignment = Alignment(horizontal="right")
            ws.cell(row=row, column=col_val + 1, value=cur).font = _MUTED
        row += 1

    # Ahorro: sólo sobre lo cotizado, nunca comparar total Excel vs total factura.
    quoted_usd = result.quoted_totals.get("USD", 0.0)
    quoted_source = sum(ln.source_cost for ln in result.lines if ln.status == "QUOTED")
    if quoted_source > 0 and quoted_usd > 0:
        savings = round(quoted_source - quoted_usd, 2)
        pct = round(savings / quoted_source * 100, 1)
        row += 1
        ws.cell(row=row, column=1, value="Savings (quoted lines only)").font = _LABEL_FONT
        c = ws.cell(row=row, column=2, value=savings)
        c.number_format = "#,##0.00"
        c.font = _TOTAL_FONT
        ws.cell(row=row, column=3, value=f"({pct}%)").font = _MUTED
        row += 1
        # Sensibilidad: AWS con Savings Plan 1yr (-35% estimado).
        aws_sp = round(quoted_source * 0.65, 2)
        savings_sp = round(aws_sp - quoted_usd, 2)
        ws.cell(row=row, column=1, value="  with AWS Savings Plan 1yr (-35%)").font = _MUTED
        ws.cell(row=row, column=2, value=savings_sp).font = _MUTED
        ws.cell(row=row, column=2).number_format = "#,##0.00"
        row += 1

    if result.warnings:
        row += 1
        ws.cell(row=row, column=1, value="Notes").font = _LABEL_FONT
        row += 1
        for w in result.warnings:
            ws.cell(row=row, column=1, value=f"— {w}").font = _MUTED
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
            row += 1


def _build_quote_sheet(wb: Workbook, result: QuoteResult, name: str,
                       region: str, created_at: datetime | None) -> None:
    """Hoja de detalle con las columnas nuevas: Status, AWS cost, Delta, Arch."""
    ws = wb.create_sheet("Quote")

    cols = _cols_for(result.lines)
    ix = {t: i for i, (t, _) in enumerate(cols, start=1)}

    head_row = 1
    for i, (title, width) in enumerate(cols, start=1):
        c = ws.cell(row=head_row, column=i, value=title)
        c.fill, c.font, c.border = _HEAD_FILL, _HEAD_FONT, _BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = ws.cell(row=head_row + 1, column=1)

    row = head_row + 1
    for ln in result.lines:
        # Delta y Delta %: sólo si hay ambos source_cost y amount.
        delta = ""
        delta_pct = ""
        if ln.source_cost and ln.amount is not None:
            delta = round(ln.source_cost - ln.amount, 2)
            delta_pct = f"{round(delta / ln.source_cost * 100, 1)}%" if ln.source_cost else ""

        vals = ([ln.group] if _GROUP_COL in cols else []) + [
            _KIND_LABEL.get(ln.kind, ln.kind),
            ln.label or "",
            ln.spec,
            ln.qty,
            ln.size if ln.size is not None else "",
            _KIND_UNIT.get(ln.kind, "") if ln.size is not None else "",
            ln.unit_price if ln.unit_price is not None else "",
            ln.amount if ln.amount is not None else "",
            ln.currency or "",
            ln.source or "",
            ln.status or "",
            ln.source_cost if ln.source_cost else "",
            delta,
            delta_pct,
            ln.arch or "",
            " · ".join(p for p in (ln.note, ln.error) if p) or "",
        ]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=row, column=i, value=v)
            c.border = _BORDER
            if i == ix["Unit price"]:
                c.number_format = "#,##0.0000"
                c.alignment = Alignment(horizontal="right")
            elif i == ix["Subtotal"]:
                c.number_format = "#,##0.00"
                c.alignment = Alignment(horizontal="right")
            elif i in (ix["Quantity"], ix["Size"]):
                c.alignment = Alignment(horizontal="right")
            elif ("AWS cost" in ix and i == ix["AWS cost"]) or (
                "Delta" in ix and i == ix["Delta"] and isinstance(v, (int, float))
            ):
                c.number_format = "#,##0.00"
                c.alignment = Alignment(horizontal="right")
        if ln.amount is None:
            for i in range(1, len(cols) + 1):
                ws.cell(row=row, column=i).font = _MUTED
        row += 1

    row = _per_server(ws, result, row, ix) if _GROUP_COL in cols else row

    # Tres totales separados.
    row += 1
    for label, totals in [
        ("Quoted in Huawei", result.quoted_totals),
        ("Passthrough (AWS cost)", result.passthrough_totals),
        ("Not covered", result.not_covered_totals),
    ]:
        if not totals:
            continue
        ws.cell(row=row, column=ix["Unit price"],
                value=f"{label} ({_periodo(result)})").font = _TOTAL_FONT
        # Cada currency ocupa 2 columnas (valor + label). Sin el *2, la 2da
        # currency sobreescribe el label de la 1ra.
        for ci, (cur, val) in enumerate(sorted(totals.items())):
            c = ws.cell(row=row, column=ix["Subtotal"] + ci * 2, value=val)
            c.font, c.number_format = _TOTAL_FONT, "#,##0.00"
            c.alignment = Alignment(horizontal="right")
            ws.cell(row=row, column=ix["Currency"] + ci * 2, value=cur).font = _TOTAL_FONT
        row += 1

    # Si ninguna línea tiene precio, decirlo explícito — no mostrar un total de 0.
    if not any(ln.amount is not None for ln in result.lines):
        ws.cell(row=row, column=1,
                value="No priced lines — all lines are missing a price.").font = _MUTED


def _build_reconciliation_sheet(wb: Workbook, result: QuoteResult) -> None:
    """Hoja de reconciliación: todas las líneas con su status y costo de origen.

    Sirve para probar que no se perdió nada: la suma de AWS cost tiene que
    cerrar con el total de la factura de origen.
    """
    ws = wb.create_sheet("Reconciliation")

    cols = [("Source ref", 12), ("Service", 16), ("Description", 46),
            ("AWS cost", 14), ("Status", 14), ("Huawei price", 14),
            ("Currency", 10), ("Note", 52)]
    ix = {t: i for i, (t, _) in enumerate(cols, start=1)}

    for i, (title, width) in enumerate(cols, start=1):
        c = ws.cell(row=1, column=i, value=title)
        c.fill, c.font, c.border = _HEAD_FILL, _HEAD_FONT, _BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = ws.cell(row=2, column=1)

    row = 2
    for ln in result.lines:
        vals = [
            ln.source_ref or "",
            _KIND_LABEL.get(ln.kind, ln.kind),
            ln.label or "",
            ln.source_cost if ln.source_cost else "",
            ln.status or "",
            ln.amount if ln.amount is not None else "",
            ln.currency or "",
            " · ".join(p for p in (ln.note, ln.error) if p) or "",
        ]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=row, column=i, value=v)
            c.border = _BORDER
            if i == ix["AWS cost"] or i == ix["Huawei price"]:
                c.number_format = "#,##0.00"
                c.alignment = Alignment(horizontal="right")
        row += 1

    # Total de AWS cost — tiene que cerrar con la factura de origen.
    total_source = sum(ln.source_cost for ln in result.lines)
    if total_source:
        row += 1
        ws.cell(row=row, column=ix["Service"], value="Total AWS cost").font = _TOTAL_FONT
        c = ws.cell(row=row, column=ix["AWS cost"], value=round(total_source, 2))
        c.font, c.number_format = _TOTAL_FONT, "#,##0.00"
        c.alignment = Alignment(horizontal="right")


def to_bytes(result: QuoteResult, name: str, region: str,
             created_at: datetime | None = None) -> bytes:
    buf = io.BytesIO()
    build_workbook(result, name, region, created_at).save(buf)
    return buf.getvalue()
