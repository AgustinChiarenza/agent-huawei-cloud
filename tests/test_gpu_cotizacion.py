"""Tests de la cotización de instancias con GPU.

Todo lo de acá salió de cotizar un documento real: el costeo de un piloto de
un cliente de distribución, cuya línea más cara era una EC2 g4dn.xlarge con una
NVIDIA T4 (USD 400 de USD 552 del total). La cotización la devolvió como
cómputo general a USD 75.92/mes y la GPU desapareció del número sin que nada
avisara. El total quedó un 44% abajo y con cara de estar bien.

Eran tres fallas apiladas, y cada una sola bastaba para perder la GPU:
  1. `flavor_resolver` no tenía las familias GPU en ningún set de perf_type,
     así que nunca eran candidatas.
  2. `cloud_bill._build_ecs` resolvía sólo por vCPU y RAM: una g4dn.xlarge y
     una m5.xlarge declaran los mismos 4 vCPU y 16 GB.
  3. `infra_normalizer` ni matcheaba las familias con GPU, y además contaba
     menciones del tipo de instancia como si fueran máquinas.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")


# --- El resolver -------------------------------------------------------------

def test_las_familias_gpu_no_entran_sin_pedirlo():
    """Quien pide 4 vCPU y 16 GB no quiere pagar una T4 que no va a usar. Las
    GPU tienen que quedar fuera de las estrategias normales: el set existe
    aparte y no se une a PERF_GENERAL ni a PERF_ESPECIALIZADA."""
    from app.flavor_resolver import PERF_ESPECIALIZADA, PERF_GENERAL, PERF_GPU

    assert sorted(PERF_GPU) == ["gpu"]
    assert not (PERF_GPU & PERF_GENERAL)
    assert not (PERF_GPU & PERF_ESPECIALIZADA)


def test_el_resolver_acepta_el_flag_gpu():
    """Sin el parámetro no hay forma de pedir una GPU: el resolver mira sólo
    vCPU y RAM y siempre devuelve cómputo general."""
    import inspect

    from app import flavor_resolver

    params = inspect.signature(flavor_resolver.resolve).parameters

    assert "gpu" in params, "resolve() no expone el eje de GPU"
    assert params["gpu"].default is False, "la GPU no puede ser el default"


def test_con_gpu_el_resolver_solo_mira_familias_gpu(monkeypatch):
    """El riesgo real es el fallback: si no hay GPU que cumpla, devolver un
    flavor de cómputo general es cambiar la máquina y cotizarla a un quinto.
    Tiene que fallar fuerte en vez de entregar otra cosa."""
    from app import flavor_resolver
    from app.flavor_resolver import FlavorError, FlavorSpec

    # Sólo cómputo general en la región: el pedido con GPU no se puede cumplir.
    monkeypatch.setattr(flavor_resolver, "list_flavors", lambda *a, **k: [
        FlavorSpec(name="x0.4u.16g", vcpus=4, ram_gb=16.0, perf_type="normal"),
        FlavorSpec(name="s6.xlarge.4", vcpus=4, ram_gb=16.0, perf_type="computingv3"),
    ])

    try:
        flavor_resolver.resolve(region="la-south-2", vcpus=4, ram_gb=16.0, gpu=True)
    except FlavorError as e:
        assert "GPU" in str(e), f"el error no dice que falta GPU: {e}"
    else:
        raise AssertionError("resolvió un pedido con GPU usando cómputo general")


def test_sin_gpu_el_pedido_normal_sigue_funcionando(monkeypatch):
    """El flag es nuevo y no puede cambiar lo que ya cotizaba: un pedido sin
    GPU en una región que SÍ tiene GPU no puede empezar a elegirla."""
    from app import flavor_resolver
    from app.flavor_resolver import FlavorSpec

    monkeypatch.setattr(flavor_resolver, "list_flavors", lambda *a, **k: [
        FlavorSpec(name="x0.4u.16g", vcpus=4, ram_gb=16.0, perf_type="normal"),
        FlavorSpec(name="g6.xlarge.4", vcpus=4, ram_gb=16.0, perf_type="gpu"),
    ])
    monkeypatch.setattr(flavor_resolver, "_precios", lambda nombres, *a, **k: {
        "x0.4u.16g": (0.104, "USD", None),
        "g6.xlarge.4": (0.526, "USD", None),
    })

    r = flavor_resolver.resolve(region="la-south-2", vcpus=4, ram_gb=16.0)

    assert r.elegido.flavor.name == "x0.4u.16g"


def test_con_gpu_elige_la_gpu_aunque_sea_mas_cara(monkeypatch):
    """La g6.xlarge.4 sale 5 veces la x0.4u.16g con los mismos vCPU y RAM. El
    criterio de "el más barato que cumple" no puede cruzar a cómputo general,
    porque entonces el flag no sirve para nada."""
    from app import flavor_resolver
    from app.flavor_resolver import FlavorSpec

    monkeypatch.setattr(flavor_resolver, "list_flavors", lambda *a, **k: [
        FlavorSpec(name="x0.4u.16g", vcpus=4, ram_gb=16.0, perf_type="normal"),
        FlavorSpec(name="g6.xlarge.4", vcpus=4, ram_gb=16.0, perf_type="gpu"),
    ])
    monkeypatch.setattr(flavor_resolver, "_precios", lambda nombres, *a, **k: {
        "x0.4u.16g": (0.104, "USD", None),
        "g6.xlarge.4": (0.526, "USD", None),
    })

    r = flavor_resolver.resolve(region="la-south-2", vcpus=4, ram_gb=16.0, gpu=True)

    assert r.elegido.flavor.name == "g6.xlarge.4"
    assert r.elegido.flavor.perf_type == "gpu"


def test_con_gpu_no_se_ofrece_una_burstable_como_alternativa(monkeypatch):
    """Una t7 no es alternativa de una T4 ni "para mirar". Ofrecerla como la
    opción barata invita a cerrar la cotización con otra máquina."""
    from app import flavor_resolver
    from app.flavor_resolver import FlavorSpec

    monkeypatch.setattr(flavor_resolver, "list_flavors", lambda *a, **k: [
        FlavorSpec(name="g6.xlarge.4", vcpus=4, ram_gb=16.0, perf_type="gpu"),
        FlavorSpec(name="t7.xlarge.4", vcpus=4, ram_gb=16.0, perf_type="entry"),
    ])
    monkeypatch.setattr(flavor_resolver, "_precios", lambda nombres, *a, **k: {
        "g6.xlarge.4": (0.526, "USD", None),
        "t7.xlarge.4": (0.0303, "USD", None),
    })

    r = flavor_resolver.resolve(region="la-south-2", vcpus=4, ram_gb=16.0, gpu=True)

    assert r.elegido.flavor.name == "g6.xlarge.4"
    nombres = [c.flavor.name for c in r.alternativas + r.descartados]
    assert "t7.xlarge.4" not in nombres, "ofreció una burstable para un pedido con GPU"


# --- La detección por tipo de instancia --------------------------------------

def test_las_instancias_con_acelerador_se_detectan_por_familia():
    """Es la red de contención para cuando el modelo no manda `gpu=True`: el
    tipo de instancia alcanza para saberlo. Se mira la family y no una lista de
    specs completos, porque una lista de specs queda vieja en silencio."""
    from app.cloud_bill import _tiene_gpu

    for spec in ("g4dn.xlarge", "g5.2xlarge", "p3.2xlarge", "p4d.24xlarge",
                 "inf2.xlarge", "trn1.2xlarge", "G4DN.XLARGE"):
        assert _tiene_gpu(spec), f"{spec} tiene acelerador y no se detectó"

    for spec in ("m5.xlarge", "t3.medium", "r5.2xlarge", "c5.large", "", "x0.4u.16g"):
        assert not _tiene_gpu(spec), f"{spec} no tiene GPU y se marcó como que sí"


def test_azure_y_gcp_tambien_se_detectan():
    """No nombran como AWS: no hay punto que separe la familia del tamaño.
    Partir por "." dejaba el nombre entero como familia y no matcheaba nada, así
    que un bill de Azure con GPU se cotizaba como cómputo general."""
    from app.cloud_bill import _tiene_gpu

    for spec in ("Standard_NC6s_v3", "NC24ads_A100_v4", "ND96asr_v4",
                 "NV36ads_A10_v5", "a2-highgpu-1g", "a3-megagpu-8g",
                 "g2-standard-4"):
        assert _tiene_gpu(spec), f"{spec} tiene GPU y no se detectó"

    # Los que empiezan parecido pero no son GPU. `nd`/`nv`/`nc` piden un dígito
    # atrás justamente por esto: sin él, cualquier cosa que arranque con "nc"
    # entraba como GPU.
    for spec in ("Standard_D4s_v5", "Standard_E8as_v5", "n2-standard-4",
                 "c3-highmem-8", "ncache-node"):
        assert not _tiene_gpu(spec), f"{spec} no tiene GPU y se marcó como que sí"


def test_el_item_del_bill_lleva_el_flag_gpu():
    """Sin el campo, `_build_ecs` no tiene de dónde leerlo y el único camino
    sería el `spec`, que el modelo puede mandar vacío."""
    from app.cloud_bill import BillItem

    it = BillItem(kind="ecs", label="EC2 GPU", gpu=True)

    assert it.gpu is True
    assert BillItem(kind="ecs", label="x").gpu is False


def test_las_dos_tools_exponen_gpu_en_el_schema():
    """El modelo sólo puede mandar lo que el schema declara. Las dos puertas
    reciben inventarios con GPU: `cotizar_factura` desde un bill y
    `cotizar_infra` desde un relevamiento."""
    from app.agent.local_tools import _FACTURA_ITEM_SCHEMA, _INFRA_SCHEMA

    assert "gpu" in _FACTURA_ITEM_SCHEMA["properties"]
    assert "gpu" in _INFRA_SCHEMA["properties"]["items"]["items"]["properties"]


# --- El normalizador ---------------------------------------------------------

def test_el_normalizador_ve_las_instancias_con_gpu():
    """El regex anterior era por familia (`m5\\.\\w+`, `t3a?\\.\\w+`) y no tenía
    ninguna familia con acelerador, así que la g4dn.xlarge no entraba: el ítem
    más caro del documento no aparecía en la lista normalizada."""
    from app.infra_normalizer import _parsear_ec2

    items = _parsear_ec2("Instancia de cómputo con GPU | EC2 g4dn.xlarge: 4 vCPU, 16 GiB")

    assert len(items) == 1, f"esperaba 1 item, salieron {len(items)}"
    assert items[0]["spec"] == "g4dn.xlarge"
    assert items[0]["gpu"] is True
    assert items[0]["vcpus"] == 4
    assert items[0]["ram_gb"] == 16.0


def test_la_cantidad_no_sale_de_contar_menciones():
    """Era el bug más caro del módulo. Un documento nombra el tipo en la tabla
    y otra vez en la prosa que lo justifica, y salían dos máquinas. Peor: una
    t3.small mencionada tres veces, y sólo como alternativa descartada, salía
    como tres servidores a cotizar. Nada daba error: la lista normalizada se le
    entrega al modelo como dato bueno."""
    from app.infra_normalizer import _parsear_ec2

    texto = (
        "Backend de gestión | EC2 t3.medium (2 vCPU, 4 GiB) | Permanente\n"
        "`t3.medium` es el tamaño recomendado. Sus 4 GiB alojan la API.\n"
        "Una t3.medium más chica no deja margen ante picos.\n"
    )
    items = _parsear_ec2(texto)

    assert len(items) == 1
    assert items[0]["qty"] == 1, f"contó menciones: qty={items[0]['qty']}"


def test_el_2_de_ec2_no_es_una_cantidad():
    """Primer intento del arreglo anterior: al buscar un número pegado al tipo
    de instancia, "EC2 g4dn.xlarge" daba qty=2 porque el 2 es el del propio
    "EC2". Duplicaba la GPU y el backend del documento."""
    from app.infra_normalizer import _parsear_ec2

    items = _parsear_ec2("EC2 g4dn.xlarge | GPU NVIDIA T4, On-Demand permanente")

    assert items[0]["qty"] == 1, f"el 2 de EC2 se leyó como cantidad: {items[0]['qty']}"


def test_una_cantidad_declarada_si_se_respeta():
    """La contracara: si el documento dice cuántas hay, hay que usar ese
    número. Un arreglo que deje todo en qty=1 rompe los inventarios que sí
    declaran la cantidad."""
    from app.infra_normalizer import _parsear_ec2

    for texto, esperado in (
        ("4x m5.xlarge para la capa web", 4),
        ("6 instancias c5.large de workers", 6),
        ("2 × g4dn.xlarge en alta disponibilidad", 2),
        ("3 nodos r5.xlarge", 3),
    ):
        items = _parsear_ec2(texto)
        assert items[0]["qty"] == esperado, f"{texto!r} dio qty={items[0]['qty']}"


def test_el_bloque_normalizado_avisa_que_puede_estar_incompleto():
    """El módulo es regex sobre el documento entero y no tiene parser para RDS,
    WAF ni CloudWatch: en el documento real se le escaparon seis líneas de las
    ocho. El bloque se le entrega al modelo como "los items a cotizar", así que
    tiene que decir explícitamente que lo que falta se cotiza leyendo el texto,
    o el modelo cotiza sólo la lista y el total sale corto."""
    from app.infra_normalizer import _formatear_items

    salida = _formatear_items([{"kind": "ecs", "spec": "m5.xlarge", "qty": 1}])

    assert "cotizalo igual leyendo el texto" in salida


def test_el_pie_no_manda_flexus_cuando_hay_gpu():
    """La nota del pie decía "los ECS van a flavors Flexus x0" siempre, y
    quedaba contradiciendo al ítem con GPU que está tres renglones más arriba.
    Dos instrucciones opuestas en el mismo bloque: el modelo elige una."""
    from app.infra_normalizer import _formatear_items

    con_gpu = _formatear_items([{"kind": "ecs", "spec": "g4dn.xlarge", "qty": 1, "gpu": True}])
    sin_gpu = _formatear_items([{"kind": "ecs", "spec": "m5.xlarge", "qty": 1}])

    assert "G6/P2s/Pi2" in con_gpu
    assert "Los ECS SIN GPU van a flavors Flexus x0" in con_gpu
    # Sin GPU el texto de siempre, para no cambiarle el prompt a lo que ya andaba.
    assert "Los ECS van a flavors Flexus x0" in sin_gpu


def test_no_se_inventa_un_lambda_con_cero_funciones():
    """Alcanzaba que la palabra "lambda" apareciera en cualquier parte para
    emitir "Lambda 0 funciones": un ítem con cero de todo, en un documento sin
    Lambda, que el modelo tiene que cotizar y no puede."""
    from app.infra_normalizer import _parsear_lambda

    assert _parsear_lambda("La arquitectura no usa lambda functions en el piloto") == []
    assert _parsear_lambda("8 funciones Lambda con 2.5M invocaciones") != []


def test_el_tamano_de_s3_sale_de_la_linea_de_s3():
    """El regex cruzaba líneas con `.*` y agarraba cualquier número: en el
    documento real devolvió 13 GB —de "13 GB mensuales de almacenamiento", una
    línea de logs— para un bucket declarado en 500 GB. 38 veces menos."""
    from app.infra_normalizer import _parsear_s3

    texto = (
        "CloudWatch | 13 GB mensuales de almacenamiento de logs | 15.00\n"
        "Amazon S3 | Almacenamiento de fotografías, hasta 500 GB | 11.50\n"
    )
    items = _parsear_s3(texto)

    assert items, "no detectó el bucket"
    assert items[0]["size"] == 500, f"tomó {items[0]['size']} GB en vez de 500"
