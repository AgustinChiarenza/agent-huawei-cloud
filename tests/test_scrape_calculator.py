"""Servicios de la calculadora pública al catálogo local.

Lo que fijan estos tests es qué se toma del payload y qué se deja afuera. Las
dos reglas que importan:

1. **Sólo planes ONDEMAND facturados por duración.** El cotizador guarda
   `unit_price` como precio por hora y deriva el mensual con HOURS_PER_MONTH.
   Un plan por millón de requests o por Mbps-mes tiene un `amount` que no es
   horario, y tomarlo igual produciría un total inventado.
2. **La calculadora no es consistente con la capitalización.** TaurusDB manda
   `cpu`/`mem` y RDS for MariaDB manda `CPU`/`Memory`: leer sólo una forma
   descartaba los 72 specs de MariaDB sin decir nada.
"""
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import scrape_calculator as sc


def _plan(mode, amount, factor="duration"):
    return {"billingMode": mode, "amount": amount, "usageFactor": factor}


def _vm_minuscula(spec, cpu, mem_gb, precio):
    """La forma de TaurusDB: `cpu`/`mem` y `mem:NMB` en el desc."""
    return {
        "resourceSpecCode": spec, "cloudServiceType": "hws.service.type.taurus",
        "resourceType": "hws.resource.type.taurus.vm",
        "cpu": f"{cpu}BSSUNIT.pluralUnit.23",
        "mem": f"{mem_gb}BSSUNIT.pluralUnit.17",
        "productSpecSysDesc": f"mem:{mem_gb * 1024}MB;cpu:{cpu}CORE",
        "CPU Architecture": "x86",
        "planList": [_plan("YEARLY", precio * 8000), _plan("ONDEMAND", precio)],
    }


def _vm_mayuscula(spec, cpu, mem_gb, precio):
    """La forma de RDS for MariaDB: `CPU`/`Memory` y `Memory:NMB` en el desc."""
    return {
        "resourceSpecCode": spec,
        "cloudServiceType": "hws.service.type.rdsformariadb",
        "resourceType": "hws.resource.type.rdsformariadb.vm",
        "CPU": f"{cpu}BSSUNIT.pluralUnit.23",
        "Memory": f"{mem_gb}BSSUNIT.pluralUnit.17",
        "productSpecSysDesc": f"CPU:{cpu}CORE;Memory:{mem_gb * 1024}MB",
        "planList": [_plan("ONDEMAND", precio)],
    }


# --- El filtro de planes ----------------------------------------------------


def test_solo_toma_el_plan_ondemand():
    """Los MONTHLY/YEARLY son prepagos y su `amount` es el total del período:
    tomarlo como precio horario infla la cotización cuatro órdenes."""
    e = _vm_minuscula("gaussdb.mysql.large.x86.4", 4, 16, 0.26)
    assert sc.parse_instancia(e)["hourly_price"] == 0.26


def test_un_plan_que_no_se_factura_por_duracion_se_descarta():
    """GES cobra por millón de aristas y MPC por minuto de video: ahí `amount`
    no es por hora. Multiplicar eso por 730 da un número que no existe, y es
    peor que no cotizar el servicio."""
    e = _vm_minuscula("x", 4, 16, 1.25)
    e["planList"] = [_plan("ONDEMAND", 1.25, factor="count")]
    assert sc.parse_instancia(e) is None


def test_un_spec_sin_plan_ondemand_se_descarta():
    e = _vm_minuscula("x", 4, 16, 0.26)
    e["planList"] = [_plan("MONTHLY", 190)]
    assert sc.parse_instancia(e) is None


# --- La capitalización ------------------------------------------------------


def test_lee_cpu_y_mem_en_las_dos_capitalizaciones():
    """Con sólo `cpu`/`mem` en minúscula, los 72 specs de MariaDB volvían None y
    el scraper reportaba "0 instancias" sin error: una falla silenciosa."""
    a = sc.parse_instancia(_vm_minuscula("taurus.x", 4, 16, 0.26))
    b = sc.parse_instancia(_vm_mayuscula("mariadb.x1.large.2.ha", 2, 8, 0.29))
    assert (a["vcpus"], a["ram_gb"]) == (4, 16.0)
    assert (b["vcpus"], b["ram_gb"]) == (2, 8.0)


def test_los_MB_del_desc_le_ganan_al_campo_de_GB():
    """El campo de memoria viene redondeado a GB; el desc trae los MB exactos,
    que es el dato de BSS. Un flavor de 1.5 GB se guardaba como 1."""
    e = _vm_minuscula("x", 2, 1, 0.05)
    e["productSpecSysDesc"] = "mem:1536MB;cpu:2CORE"
    assert sc.parse_instancia(e)["ram_gb"] == 1.5


def test_la_arquitectura_sale_del_campo_de_la_calculadora():
    """Sin esto el resolver podía ofrecer un flavor ARM donde el origen era
    x86, que no es una migración equivalente."""
    e = _vm_minuscula("x", 4, 16, 0.26)
    e["CPU Architecture"] = "Kunpeng"
    assert sc.parse_instancia(e)["arch"] == "aarch64"
    assert sc.parse_instancia(_vm_minuscula("y", 4, 16, 0.26))["arch"] == "x86_64"


# --- Los servicios sin vCPU -------------------------------------------------


def test_un_servicio_sin_vcpu_se_toma_igual_cuando_no_se_dimensiona_por_vcpu():
    """Enterprise Switch se dimensiona por ancho de banda y pps. Exigirle
    vCPU/RAM lo descartaba entero y el servicio quedaba sin precio."""
    e = {
        "resourceSpecCode": "l2cg.medium.ha",
        "cloudServiceType": "hws.service.type.esw",
        "resourceType": "hws.resource.type.esw.instance",
        "productSpecSysDesc": "bandwidth:5Gbps;pps:1000000amount",
        "planList": [_plan("ONDEMAND", 7.5)],
    }
    assert sc.parse_instancia(e, con_flavor=False)["hourly_price"] == 7.5
    # Con flavor exigido sí se descarta: no tiene vCPU que ofrecer.
    assert sc.parse_instancia(e, con_flavor=True) is None


def test_un_servicio_sin_flavor_no_escribe_en_la_tabla_flavors(tmp_path):
    """Guardarlo con vCPU en None (o en 0) haría que el resolver lo ofreciera
    como si fuera una máquina de 0 vCPU."""
    db = tmp_path / "c.db"
    svc = sc.SERVICIOS["esw"]
    sc.guardar("la-south-2", svc,
               [{"spec": "l2cg.medium.ha", "vcpus": None, "ram_gb": None,
                 "arch": "x86_64", "hourly_price": 7.5}], [], db_path=str(db))
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM flavors").fetchone()[0] == 0
        assert conn.execute(
            "SELECT hourly_price, resource_type_code FROM prices"
        ).fetchone() == (7.5, "hws.resource.type.esw.instance")
    finally:
        conn.close()


# --- El parseo del payload --------------------------------------------------


def _payload():
    """Recorte con la forma real: el mismo spec repetido por versión de motor y
    un resource_type ajeno en la misma respuesta."""
    return {"product": {
        "taurus_taurus.vm": [
            _vm_minuscula("gaussdb.mysql.large.x86.4", 4, 16, 0.26),
            _vm_minuscula("gaussdb.mysql.large.x86.4", 4, 16, 0.26),  # repetido
            _vm_minuscula("gaussdb.mysql.xlarge.x86.4", 8, 32, 0.52),
        ],
        "taurus_taurus.volume": [{
            "resourceSpecCode": "gaussdb.sr.evs.ultrahighio",
            "resourceType": "hws.resource.type.taurus.volume",
            "planList": [_plan("ONDEMAND", 0.0004)],
        }],
        # Cold storage: está en la respuesta pero NO es el volumen que cotizamos.
        "taurus_taurus.obs": [{
            "resourceSpecCode": "gaussdb.mysql.coldstorage.space",
            "resourceType": "hws.resource.type.taurus.obs",
            "planList": [_plan("ONDEMAND", 4.2e-05, factor="size")],
        }],
    }}


def test_dedupe_por_spec():
    """El mismo spec viene una vez por versión de motor con el mismo precio."""
    inst, _ = sc.parse_product_info(_payload(), sc.SERVICIOS["taurusdb"])
    assert sorted(i["spec"] for i in inst) == [
        "gaussdb.mysql.large.x86.4", "gaussdb.mysql.xlarge.x86.4"]


def test_solo_entra_el_resource_type_declarado():
    """La respuesta trae varios resource_type juntos. Si se tomaran todos, el
    cold storage entraría como volumen y se cotizaría a precio de disco."""
    _, vols = sc.parse_product_info(_payload(), sc.SERVICIOS["taurusdb"])
    assert [v["spec"] for v in vols] == ["gaussdb.sr.evs.ultrahighio"]


def test_se_filtra_por_resource_type_y_no_por_la_clave_del_dict():
    """La clave de `product` concatena prefijos que cambian por servicio
    (`taurus_taurus.vm`, `cci_container.instance`). Filtrar por la clave obliga
    a mantener una lista que se desactualiza en silencio."""
    p = _payload()
    p["product"]["una_clave_que_no_esperabamos"] = p["product"].pop("taurus_taurus.vm")
    inst, _ = sc.parse_product_info(p, sc.SERVICIOS["taurusdb"])
    assert len(inst) == 2


# --- La escritura -----------------------------------------------------------


def test_guardar_escribe_precio_con_el_par_de_codigos_del_servicio(tmp_path):
    """El par (service, resource_type) que se guarda es el que después lee
    `load_resource_types` para ratear en vivo. Si se guardara el de otro
    servicio, BSS devolvería "Can not find product"."""
    db = tmp_path / "c.db"
    svc = sc.SERVICIOS["taurusdb"]
    inst, vols = sc.parse_product_info(_payload(), svc)
    sc.guardar("la-south-2", svc, inst, vols, db_path=str(db))

    from app.bss_catalog import load_prices, load_resource_types
    tipos = load_resource_types(str(db), region="la-south-2")
    precios = load_prices(str(db), region="la-south-2")
    assert tipos["gaussdb.mysql.large.x86.4"] == "hws.resource.type.taurus.vm"
    assert tipos["gaussdb.sr.evs.ultrahighio"] == "hws.resource.type.taurus.volume"
    assert precios["gaussdb.mysql.large.x86.4"] == (0.26, "USD")


def test_re_correr_el_scraper_no_duplica(tmp_path):
    """La clave es (spec, región): re-correrlo pisa lo suyo y no toca lo que
    cargaron los otros importadores."""
    db = tmp_path / "c.db"
    svc = sc.SERVICIOS["taurusdb"]
    inst, vols = sc.parse_product_info(_payload(), svc)
    sc.guardar("la-south-2", svc, inst, vols, db_path=str(db))
    sc.guardar("la-south-2", svc, inst, vols, db_path=str(db))
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0] == 3
    finally:
        conn.close()


# --- El recorrido de servicios ----------------------------------------------


class _ClienteFalso:
    """Devuelve el payload de TaurusDB y explota para el resto, como una región
    que no ofrece todos los servicios."""

    def __init__(self):
        self.pedidos = []

    def get(self, url, params=None, headers=None):
        self.pedidos.append((params or {}).get("urlPath"))
        payload = _payload() if params.get("urlPath") == "taurusdb" else {"product": {}}

        class R:
            def raise_for_status(self_inner):
                return None

            def json(self_inner):
                return payload

        return R()


def test_un_servicio_sin_datos_no_frena_a_los_demas(tmp_path):
    """La calculadora no ofrece todos los servicios en todas las regiones. Que
    uno vuelva vacío no puede abortar el scrape de la región entera."""
    cli = _ClienteFalso()
    out = sc.scrape_region("la-south-2", db_path=str(tmp_path / "c.db"), client=cli)
    ok = [r for r in out if not r.get("error")]
    fallos = [r for r in out if r.get("error")]
    assert [r["kind"] for r in ok] == ["taurusdb"]
    assert len(fallos) == len(sc.SERVICIOS) - 1
    assert len(cli.pedidos) == len(sc.SERVICIOS)  # se intentaron todos


def test_un_kind_que_no_existe_se_reporta_y_no_explota(tmp_path):
    out = sc.scrape_region("la-south-2", kinds=["no-existe"],
                           db_path=str(tmp_path / "c.db"), client=_ClienteFalso())
    assert "no declarado" in out[0]["error"]


# --- Consistencia con el cotizador ------------------------------------------


@pytest.mark.parametrize("kind", sorted(sc.SERVICIOS))
def test_cada_servicio_scrapeado_es_cotizable(kind):
    """Scrapear un servicio que `PRODUCTS` no conoce llena el catálogo de
    precios que nadie puede pedir: la línea volvería "unknown service"."""
    from app.quote_pricing import PRODUCTS

    svc = sc.SERVICIOS[kind]
    assert kind in PRODUCTS
    assert PRODUCTS[kind].cloud_service_type == svc.service_type
    # Los servicios de los que sólo cargamos el volumen no declaran instancia:
    # su `kind` tiene que apuntar al resource_type del volumen.
    esperado = svc.instance_type or svc.volume_type
    assert PRODUCTS[kind].resource_type == esperado


@pytest.mark.parametrize("kind", sorted(sc.SERVICIOS))
def test_un_servicio_declara_instancia_o_volumen(kind):
    """Un `Servicio` sin ninguno de los dos resource_type no escribe nada y
    `scrape_servicio` lo reportaría como error de la calculadora, escondiendo
    que el que está mal es nuestro mapeo."""
    svc = sc.SERVICIOS[kind]
    assert svc.instance_type or svc.volume_type


def test_un_servicio_sin_instancia_solo_carga_volumenes():
    """Los servicios de sólo-volumen existen para NO pisar la instancia, que en
    el catálogo viene del scrape de BSS (lo que la cuenta paga) y no del precio
    de lista de la calculadora. Un instance_type vacío no puede machear.
    """
    svc = sc.Servicio("x_storage", "x", "hws.service.type.x",
                      volume_type="hws.resource.type.x.volume")
    data = {"product": {"x": [
        {"resourceSpecCode": "x.instancia", "resourceType": "",
         "cpu": "4", "mem": "8",
         "planList": [{"billingMode": "ONDEMAND", "usageFactor": "duration",
                       "amount": 1.0}]},
        {"resourceSpecCode": "x.volume.ssd",
         "resourceType": "hws.resource.type.x.volume",
         "planList": [{"billingMode": "ONDEMAND", "usageFactor": "duration",
                       "amount": 0.0005}]},
    ]}}
    inst, vols = sc.parse_product_info(data, svc)
    assert inst == []
    assert [v["spec"] for v in vols] == ["x.volume.ssd"]


@pytest.mark.parametrize("kind", sorted(sc.SERVICIOS))
def test_el_volumen_de_cada_servicio_tambien_es_cotizable(kind):
    """Si el scraper carga volúmenes pero no hay kind para pedirlos, el storage
    queda en el catálogo sin forma de llegar a una cotización."""
    from app.quote_pricing import PRODUCTS

    svc = sc.SERVICIOS[kind]
    if not svc.volume_type:
        pytest.skip(f"{kind} no tiene volumen")
    kinds = [k for k, c in PRODUCTS.items() if c.resource_type == svc.volume_type]
    assert kinds, f"no hay kind en PRODUCTS para {svc.volume_type}"


# --- El precio por día del NAT público --------------------------------------


def test_un_precio_por_dia_no_entra_como_horario():
    """El NAT público declara factor `duration` y manda el precio por DÍA:
    $2.438 para `natgateway_small`, cuando BSS ratea ese spec a $0.10158333/h
    (2.438/24 exacto). Scrapearlo como horario mete un 24x que ninguna prueba
    offline ve, porque el número entra al catálogo y sale de ahí igual. El plan
    mensual del mismo spec es lo que lo delata: 2.438 * 730 / 57.3 = 31x.
    """
    entry = {"resourceSpecCode": "natgateway_small",
             "resourceType": "hws.resource.type.natgateway",
             "planList": [
                 {"billingMode": "MONTHLY", "periodNum": 1, "amount": 57.3},
                 {"billingMode": "ONDEMAND", "usageFactor": "duration",
                  "amount": 2.438},
             ]}
    assert sc._on_demand(entry) is None


def test_un_precio_horario_pasa_el_guard():
    """El mismo chequeo no puede voltear lo legítimo: medido en los servicios
    ya cargados, `amount * 730 / mensual` cae entre 1.00 y 2.31 — CCE da
    exactamente 1.521 (0.12 * 730 / 57.6)."""
    entry = {"resourceSpecCode": "cce.s1.small",
             "resourceType": "hws.resource.type.cce.cluster",
             "planList": [
                 {"billingMode": "MONTHLY", "periodNum": 1, "amount": 57.6},
                 {"billingMode": "ONDEMAND", "usageFactor": "duration",
                  "amount": 0.12},
             ]}
    plan = sc._on_demand(entry)
    assert plan is not None and plan["amount"] == 0.12


def test_sin_plan_mensual_el_guard_no_descarta():
    """Varios servicios sólo tienen on-demand (rds_proxy, cse, nat_private,
    apig, waf_dedicated, ga_accelerator, el snapshot de EVS). Sin mensual no hay
    con qué comparar y descartarlos sería peor que aceptarlos: se verificaron a
    mano contra su precio de lista."""
    entry = {"resourceSpecCode": "privatenat_small",
             "resourceType": "hws.resource.type.privatenat",
             "planList": [{"billingMode": "ONDEMAND", "usageFactor": "duration",
                           "amount": 0.102}]}
    plan = sc._on_demand(entry)
    assert plan is not None and plan["amount"] == 0.102


def test_el_nat_publico_no_se_scrapea():
    """Queda fuera de SERVICIOS a propósito: el guard lo rechazaría y sus
    cuatro tiers viven en `_KNOWN_PRICES` con la conversión /24 hecha."""
    tipos = {s.instance_type for s in sc.SERVICIOS.values()}
    assert "hws.resource.type.natgateway" not in tipos
