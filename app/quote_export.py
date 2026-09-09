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

from .quote_pricing import PERIOD_MONTH, PERIOD_YEAR, QuoteResult, period_label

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
    ("Note", 52),
]

_KIND_LABEL = {"ecs": "ECS", "evs": "EVS (disk)", "eip": "EIP (IP)",
               "eip_bw": "EIP (bandwidth)"}
_KIND_UNIT = {"evs": "GB", "eip_bw": "Mbps"}

_MODE_LABEL = {
    "on_demand": "Pay per use (on-demand)",
    "prepaid": "Prepaid",
    "reserved": "Reserved instance (RI)",
}
_PERIOD_LABEL = {PERIOD_MONTH: "monthly", PERIOD_YEAR: "yearly"}

_SOURCE_LABEL = {
    "bss": "BSS rating (account price, contract discount applied)",
    "catalog": "Offline list catalog (no account discount)",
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


def build_workbook(result: QuoteResult, name: str, region: str,
                   created_at: datetime | None = None) -> Workbook:
    wb = Workbook()
    ws = wb.active
    ws.title = "Quote"

    ws["A1"] = name
    ws["A1"].font = _TITLE_FONT
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=4)

    meta: list[tuple[str, Any]] = [
        ("Region", region),
        ("Billing mode", _mode_text(result)),
        ("Price source", _SOURCE_LABEL.get(result.source, result.source)),
        ("Generated", (created_at or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")),
    ]
    row = 3
    for label, value in meta:
        ws.cell(row=row, column=1, value=label).font = _LABEL_FONT
        ws.cell(row=row, column=2, value=value)
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=5)
        row += 1

    row += 1
    head_row = row
    for i, (title, width) in enumerate(_COLS, start=1):
        c = ws.cell(row=head_row, column=i, value=title)
        c.fill, c.font, c.border = _HEAD_FILL, _HEAD_FONT, _BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = ws.cell(row=head_row + 1, column=1)

    row = head_row + 1
    for ln in result.lines:
        vals = [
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
            ln.error or "",
        ]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=row, column=i, value=v)
            c.border = _BORDER
            if i in (7, 8):
                c.number_format = "#,##0.0000" if i == 7 else "#,##0.00"
                c.alignment = Alignment(horizontal="right")
            elif i in (4, 5):
                c.alignment = Alignment(horizontal="right")
        if ln.amount is None:
            # Sin precio: la fila queda marcada como lo que es, no como un 0.
            for i in range(1, len(_COLS) + 1):
                ws.cell(row=row, column=i).font = _MUTED
        row += 1

    row += 1
    if not result.totals:
        ws.cell(row=row, column=7, value="No priced lines").font = _MUTED
        row += 1
    for currency, total in sorted(result.totals.items()):
        ws.cell(row=row, column=7,
        value=f"{_periodo(result)} total ({currency})").font = _TOTAL_FONT
        c = ws.cell(row=row, column=8, value=total)
        c.font, c.number_format = _TOTAL_FONT, "#,##0.00"
        c.alignment = Alignment(horizontal="right")
        ws.cell(row=row, column=9, value=currency).font = _TOTAL_FONT
        row += 1

    if result.warnings:
        row += 1
        ws.cell(row=row, column=1, value="Notes").font = _LABEL_FONT
        row += 1
        for w in result.warnings:
            ws.cell(row=row, column=1, value=f"— {w}").font = _MUTED
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
            row += 1

    return wb


def to_bytes(result: QuoteResult, name: str, region: str,
             created_at: datetime | None = None) -> bytes:
    buf = io.BytesIO()
    build_workbook(result, name, region, created_at).save(buf)
    return buf.getvalue()
