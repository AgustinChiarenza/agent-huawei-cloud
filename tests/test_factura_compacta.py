"""Resumen del resultado de `cotizar_factura` para el modelo.

Un bill real trae 100-200 items y la tool devolvía TODAS las líneas: ~30k
tokens que quedaban en el historial y se pagaban en cada turno siguiente.
Ahora van las N más caras + agregados. Lo que se cuida: que los totales no
pierdan nada, que lo que no se cotizó siga siendo visible, y que un bill chico
salga entero.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

from app.agent import local_tools
from app.quote_pricing import QuoteLine


def _ln(i, amount=None, source_cost=0.0, status="QUOTED", error=None):
    return QuoteLine(kind="ecs", spec=f"s6.large.{i}", region="la-south-2", label=f"item {i}",
                     amount=amount, source_cost=source_cost, status=status, error=error,
                     currency="USD" if amount is not None else None, source="bss")


def test_un_bill_chico_va_entero():
    lines = [_ln(i, amount=10.0 * i, source_cost=12.0 * i) for i in range(1, 6)]
    out = local_tools._compactar_lineas_factura(lines)
    assert len(out["lines"]) == 5
    assert out["total_lineas"] == 5
    assert "lineas_omitidas" not in out
    assert "sin_precio" not in out


def test_un_bill_grande_se_recorta_a_las_mas_caras_y_agrega_el_resto():
    n = local_tools._TOP_LINEAS_FACTURA + 40
    lines = [_ln(i, amount=float(i), source_cost=float(i) * 1.5) for i in range(1, n + 1)]
    out = local_tools._compactar_lineas_factura(lines)
    assert len(out["lines"]) == local_tools._TOP_LINEAS_FACTURA
    # Las que quedan son las más caras: la primera es la de mayor importe.
    assert out["lines"][0]["subtotal_mensual"] == float(n)
    omitidas = out["lineas_omitidas"]
    assert omitidas["cantidad"] == 40
    # Nada se pierde: top + resto = total del bill.
    suma_top = sum(ln["subtotal_mensual"] for ln in out["lines"])
    assert round(suma_top + omitidas["subtotal_mensual"], 2) == round(sum(range(1, n + 1)), 2)
    assert out["total_lineas"] == n


def test_el_desglose_por_status_cubre_todas_las_lineas():
    lines = [
        _ln(1, amount=100.0, source_cost=120.0),
        _ln(2, amount=50.0, source_cost=50.0, status="PASSTHROUGH"),
        _ln(3, amount=None, source_cost=30.0, status="NOT_COVERED", error="no equivalent"),
    ]
    out = local_tools._compactar_lineas_factura(lines)
    ps = out["por_status"]
    assert ps["QUOTED"] == {"lineas": 1, "subtotal_mensual": 100.0, "costo_origen": 120.0}
    assert ps["PASSTHROUGH"]["lineas"] == 1
    assert ps["NOT_COVERED"] == {"lineas": 1, "subtotal_mensual": 0.0, "costo_origen": 30.0}


def test_lo_que_no_tiene_precio_sigue_visible_aunque_sea_barato():
    """El recorte es por importe: una línea sin precio pesa 0 y quedaría
    afuera del top. Va en `sin_precio` con el motivo para que el modelo no
    diga que cubrió todo."""
    lines = [_ln(i, amount=100.0 + i, source_cost=100.0) for i in range(local_tools._TOP_LINEAS_FACTURA)]
    lines.append(_ln(999, amount=None, source_cost=0.0, status="PASSTHROUGH", error="Can not find product"))
    out = local_tools._compactar_lineas_factura(lines)
    assert all(ln["detalle"] != "item 999" for ln in out["lines"])
    assert out["sin_precio"] == [{"detalle": "item 999", "motivo": "Can not find product"}]


def test_la_linea_compacta_no_lleva_campos_vacios():
    d = local_tools._linea_compacta(_ln(1, amount=None, source_cost=0.0, status="NOT_COVERED"))
    assert "subtotal_mensual" not in d and "moneda" not in d and "tamaño" not in d
    # costo_origen se conserva aunque sea 0: es el dato de la reconciliación.
    assert d["costo_origen"] == 0.0
