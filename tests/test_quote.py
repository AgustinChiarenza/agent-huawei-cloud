"""Tests del cotizador: armado del paquete, precios y export a Excel.

No requiere credenciales ni red: todo corre por el camino offline (catálogo) o
con un cliente de BSS falso. Lo que se testea con más insistencia son las dos
reglas del dominio que se prestan a error —la EIP opcional y el tipo de disco—
y la regla de que una línea sin precio NO vale 0.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import ecs_pricing, quote_export, quote_pricing
from app.quote_pricing import PERIOD_MONTH, PERIOD_YEAR, QuoteLine, compute_totals
from app.quote_service import (
    Disk,
    EcsQuoteRequest,
    QuoteError,
    build_lines,
    quote_ecs,
)


def _req(**kw) -> EcsQuoteRequest:
    base = dict(region="la-south-2", flavor="s6.large.2", system_disk=Disk("GPSSD", 40))
    base.update(kw)
    return EcsQuoteRequest(**base)


# --- La EIP es opcional de verdad ------------------------------------------


def test_sin_eip_no_hay_linea_de_eip():
    """Una ECS sin IP pública es un caso válido, no un campo que falta."""
    lines = build_lines(_req())
    assert [ln.kind for ln in lines] == ["ecs", "evs"]
    assert not [ln for ln in lines if ln.kind == "eip"]


def test_con_eip_aparecen_las_dos_lineas_ip_y_ancho_de_banda():
    """Huawei factura la IP publica y su ancho de banda por separado.

    Verificado contra el rating de BSS: `hws.resource.type.ip`/`5_bgp` cuesta
    fijo por IP, y `hws.resource.type.bandwidth`/`19_bgp` escala con los Mbps.
    Una sola linea que mezclara los dos specs no existe como producto.
    """
    lines = build_lines(_req(eip_mbps=10))
    ip = [ln for ln in lines if ln.kind == "eip"]
    bw = [ln for ln in lines if ln.kind == "eip_bw"]
    assert len(ip) == 1 and len(bw) == 1
    # La IP no lleva tamano: su precio no depende de los Mbps.
    assert ip[0].size is None and ip[0].spec == "5_bgp"
    assert bw[0].size == 10 and bw[0].spec == "19_bgp"


def test_eip_en_cero_es_error_no_una_eip_gratis():
    with pytest.raises(QuoteError, match="leave it off entirely"):
        quote_ecs(_req(eip_mbps=0), allow_bss=False)


# --- El tipo de disco es una dimensión del precio --------------------------


@pytest.mark.parametrize("vtype", ["SATA", "SAS", "GPSSD", "GPSSD2", "SSD", "ESSD", "ESSD2"])
def test_cada_tipo_de_disco_produce_su_propio_spec(vtype):
    lines = build_lines(_req(system_disk=Disk(vtype, 100)))
    disco = [ln for ln in lines if ln.kind == "evs"][0]
    assert disco.spec == vtype


def test_tipo_de_disco_desconocido_es_error():
    with pytest.raises(QuoteError, match="unknown disk type"):
        quote_ecs(_req(system_disk=Disk("NVME", 40)), allow_bss=False)


def test_tamano_de_disco_invalido_es_error():
    with pytest.raises(QuoteError, match="greater than 0"):
        quote_ecs(_req(system_disk=Disk("SSD", 0)), allow_bss=False)


def test_discos_de_datos_se_agregan_en_orden():
    lines = build_lines(_req(data_disks=[Disk("SAS", 500), Disk("SSD", 100)]))
    evs = [ln for ln in lines if ln.kind == "evs"]
    assert [d.spec for d in evs] == ["GPSSD", "SAS", "SSD"]


def test_la_cantidad_multiplica_discos_y_eip():
    """3 máquinas llevan 3 discos de sistema y 3 EIP, no uno compartido."""
    lines = build_lines(_req(qty=3, eip_mbps=5))
    assert all(ln.qty == 3 for ln in lines)


# --- Validaciones del pedido -----------------------------------------------


@pytest.mark.parametrize("kw,msg", [
    (dict(region=""), "region is required"),
    (dict(flavor=""), "flavor is required"),
    (dict(qty=0), "instance count"),
    (dict(os_type="plan9"), "unknown image type"),
    (dict(billing_mode="prepaid"), "monthly or yearly period"),
])
def test_pedidos_invalidos(kw, msg):
    with pytest.raises(QuoteError, match=msg):
        quote_ecs(_req(**kw), allow_bss=False)


def test_resource_spec_lleva_el_sufijo_de_imagen():
    assert _req().resource_spec == "s6.large.2.linux"
    assert _req(os_type="windows").resource_spec == "s6.large.2.windows"


# --- Una línea sin precio NO vale 0 ----------------------------------------


def test_catalogo_solo_cotiza_compute_y_lo_dice():
    r = quote_ecs(_req(eip_mbps=5, data_disks=[Disk("SAS", 100)]), allow_bss=False)
    assert r.source == "catalog"
    assert len(r.priced) == 1                    # sólo la ECS
    assert len(r.unpriced) == 4                  # sistema + datos + ip + ancho de banda
    for ln in r.unpriced:
        assert ln.amount is None                 # None, nunca 0.0
        assert ln.error                          # y con motivo escrito


def test_el_total_excluye_lo_no_cotizado():
    lines = [
        QuoteLine(kind="ecs", spec="x", region="r", amount=100.0, currency="USD"),
        QuoteLine(kind="evs", spec="y", region="r", amount=None, currency="USD"),
    ]
    assert compute_totals(lines) == {"USD": 100.0}


def test_totales_por_moneda_no_se_suman_entre_si():
    lines = [
        QuoteLine(kind="ecs", spec="x", region="r", amount=100.0, currency="USD"),
        QuoteLine(kind="ecs", spec="y", region="r", amount=700.0, currency="CNY"),
    ]
    assert compute_totals(lines) == {"USD": 100.0, "CNY": 700.0}


# --- Precio del catálogo ---------------------------------------------------


def test_reserved_usa_el_precio_ri_y_es_menor_que_on_demand():
    """sa-brazil-1 tiene precio RI en el export. Si el fix de ecs_pricing se
    revierte, ri_hourly vuelve a None y este test falla."""
    od = quote_ecs(_req(region="sa-brazil-1"), allow_bss=False).lines[0].amount
    ri = quote_ecs(_req(region="sa-brazil-1", billing_mode="reserved"),
                   allow_bss=False).lines[0].amount
    assert od and ri and ri < od


def test_on_demand_se_factura_por_hora_no_al_precio_del_prepago():
    """El subtotal de pay-per-use tiene que ser ONDEMAND x 730 x qty.

    MONTHLY_1 del catalogo es el precio del PREPAGO. Usarlo como subtotal de
    on-demand cotizaba con el descuento de la suscripcion —132.45 en vez de
    183.96 para s6.large.2 x3 en sa-brazil-1— y dejaba la fila sin poder
    reconciliarse contra su propio precio unitario.
    """
    ln = quote_ecs(_req(region="sa-brazil-1", qty=3), allow_bss=False).lines[0]
    assert ln.unit_price is not None and ln.amount is not None
    assert ln.amount == pytest.approx(
        round(ln.unit_price * quote_pricing.HOURS_PER_MONTH, 2) * 3, rel=1e-6)


def test_el_prepago_es_mas_barato_que_pagar_el_mes_por_hora():
    """Si on-demand vuelve a leer MONTHLY_1, los dos modos dan igual y esto falla."""
    od = quote_ecs(_req(region="sa-brazil-1"), allow_bss=False).lines[0].amount
    pre = quote_ecs(_req(region="sa-brazil-1", billing_mode="prepaid",
                         period_type=PERIOD_MONTH), allow_bss=False).lines[0].amount
    assert od and pre and pre < od


def test_el_importe_prepago_es_el_del_periodo_no_un_mensual():
    """El anual tiene que ser ~12x el mensual, no el mensual con otro rotulo.

    El catalogo prorrateaba el anual a mes (yearly/12), asi que el mismo campo
    significaba una cosa via BSS —que devuelve el total del periodo— y otra via
    catalogo. Con el rotulo de periodo eso salia como "Per year total: 23.65"
    para una maquina que al año cuesta un orden de magnitud mas.
    """
    mes = quote_ecs(_req(billing_mode="prepaid", period_type=PERIOD_MONTH),
                    allow_bss=False).lines[0].amount
    anio = quote_ecs(_req(billing_mode="prepaid", period_type=PERIOD_YEAR),
                     allow_bss=False).lines[0].amount
    assert mes and anio
    assert anio > mes * 8          # descuento anual sí, pero sigue siendo un año


def test_el_prepago_multiplica_por_la_cantidad_de_periodos():
    uno = quote_ecs(_req(billing_mode="prepaid", period_type=PERIOD_MONTH, period_num=1),
                    allow_bss=False).lines[0].amount
    tres = quote_ecs(_req(billing_mode="prepaid", period_type=PERIOD_MONTH, period_num=3),
                     allow_bss=False).lines[0].amount
    assert uno and tres
    assert tres == pytest.approx(uno * 3, rel=1e-6)


def test_el_prepago_anual_no_se_rotula_como_mensual():
    """En prepago anual el importe es el del año: llamarlo "Monthly" es mentir.

    El numero lo da BSS y esta bien; lo que estaba mal era la etiqueta, y en un
    documento que se le manda a un cliente eso es peor que no ponerla.
    """
    assert quote_pricing.period_label("on_demand") == "Monthly"
    assert quote_pricing.period_label("prepaid", PERIOD_YEAR, 1) == "Per year"
    assert quote_pricing.period_label("prepaid", PERIOD_MONTH, 1) == "Per month"
    assert quote_pricing.period_label("prepaid", PERIOD_YEAR, 3) == "Per 3 years"

    r = quote_ecs(_req(billing_mode="prepaid", period_type=PERIOD_YEAR), allow_bss=False)
    textos = [str(c.value) for row in _wb(r).iter_rows() for c in row if c.value]
    assert not any("Pay-per-use" in t for t in textos)
    assert any("Yearly/Monthly (1 year)" in t for t in textos)


def test_flavor_inexistente_no_rompe_deja_la_linea_sin_precio():
    r = quote_ecs(_req(flavor="no.existe.99"), allow_bss=False)
    assert r.lines[0].amount is None
    assert "no price" in (r.lines[0].error or "")


def test_la_moneda_del_catalogo_queda_marcada_como_inferida():
    """El export no trae campo de moneda: se marca USD con nota de inferencia."""
    r = quote_ecs(_req(), allow_bss=False)
    assert r.lines[0].currency == "USD"
    assert "inferred" in (r.lines[0].note or "")


# --- Rating de BSS con cliente falso ---------------------------------------


class _FakeResult:
    def __init__(self, id_, amount):
        self.id, self.amount = id_, amount
        self.official_website_amount = amount


class _FakeResp:
    currency = "USD"

    def __init__(self, results):
        self.product_rating_results = results


class _FakeBss:
    """Devuelve 0.10/h para cada línea pedida."""
    def __init__(self):
        self.last_req = None

    def list_on_demand_resource_ratings(self, req):
        self.last_req = req
        infos = req.body.product_infos
        return _FakeResp([_FakeResult(i.id, 0.10) for i in infos])


class _BssConUnProductoDesconocido:
    """Imita a BSS: si el lote trae un spec que no conoce, falla el lote ENTERO.

    Es lo que hace el rating real —un `5_bgp` invalido devolvia 400 y ninguna
    linea se cotizaba— y es la razon por la que existe el rateo linea por linea.
    """
    DESCONOCIDO = "spec-que-no-existe"

    def __init__(self):
        self.requests = 0

    def list_on_demand_resource_ratings(self, req):
        self.requests += 1
        infos = req.body.product_infos
        for i in infos:
            if i.resource_spec == self.DESCONOCIDO:
                raise RuntimeError(
                    'ClientRequestException {status_code:400,'
                    '"error_msg":"Can not find product %s"}' % self.DESCONOCIDO)
        return _FakeResp([_FakeResult(i.id, 0.10) for i in infos])


def test_un_producto_desconocido_no_arruina_el_resto_de_la_cotizacion(monkeypatch):
    """El fallo se aisla en su linea; las demas conservan el precio real de BSS.

    Antes, un solo spec que BSS no conocia hacia caer TODO al catalogo offline,
    que solo tiene precios de computo: la cotizacion perdia los discos y el
    precio de la cuenta, y quedaba con el de lista.
    """
    import app.obs_client as obs_client
    monkeypatch.setattr(obs_client, "project_id", lambda region: "proj-1", raising=False)

    fake = _BssConUnProductoDesconocido()
    lines = build_lines(_req(data_disks=[Disk("SAS", 100)]))
    lines[-1].spec = fake.DESCONOCIDO           # el disco de datos no se puede cotizar
    r = quote_pricing.price_package(lines, "la-south-2", client=fake)

    assert r.source == "bss"                    # NO se cayo al catalogo
    assert len(r.priced) == 2                   # ECS + disco de sistema, con precio real
    assert len(r.unpriced) == 1
    malo = r.unpriced[0]
    assert malo.amount is None                  # None, nunca 0
    assert "Can not find product" in (malo.error or "")   # y con el motivo de BSS
    assert fake.requests == 4                   # 1 lote fallido + 3 lineas sueltas


def test_el_motivo_de_bss_no_culpa_a_las_credenciales_cuando_las_hay(monkeypatch):
    """Un aviso que echa la culpa a la causa equivocada manda a mirar donde no es."""
    import app.obs_client as obs_client
    monkeypatch.setattr(obs_client, "project_id", lambda region: "proj-1", raising=False)
    monkeypatch.setattr(quote_pricing, "_hay_credenciales", lambda: True)

    class _SiempreFalla:
        def list_on_demand_resource_ratings(self, req):
            raise RuntimeError("boom")

    r = quote_pricing.price_package(build_lines(_req()), "la-south-2",
                                    client=_SiempreFalla())
    assert r.source == "catalog"
    assert not any("without Huawei credentials" in w for w in r.warnings)
    assert any("did not answer" in w for w in r.warnings)


def test_bss_cotiza_todas_las_lineas_incluido_disco_y_eip(monkeypatch):
    monkeypatch.setattr(quote_pricing, "ecs_pricing", quote_pricing.ecs_pricing)
    import app.obs_client as obs_client
    monkeypatch.setattr(obs_client, "project_id", lambda region: "proj-1", raising=False)

    fake = _FakeBss()
    r = quote_ecs(_req(eip_mbps=5, data_disks=[Disk("SAS", 100)]), client=fake)
    assert r.source == "bss"
    # ECS + 2 discos + IP + ancho de banda: el paquete entero.
    assert len(r.priced) == 5
    assert not r.unpriced
    assert r.totals == {"USD": round(0.10 * quote_pricing.HOURS_PER_MONTH, 2) * 5}


def test_bss_manda_las_unidades_correctas(monkeypatch):
    """GB para disco, Mbps para banda. Los ids salen del SDK, no de una suposición."""
    import app.obs_client as obs_client
    monkeypatch.setattr(obs_client, "project_id", lambda region: "proj-1", raising=False)

    fake = _FakeBss()
    quote_ecs(_req(eip_mbps=5), client=fake)
    infos = {i.resource_type: i for i in fake.last_req.body.product_infos}
    assert infos["hws.resource.type.volume"].size_measure_id == quote_pricing.MEASURE_GB
    assert infos["hws.resource.type.bandwidth"].size_measure_id == quote_pricing.MEASURE_MBPS
    # El compute no es lineal: no lleva tamaño ni unidad.
    assert infos["hws.resource.type.vm"].size_measure_id is None


def test_si_bss_falla_cae_al_catalogo_y_avisa(monkeypatch):
    class _Roto:
        def list_on_demand_resource_ratings(self, req):
            raise RuntimeError("BSS caído")

    r = quote_ecs(_req(), client=_Roto())
    assert r.source == "catalog"
    assert any("offline catalog" in w for w in r.warnings)


# --- Export a Excel --------------------------------------------------------


def _wb(r, name="Cotización test", region="la-south-2"):
    """Devuelve la hoja "Price Calculator (Detailed)": una fila por producto con
    su subtotal y, debajo, las sub-líneas grises con el detalle y el pie."""
    import io

    from openpyxl import load_workbook
    return load_workbook(io.BytesIO(quote_export.to_bytes(r, name, region)))[
        "Price Calculator (Detailed)"]


def _textos(ws):
    return [str(c.value) for row in ws.iter_rows() for c in row if c.value is not None]


def _fila(ws, col_a):
    """La primera fila cuya columna A empieza con `col_a` (p. ej. "ECS 1" o "  EVS")."""
    return [row for row in ws.iter_rows() if str(row[0].value or "").startswith(col_a)][0]


def test_export_genera_un_xlsx_legible():
    r = quote_ecs(_req(eip_mbps=5), allow_bss=False)
    valores = _textos(_wb(r))
    assert "Service" in valores and "Description" in valores
    assert any("s6.large.2" in v for v in valores)


def test_export_tiene_la_forma_del_export_de_la_calculadora():
    """El usuario recibe de Huawei planillas del Price Calculator y quiere que las
    nuestras se lean igual: título en banda azul, cabecera gris con las nueve
    columnas, una fila por producto con el precio en rojo y sub-líneas grises."""
    r = quote_ecs(_req(eip_mbps=5), allow_bss=False)
    ws = _wb(r)
    assert ws["A1"].value == "Cotización test"
    assert ws["A1"].fill.fgColor.rgb.endswith("1874CD")
    assert ws.row_dimensions[1].height == 50
    cabecera = [c.value for c in ws[2]]
    assert cabecera == ["Service", "Description", "Region", "AZ", "Billing Mode",
                        "Purchase Amount", "Original Price (USD)",
                        "Discount Amount (USD)", "Discounted Price (USD)"]
    assert ws["A2"].fill.fgColor.rgb.endswith("DBDBDB")
    producto = _fila(ws, "ECS 1")
    assert producto[2].value == "LA-Santiago"
    assert producto[4].value == "Pay-per-use"
    assert producto[8].font.color.rgb.endswith("CD2626")
    assert producto[8].value == pytest.approx(r.quoted_totals["USD"])
    # Las sub-líneas van indentadas y en gris, con el detalle mergeado B:D.
    sub = _fila(ws, "  ECS")
    assert sub[0].fill.fgColor.rgb.endswith("F5F5F5")
    assert sub[0].font.color.rgb.endswith("8F8F8F")
    assert "s6.large.2" in sub[1].value and "730 hours" in sub[1].value
    assert any(m.min_col == 2 and m.max_col == 4 and m.min_row == sub[0].row
               for m in ws.merged_cells.ranges)
    # Anchos y altos distintos, como el export real.
    assert ws.column_dimensions["A"].width == 30
    assert ws.column_dimensions["C"].width == 50
    assert ws.row_dimensions[producto[0].row].height == 40


def test_export_pone_el_total_por_moneda():
    r = quote_ecs(_req(), allow_bss=False)
    ws = _wb(r)
    total = _fila(ws, "Total Price")
    assert total[8].value == pytest.approx(r.quoted_totals["USD"])
    assert total[8].font.color.rgb.endswith("CD2626")
    assert any("Pay-per-use" in t and "730 hours/month" in t for t in _textos(ws))


def test_export_deja_vacia_la_celda_de_una_linea_sin_precio():
    """Vacía, no 0: un 0 se suma y abarata la cotización."""
    r = quote_ecs(_req(), allow_bss=False)
    ws = _wb(r)
    fila_disco = _fila(ws, "  EVS")
    assert fila_disco[8].value in (None, "")     # columna Discounted Price
    assert "no price" in fila_disco[1].value     # el motivo, en la descripción


def test_export_declara_la_fuente_del_precio():
    r = quote_ecs(_req(), allow_bss=False)
    assert any("Offline list catalog" in t for t in _textos(_wb(r)))


def test_export_sin_lineas_con_precio_no_inventa_un_total():
    r = quote_ecs(_req(flavor="no.existe.99"), allow_bss=False)
    textos = _textos(_wb(r))
    assert any("No priced lines" in t for t in textos)
    assert not any(t.startswith("Total Price") for t in textos)


def test_export_trae_la_hoja_simplified_con_una_fila_por_producto():
    """La calculadora exporta dos hojas; la Simplified resume cada producto en
    una fila con las specs de sus sub-líneas y el precio unitario."""
    import io

    from openpyxl import load_workbook
    r = quote_ecs(_req(eip_mbps=5), allow_bss=False)
    wb = load_workbook(io.BytesIO(quote_export.to_bytes(r, "x", "la-south-2")))
    assert wb.sheetnames == ["Price Calculator (Detailed)", "Price Calculator (Simplified)"]
    ws = wb["Price Calculator (Simplified)"]
    assert [c.value for c in ws[2]][:9] == ["Service", "Description", "Region", "AZ",
                                            "Billing Mode", "Purchase Amount", "Unit",
                                            "Quantity", "Specifications"]
    productos = []
    for row in ws.iter_rows(min_row=3):
        if str(row[0].value or "").startswith(("Total", "No priced")):
            break
        productos.append(row)
    assert len(productos) == 1                    # ECS + EVS + EIP: un solo producto
    assert "s6.large.2" in productos[0][8].value
    assert ws.row_dimensions[productos[0][0].row].height == 100


def test_export_recorta_las_notas_largas_y_las_deja_en_un_comentario():
    """El resolver escribe tres veces "t7.x is cheaper … but was not chosen";
    en la celda va la primera y el resto en el comentario, si no la fila se
    vuelve un párrafo."""
    from app.quote_pricing import QuoteLine, QuoteResult
    nota = " · ".join(f"t7.large.{i} is cheaper but was not chosen: burstable" for i in (1, 2, 3))
    ln = QuoteLine(kind="ecs", spec="x0.2u.4g.linux", region="la-south-2", qty=1,
                   label="ECS", amount=33.58, currency="USD", note=nota, status="QUOTED")
    r = QuoteResult(lines=[ln], quoted_totals={"USD": 33.58}, totals={"USD": 33.58})
    ws = _wb(r)
    sub = _fila(ws, "  ECS")
    assert "t7.large.1" in sub[1].value and "t7.large.2" not in sub[1].value
    assert sub[1].value.endswith("(…)")
    assert sub[1].comment is not None and "t7.large.3" in sub[1].comment.text


def test_export_no_pinta_de_rojo_un_costo_de_origen_sin_cotizar():
    """Una línea passthrough trae amount = costo de AWS para que cierre la
    reconciliación; en la planilla no puede ir en rojo junto a los precios de
    Huawei como si lo fuera, ni sumarse al Total Price."""
    import io

    from openpyxl import load_workbook

    from app.quote_pricing import QuoteLine, QuoteResult, compute_totals_by_status
    lineas = [
        QuoteLine(kind="ecs", spec="x0.2u.4g.linux", region="la-south-2", qty=1,
                  label="ECS", amount=33.58, currency="USD", status="QUOTED", source_cost=65.0),
        QuoteLine(kind="passthrough", spec="n/a", region="la-south-2", qty=1,
                  label="Lambda", amount=35.0, currency="USD", status="PASSTHROUGH",
                  source_cost=35.0),
    ]
    r = QuoteResult(lines=lineas, source="catalog")
    r.quoted_totals, r.passthrough_totals, r.not_covered_totals = compute_totals_by_status(lineas)
    wb = load_workbook(io.BytesIO(quote_export.to_bytes(r, "x", "la-south-2")))
    ws = wb["Price Calculator (Detailed)"]
    lambda_ = _fila(ws, "Not quoted 1")
    assert lambda_[4].value == "Source cost (not quoted)"
    assert lambda_[8].font.color.rgb.endswith("8F8F8F")
    assert _fila(ws, "Total Price")[8].value == pytest.approx(33.58)
    assert _fila(ws, "Not quoted (source cost)")[8].value == pytest.approx(35.0)
    # Con costo de origen aparece la tercera hoja, la de reconciliación.
    assert wb.sheetnames[-1] == "Reconciliation"


def test_export_el_descuento_del_producto_es_la_suma_del_de_sus_lineas():
    """BSS devuelve `official_amount` para la ECS pero no para el disco. Sumar
    los oficiales crudos daba un "original" del producto (100) menor que su
    final (85): el descuento salía 15 arriba y 20 en la sub-línea de abajo."""
    from app.quote_pricing import QuoteLine, QuoteResult
    ecs = QuoteLine(kind="ecs", spec="x0.2u.4g.linux", region="la-south-2", qty=1, label="ECS",
                    amount=80.0, official_amount=100.0, currency="USD", status="QUOTED", group="web")
    evs = QuoteLine(kind="evs", spec="GPSSD", region="la-south-2", qty=1, size=40, label="EVS",
                    amount=5.0, currency="USD", status="QUOTED", group="web")
    r = QuoteResult(lines=[ecs, evs], quoted_totals={"USD": 85.0}, totals={"USD": 85.0})
    ws = _wb(r)
    prod = _fila(ws, "ECS 1")
    assert (prod[6].value, prod[7].value, prod[8].value) == (105.0, 20.0, 85.0)
    total = _fila(ws, "Total Price")
    assert (total[6].value, total[7].value, total[8].value) == (105.0, 20.0, 85.0)


def test_export_un_producto_cotizado_no_suma_el_costo_de_origen_de_una_linea_passthrough():
    """En una migración la ECS puede quedar passthrough (amount = costo de AWS)
    y el disco del mismo servidor cotizado en Huawei. El producto sumaba los
    dos y los mostraba en rojo como precio de Huawei."""
    from app.quote_pricing import QuoteLine, QuoteResult
    ecs = QuoteLine(kind="ecs", spec="x0.2u.4g.linux", region="la-south-2", qty=1, label="ECS",
                    amount=65.0, currency="USD", status="PASSTHROUGH", source_cost=65.0,
                    source="cloud_bill", group="web")
    evs = QuoteLine(kind="evs", spec="GPSSD", region="la-south-2", qty=1, size=40, label="EVS",
                    amount=5.0, currency="USD", status="QUOTED", group="web")
    r = QuoteResult(lines=[ecs, evs], quoted_totals={"USD": 5.0},
                    passthrough_totals={"USD": 65.0}, totals={"USD": 70.0})
    ws = _wb(r)
    prod = _fila(ws, "ECS 1")
    assert prod[8].value == 5.0
    assert prod[8].font.color.rgb.endswith("CD2626")
    # El costo de origen no compró horas de nada: sin "730 hours".
    assert "730 hours" not in _fila(ws, "  ECS")[1].value
    assert "730 hours" in _fila(ws, "  EVS")[1].value


def test_export_en_prepago_la_sublinea_dice_el_periodo_y_no_730_horas():
    """El `amount` prepago es el total del año; "730 hours" al lado lo hacía
    leer como un mensual."""
    from app.quote_pricing import PERIOD_YEAR, QuoteLine, QuoteResult
    ln = QuoteLine(kind="ecs", spec="x0.2u.4g.linux", region="la-south-2", qty=1, label="ECS",
                   amount=300.0, currency="USD", status="QUOTED")
    r = QuoteResult(lines=[ln], billing_mode="prepaid", period_type=PERIOD_YEAR, period_num=1,
                    quoted_totals={"USD": 300.0}, totals={"USD": 300.0})
    sub = _fila(_wb(r), "  ECS")
    assert "1 year" in sub[1].value and "730 hours" not in sub[1].value


def test_export_una_nota_larga_recortada_no_duplica_los_puntos_suspensivos():
    """Cortar en 140 y además agregar " (…)" dejaba "… (…)" al final."""
    from app.quote_export import _corta
    corta = _corta("x" * 200 + " · otra")
    assert corta.endswith("…") and not corta.endswith("… (…)")
    assert _corta("corta · otra") == "corta (…)"


# --- Lenguaje coloquial: alias de disco y defaults --------------------------


def test_el_tipo_de_disco_acepta_como_se_dice_hablando():
    """Quien cotiza pide "general purpose", no "GPSSD"."""
    from app.quote_service import normalize_disk_type

    assert normalize_disk_type("general purpose") == "GPSSD"
    assert normalize_disk_type("General Purpose SSD") == "GPSSD"
    assert normalize_disk_type("high io") == "SAS"
    assert normalize_disk_type("sata") == "SATA"
    assert normalize_disk_type("GPSSD") == "GPSSD"


def test_sin_tipo_de_disco_se_usa_proposito_general():
    """Regla del usuario: el criterio por defecto es disco de propósito general.

    Reemplaza a la regla vieja de preguntar el tipo. El tipo sigue cambiando el
    precio —si se pide otro se cotiza ese— pero lo más común ya no se pregunta.
    """
    from app.quote_service import DEFAULT_DISK_TYPE, normalize_disk_type

    assert DEFAULT_DISK_TYPE == "GPSSD"
    assert normalize_disk_type("") == "GPSSD"
    assert normalize_disk_type(None) == "GPSSD"
    assert Disk("", 40).type_ == "GPSSD"


# --- Spot: el on-demand con descuento, no un precio de Huawei ---------------
# Huawei no publica precio de spot: la calculadora marca cada flavor como
# "Dynamic Price Spot" y no hay producto de spot ni en BSS ni en el catálogo.
# Cotizar spot es cotizar on-demand y descontar, y eso tiene dos reglas que se
# prestan a error: el descuento va SÓLO al compute, y la línea tiene que decir
# que es una estimación.


def _spot(**kw):
    """Cotiza el mismo pedido en on-demand y en spot. Devuelve (od, spot)."""
    od = quote_ecs(_req(**kw), allow_bss=False)
    sp = quote_ecs(_req(billing_mode="spot", **kw), allow_bss=False)
    return od, sp


def test_spot_descuenta_el_compute():
    """Antes de esto `billing_mode="spot"` no existía y las VMs de spot se
    cotizaban a precio on-demand: 3.588 USD/mes para 43 VMs que iban a salir
    bastante menos."""
    od, sp = _spot(region="sa-brazil-1")
    ecs_od = next(ln for ln in od.lines if ln.kind == "ecs")
    ecs_sp = next(ln for ln in sp.lines if ln.kind == "ecs")
    assert ecs_od.amount and ecs_sp.amount
    esperado = round(ecs_od.amount * (1 - quote_pricing.SPOT_DISCOUNT), 2)
    assert ecs_sp.amount == pytest.approx(esperado, rel=1e-6)


def test_spot_no_descuenta_el_disco():
    """El disco de una instancia spot se factura igual. Descontarlo daría una
    cotización barata y falsa: en el inventario real el disco era el 43% del
    total del grupo spot, así que el error no sería chico.

    Los montos se ponen a mano porque el catálogo offline no cotiza disco: si
    se comparara una cotización offline, los dos lados serían None y el test
    pasaría sin probar nada.
    """
    lines = build_lines(_req(data_disks=[Disk("GPSSD", 100)], billing_mode="spot"))
    for ln in lines:
        ln.amount, ln.unit_price = 100.0, 0.1
    quote_pricing.aplicar_spot(lines)
    discos = [ln for ln in lines if ln.kind == "evs"]
    assert len(discos) == 2
    assert all(ln.amount == 100.0 and ln.unit_price == 0.1 for ln in discos)
    compute = next(ln for ln in lines if ln.kind == "ecs")
    assert compute.amount < 100.0


def test_spot_no_descuenta_la_licencia_de_windows():
    """La licencia es un producto aparte del compute y no tiene precio de spot."""
    lines = build_lines(_req(os_type="windows", billing_mode="spot"))
    lic = next(ln for ln in lines if ln.kind == "windows_license")
    lic.amount, lic.unit_price = 10.0, 0.01
    quote_pricing.aplicar_spot(lines)
    assert lic.amount == 10.0 and lic.unit_price == 0.01


def test_spot_deja_dicho_que_es_una_estimacion():
    """Un número que no es ni el de lista ni uno que Huawei cotizó no puede ir
    a una planilla del cliente sin decir de dónde salió."""
    _, sp = _spot(region="sa-brazil-1")
    ecs = next(ln for ln in sp.lines if ln.kind == "ecs")
    assert "spot estimate" in (ecs.note or "")
    assert any("Dynamic Price Spot" in w for w in sp.warnings)


def test_spot_guarda_el_precio_de_lista():
    """`official_amount` queda con el on-demand para poder ver el descuento."""
    od, sp = _spot(region="sa-brazil-1")
    ecs_od = next(ln for ln in od.lines if ln.kind == "ecs")
    ecs_sp = next(ln for ln in sp.lines if ln.kind == "ecs")
    assert ecs_sp.official_amount == ecs_od.amount


def test_spot_se_ratea_contra_el_catalogo_igual_que_on_demand():
    """`rate_from_catalog` no conoce ningún modo "spot": si se le pasara el
    modo sin traducir, buscaría un precio que no existe y la línea quedaría en
    "no price for billing mode spot" en vez de cotizada."""
    _, sp = _spot(region="sa-brazil-1")
    ecs = next(ln for ln in sp.lines if ln.kind == "ecs")
    assert ecs.amount is not None and ecs.error is None


@pytest.mark.parametrize("d", [-0.1, 1.0, 1.5])
def test_un_descuento_de_spot_fuera_de_rango_es_error(d):
    """El descuento es una fracción (0.095 = 9,5%). Un 9.5 mal pasado dejaría
    el compute en negativo."""
    lines = build_lines(_req())
    with pytest.raises(ValueError, match="between 0 and 1"):
        quote_pricing.aplicar_spot(lines, discount=d)


def test_el_excel_rotula_el_spot_como_estimado():
    """En la planilla el modo tiene que leerse distinto de un precio cotizado."""
    _, sp = _spot(region="sa-brazil-1")
    wb = quote_export.build_workbook(sp, "Spot", "sa-brazil-1")
    ws = wb["Price Calculator (Detailed)"]
    texto = " ".join(str(c.value) for f in ws.iter_rows() for c in f if c.value)
    assert "Spot (estimated)" in texto


# --- Reserva: el precio del RI, no el de pay-per-use ------------------------
# Lo que se encontró en la cotización de 220 VMs: las 158 máquinas reservadas
# salían al precio de pay-per-use. `price_package` mandaba el modo "reserved"
# al rateo on-demand, y ahí tanto el catálogo local como la API de rating de
# BSS le contestan el precio on-demand sin avisar que eso no es una reserva.
# La rama que sí sabía usar `ri_hourly` sólo se alcanzaba cuando BSS fallaba.


def test_reserved_no_se_cotiza_al_precio_de_pay_per_use():
    """EL bug: con el rateo disponible, "reserved" devolvía el precio
    on-demand. El test pide las dos cotizaciones por el camino de producción
    (allow_bss por default, que ratea del catálogo local) porque con
    allow_bss=False el bug no se veía: sin rateo caía a la rama del catálogo,
    que era la única que miraba `ri_hourly`."""
    od = quote_ecs(_req(region="sa-brazil-1"))
    ri = quote_ecs(_req(region="sa-brazil-1", billing_mode="reserved"))
    ecs_od = next(ln for ln in od.lines if ln.kind == "ecs")
    ecs_ri = next(ln for ln in ri.lines if ln.kind == "ecs")
    assert ecs_od.amount and ecs_ri.amount
    assert ecs_ri.amount < ecs_od.amount


def test_reserved_cobra_el_horario_efectivo_del_ri():
    """La hora efectiva por instancia tiene que ser `ri_hourly`.

    Se mide sobre el importe y no sobre `unit_price` porque `unit_price` no
    significa lo mismo en los dos rateos: `_rate_from_catalog_db` lo guarda con
    qty adentro y `rate_from_catalog` sin qty. El importe sí es comparable
    siempre.
    """
    ri = quote_ecs(_req(region="sa-brazil-1", qty=3, billing_mode="reserved"))
    ecs = next(ln for ln in ri.lines if ln.kind == "ecs")
    precio = ecs_pricing.lookup_price("sa-brazil-1", "s6.large.2")
    assert precio and precio.get("ri_hourly")
    horaria = ecs.amount / (quote_pricing.HOURS_PER_MONTH * 3)
    assert horaria == pytest.approx(precio["ri_hourly"], rel=1e-3)


def test_la_reserva_no_tira_el_descuento_de_la_cuenta():
    """El descuento de la reserva se aplica como factor sobre lo que ya estaba
    rateado. Pisar el importe con el precio de lista del RI le sacaría a la
    línea el descuento del contrato cuando el rateo lo hizo BSS."""
    ln = QuoteLine(kind="ecs", spec="s6.large.2", region="sa-brazil-1",
                   amount=100.0, unit_price=0.1, source="bss")
    assert quote_pricing.aplicar_ri([ln]) == 0
    precio = ecs_pricing.lookup_price("sa-brazil-1", "s6.large.2")
    factor = precio["ri_hourly"] / precio["ondemand_hourly"]
    assert ln.amount == pytest.approx(round(100.0 * factor, 2))
    assert ln.unit_price == pytest.approx(0.1 * factor)


def test_la_reserva_no_toca_el_disco():
    """Una reserva es de capacidad de cómputo: el disco se factura aparte y al
    precio que le toque. Aplicarle el precio del RI al disco no tiene sentido y
    además el catálogo no tiene precio de disco, así que la línea se quedaría
    sin importe — y el disco es el 42% de la cotización real.

    Los montos van a mano porque el catálogo offline no cotiza disco: si se
    comparara una cotización offline los dos lados serían None.
    """
    lines = build_lines(_req(data_disks=[Disk("GPSSD", 100)],
                             billing_mode="reserved"))
    for ln in lines:
        ln.amount, ln.unit_price = 100.0, 0.1
    quote_pricing.aplicar_ri(lines)
    discos = [ln for ln in lines if ln.kind == "evs"]
    assert len(discos) == 2
    assert all(ln.amount == 100.0 and ln.unit_price == 0.1 for ln in discos)


def test_la_reserva_guarda_el_pay_per_use_como_precio_de_lista():
    """`official_amount` queda con el on-demand para que el Excel muestre el
    ahorro de reservar en "Discount Amount". Sin eso la planilla muestra el
    precio del RI sin contra qué compararlo."""
    od = quote_ecs(_req(region="sa-brazil-1"))
    ri = quote_ecs(_req(region="sa-brazil-1", billing_mode="reserved"))
    ecs_od = next(ln for ln in od.lines if ln.kind == "ecs")
    ecs_ri = next(ln for ln in ri.lines if ln.kind == "ecs")
    assert ecs_ri.official_amount == ecs_od.amount


def test_la_reserva_dice_que_cubre_solo_el_computo():
    """El que lee la planilla tiene que saber que el disco no está reservado,
    o va a creer que todo el total está cubierto por el compromiso de 1 año."""
    ri = quote_ecs(_req(region="sa-brazil-1", billing_mode="reserved"))
    ecs = next(ln for ln in ri.lines if ln.kind == "ecs")
    assert "RI discount" in (ecs.note or "")
    assert any("compute only" in w for w in ri.warnings)


def test_un_flavor_sin_precio_de_ri_no_baja_el_total_en_silencio():
    """Si el catálogo no tiene RI para el flavor, la línea se queda con el
    precio de pay-per-use y lo dice. Dejarla sin importe sacaría la máquina del
    total y daría una cotización barata y falsa."""
    ln = QuoteLine(kind="ecs", spec="inventado.9u.9g", region="sa-brazil-1",
                   amount=100.0, unit_price=0.1)
    sin_precio = quote_pricing.aplicar_ri([ln])
    assert sin_precio == 1
    assert ln.amount == 100.0 and ln.unit_price == 0.1
    assert "no 1-year RI price" in (ln.note or "")


# --- El resource_type por spec ----------------------------------------------


def _catalogo_rds(tmp_path):
    """Catálogo mínimo con los dos RDS que tienen resource_type distinto."""
    from app.bss_catalog import save_catalog

    db = tmp_path / "rt.db"
    save_catalog({
        "region": "la-south-2",
        "scraped_at": "2026-10-23T00:00:00+00:00",
        "services": [], "resource_types": [], "specs": [], "flavors": [],
        "prices": [
            {"resource_spec": "rds.mysql.n1.large.2.ha",
             "service_type_code": "hws.service.type.rds",
             "resource_type_code": "hws.resource.type.rds.vm",
             "region": "la-south-2", "hourly_price": 0.21, "currency": "USD",
             "billing_mode": "on_demand"},
            {"resource_spec": "rds.mssql.spec.n1.web.large.2",
             "service_type_code": "hws.service.type.rds",
             "resource_type_code": "hws.resource.type.rds.instance",
             "region": "la-south-2", "hourly_price": 0.34, "currency": "USD",
             "billing_mode": "on_demand"},
        ],
    }, str(db))
    return db


def test_dos_rds_de_la_misma_familia_piden_resource_types_distintos(tmp_path, monkeypatch):
    """`PRODUCTS["rds"]` manda un solo resource_type para toda la familia, pero
    BSS los tiene separados: `rds.mysql.*` en `.rds.vm` y `rds.mssql.spec.*` en
    `.rds.instance`. Mandar el de la familia hacía que una de las dos volviera
    400 "Can not find product": se quedaba sin precio y el lote se re-rateaba
    línea por línea, pagando N requests a BSS por un mapeo mal puesto."""
    import app.bss_catalog as bc

    monkeypatch.setattr(bc, "_DEFAULT_DB", _catalogo_rds(tmp_path))
    lns = [
        QuoteLine(kind="rds", spec="rds.mysql.n1.large.2.ha", region="la-south-2"),
        QuoteLine(kind="rds", spec="rds.mssql.spec.n1.web.large.2", region="la-south-2"),
    ]
    infos = quote_pricing._demand_product_infos(lns)
    assert [i.resource_type for i in infos] == [
        "hws.resource.type.rds.vm",
        "hws.resource.type.rds.instance",
    ]
    # El cloud_service_type sí es de la familia y no se toca.
    assert {i.cloud_service_type for i in infos} == {"hws.service.type.rds"}


def test_el_prepago_resuelve_el_resource_type_igual_que_el_on_demand(tmp_path, monkeypatch):
    """El bug estaba en los dos armadores. Arreglar sólo el de on-demand dejaba
    la cotización anual rota, que es justo la que se le manda al cliente."""
    import app.bss_catalog as bc

    monkeypatch.setattr(bc, "_DEFAULT_DB", _catalogo_rds(tmp_path))
    infos = quote_pricing._period_product_infos(
        [QuoteLine(kind="rds", spec="rds.mssql.spec.n1.web.large.2", region="la-south-2")],
        PERIOD_YEAR, 1,
    )
    assert infos[0].resource_type == "hws.resource.type.rds.instance"


def test_un_spec_que_el_catalogo_no_conoce_usa_el_resource_type_de_products(
    tmp_path, monkeypatch
):
    """Sin catálogo (o con un spec nuevo) tiene que seguir cotizando con el
    default de PRODUCTS: resolver desde el catálogo es una mejora, no un
    requisito nuevo para poder ratear."""
    import app.bss_catalog as bc

    monkeypatch.setattr(bc, "_DEFAULT_DB", tmp_path / "no-existe.db")
    infos = quote_pricing._demand_product_infos(
        [QuoteLine(kind="ecs", spec="s6.large.2.linux", region="la-south-2")]
    )
    assert infos[0].resource_type == quote_pricing.PRODUCTS["ecs"].resource_type


def test_ningun_resource_type_de_products_es_el_que_no_existe():
    """`hws.resource.type.rds` no existe en BSS: no está en los 26
    resource_types que devolvió su propio `list_resource_types`. Que quede
    asentado para que nadie lo reponga como default."""
    tipos = {c.resource_type for c in quote_pricing.PRODUCTS.values()}
    assert "hws.resource.type.rds" not in tipos


def test_waf_dedicado_y_cloud_mode_no_comparten_resource_type():
    """Los dos apuntaban a `hws.resource.type.waf`. Cloud Mode se factura por
    dominio+reglas+requests y la instancia dedicada por hora: son dos productos
    distintos y la calculadora le asigna `.waf.instance` a
    `waf.instance.professional`. Ninguno de los dos specs tenía filas rateadas
    por BSS, así que el mapeo compartido nunca se probó."""
    waf = quote_pricing.PRODUCTS["waf"]
    dedicado = quote_pricing.PRODUCTS["waf_dedicated"]
    assert dedicado.resource_type == "hws.resource.type.waf.instance"
    assert dedicado.resource_type != waf.resource_type


def test_apig_no_usa_el_resource_type_que_no_existe():
    """Era `hws.resource.type.apig`, que no existe en BSS. Los specs son los
    tiers (BASIC/PROFESSIONAL/…) y van por `.apig.instance`."""
    assert (quote_pricing.PRODUCTS["apig"].resource_type
            == "hws.resource.type.apig.instance")
    tipos = {c.resource_type for c in quote_pricing.PRODUCTS.values()}
    assert "hws.resource.type.apig" not in tipos


def test_el_acelerador_y_el_trafico_de_ga_son_dos_productos():
    """Como la EIP (IP + ancho de banda): `ga` es el tráfico por GB y
    `ga_accelerator` la instancia por hora. Con un solo kind, cotizar GA daba
    el tráfico y se comía el costo fijo del acelerador."""
    trafico = quote_pricing.PRODUCTS["ga"]
    instancia = quote_pricing.PRODUCTS["ga_accelerator"]
    assert trafico.cloud_service_type == instancia.cloud_service_type
    assert instancia.resource_type == "hws.resource.type.accelerator"
    assert instancia.size_measure_id is None   # por instancia, no por GB
    assert trafico.size_measure_id == quote_pricing.MEASURE_GB


def test_los_volumenes_del_lote_2_se_ratean_por_gb():
    """Un volumen sin `size_measure_id` se ratea como si el precio fuera por
    instancia: BSS devuelve el precio de 1 GB y el disco de 500 GB sale 500
    veces más barato."""
    for kind in ("dws_storage", "dds_storage", "gaussdb_storage",
                 "geminidb_storage", "modelarts_storage", "workspace_storage",
                 "evs_snapshot"):
        codes = quote_pricing.PRODUCTS[kind]
        assert codes.size_measure_id == quote_pricing.MEASURE_GB, kind
