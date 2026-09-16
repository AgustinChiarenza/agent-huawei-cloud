"""Tests del resolvedor de flavors: de "4 vCPU y 2 GB" al código que se cotiza.

Sin red ni credenciales: la lista de flavors y el precio se inyectan. Lo que se
testea con insistencia es la regla que más cuesta caro si se rompe —nunca elegir
una burstable por barata— y que cuando se cede una condición se diga cuál.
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

from app import flavor_resolver
from app.flavor_resolver import FlavorError, FlavorSpec

# Precios reales medidos contra la cuenta en la-south-2 (USD/h).
PRECIOS = {
    "t7.large.2": 0.0096, "t6.large.2": 0.038, "x0.2u.4g": 0.046,
    "s3.large.2": 0.054, "s6.large.2": 0.054, "c6.large.2": 0.076,
    "x0.4u.2g": 0.083, "x.4u.2g": 0.0983,
    "s6.xlarge.4": 0.12, "t7.xlarge.4": 0.0303,
}

CATALOGO = [
    FlavorSpec("t7.large.2", 2, 4.0, "entry_smb"),
    FlavorSpec("t6.large.2", 2, 4.0, "entry"),
    FlavorSpec("x0.2u.4g", 2, 4.0, "advanced_smb"),
    FlavorSpec("s3.large.2", 2, 4.0, "normal"),
    FlavorSpec("s6.large.2", 2, 4.0, "normal"),
    FlavorSpec("c6.large.2", 2, 4.0, "computingv3"),
    FlavorSpec("x0.4u.2g", 4, 2.0, "advanced_smb"),
    FlavorSpec("x.4u.2g", 4, 2.0, "advanced_smb"),
    FlavorSpec("s6.xlarge.4", 4, 16.0, "normal"),
    FlavorSpec("t7.xlarge.4", 4, 16.0, "entry_smb"),
]


@pytest.fixture(autouse=True)
def _sin_red(monkeypatch):
    monkeypatch.setattr(flavor_resolver, "list_flavors", lambda region, client=None: CATALOGO)

    def precios(nombres, region, os_type, client=None):
        return {n: (PRECIOS.get(n), "USD", None if n in PRECIOS else "sin precio")
                for n in nombres}

    monkeypatch.setattr(flavor_resolver, "_precios", precios)


def test_elige_el_mas_barato_que_no_sea_burstable():
    """x0.2u.4g (specialised, 0.046) es más barato que s6 (general, 0.054):
    con la comparación entre pasos se elige, con la salvedad escrita."""
    r = flavor_resolver.resolve("la-south-2", vcpus=2, ram_gb=4)
    assert r.elegido.flavor.name == "x0.2u.4g"
    assert r.elegido.hourly == 0.046


def test_nunca_elige_una_burstable_por_barata():
    """t7 sale 0.0096 —5.6x menos que s6— y no sirve: la vCPU no es dedicada.

    Es el test que sostiene toda la regla: si esto se rompe, la cotización sale
    barata y no se puede defender frente al cliente.
    """
    r = flavor_resolver.resolve("la-south-2", vcpus=2, ram_gb=4)
    assert r.elegido.flavor.perf_type not in flavor_resolver.PERF_BURSTABLE
    assert r.elegido.hourly > PRECIOS["t7.large.2"]


def test_lo_descartado_se_muestra_con_el_motivo():
    """Más barato y callado sería esconderle una opción a quien cotiza."""
    r = flavor_resolver.resolve("la-south-2", vcpus=2, ram_gb=4)
    nombres = [c.flavor.name for c in r.descartados]
    assert "t7.large.2" in nombres
    assert any("burstable" in (c.flavor.salvedad or "") for c in r.descartados)
    assert any("t7.large.2 is cheaper" in n for n in r.notas)


def test_a_igual_precio_gana_la_generacion_mas_nueva():
    """s3 y s6 valen los dos 0.054: entregar s3 sería hardware viejo al mismo precio.

    Con la comparación entre pasos el ganador es x0.2u.4g (más barato), pero s3 y
    s6 quedan como alternativas y el desempate por generación tiene que seguir
    valiendo: s6 antes que s3.
    """
    r = flavor_resolver.resolve("la-south-2", vcpus=2, ram_gb=4)
    nombres = [c.flavor.name for c in r.alternativas]
    assert "s6.large.2" in nombres
    assert "s3.large.2" in nombres
    assert nombres.index("s6.large.2") < nombres.index("s3.large.2")
    assert FlavorSpec("s6.large.2", 2, 4.0, "normal").generacion == 6
    assert FlavorSpec("c7n.large.2", 2, 4.0, "computingv3").generacion == 7


def test_un_ratio_que_solo_existe_en_flexus_se_elige_directo_sin_salvedad():
    """4 vCPU con 2 GB sólo existe en la línea SMB (x0). Desde que el usuario
    estandarizó en Flexus, esa línea es cómputo general: se elige directo, es
    exacto y no lleva la salvedad de "specialised family" que llevaba antes."""
    r = flavor_resolver.resolve("la-south-2", vcpus=4, ram_gb=2)
    assert r.elegido.flavor.name == "x0.4u.2g"       # el más barato de los dos
    assert r.exacto
    assert r.elegido.flavor.salvedad is None
    assert not any("specialised families" in n for n in r.notas)


def test_si_no_hay_exacto_cede_y_avisa():
    r = flavor_resolver.resolve("la-south-2", vcpus=2, ram_gb=3)
    assert r.exacto is False
    assert r.elegido.flavor.vcpus >= 2 and r.elegido.flavor.ram_gb >= 3
    assert any("No exact match" in n for n in r.notas)


def test_pedir_algo_que_no_existe_es_un_error_con_motivo():
    with pytest.raises(FlavorError, match="at least"):
        flavor_resolver.resolve("la-south-2", vcpus=999, ram_gb=999)


def test_vcpu_o_ram_en_cero_es_error():
    with pytest.raises(FlavorError, match="greater than 0"):
        flavor_resolver.resolve("la-south-2", vcpus=0, ram_gb=4)


def test_compara_entre_pasos_y_elige_el_mas_barato_aun_de_especializada(monkeypatch):
    """Caso real: 16 vCPU / 122 GB. 'cubre, general' da 32 vCPU a USD 759;
    'cubre, especializada' da 16 vCPU a USD 660. Antes se cortaba en el primero
    y entregaba 32 vCPU al 13% más caro.

    Con la comparación entre pasos se juntan ambos, se cotizan juntos y gana m6
    —que es especializada pero más barata y no sobredimensiona vCPU.
    """
    catalogo = [
        FlavorSpec("ac8.8xlarge.4", 32, 128.0, "computingv3"),
        FlavorSpec("m6.4xlarge.8", 16, 128.0, "highmem"),
    ]
    _precios = {
        "ac8.8xlarge.4": (759.0 / 730, "USD", None),
        "m6.4xlarge.8": (660.0 / 730, "USD", None),
    }
    monkeypatch.setattr(flavor_resolver, "list_flavors",
                        lambda region, client=None: catalogo)
    monkeypatch.setattr(flavor_resolver, "_precios",
                        lambda nombres, region, os_type, client=None: {
                            n: _precios.get(n, (None, "USD", "sin precio"))
                            for n in nombres
                        })

    r = flavor_resolver.resolve("la-south-2", vcpus=16, ram_gb=122)

    assert r.elegido.flavor.name == "m6.4xlarge.8"
    assert r.elegido.flavor.vcpus == 16  # no sobredimensiona vCPU
    assert any("cheaper than the general-computing" in n for n in r.notas)
    assert any("asked 16 vCPU / 122 GB — quoted 16 vCPU / 128 GB" in n
               for n in r.notas)


def test_ac8_es_amd_x86_no_kunpeng():
    """`ac7`/`ac8` son General computing-plus con AMD EPYC. Sólo `k*` es ARM."""
    from app import bss_catalog

    class F:
        def __init__(self, name):
            self.name = name
            self.os_extra_specs = {}

    assert flavor_resolver._arch(F("ac8.8xlarge.4")) == "x86_64"
    assert flavor_resolver._arch(F("kc1.large.2")) == "aarch64"
    assert flavor_resolver._arch(F("c6.large.2")) == "x86_64"
    # Catálogo viejo con el dato mal guardado: se corrige al leer.
    assert bss_catalog._arch_guardado("ac8.8xlarge.4", "aarch64") == "x86_64"
    assert bss_catalog._arch_guardado("kc1.large.2", "aarch64") == "aarch64"


def test_el_resumen_es_uno_solo_y_la_api_lo_traduce_sin_perder_nada():
    """La ruta HTTP, la herramienta del agente y la flota tenían cada una su
    copia del serializador: una decía `chosen`/`caveat` y las otras
    `elegido`/`salvedad`, y `anotar_flavor` leía claves distintas según quién
    lo llamara. Ahora hay un `resumen` y la API lo traduce: cada candidato y
    cada nota tiene que llegar al inglés tal cual, sólo con la clave cambiada.
    """
    r = flavor_resolver.resolve("la-south-2", vcpus=2, ram_gb=4)
    es = flavor_resolver.resumen(r)
    en = flavor_resolver.en_ingles(es)

    assert set(es) == {"elegido", "alternativas", "descartados_por_familia",
                       "coincidencia_exacta", "notas"}
    assert set(en) == {"chosen", "alternatives", "rejected", "exact", "notes"}
    assert en["chosen"]["flavor"] == es["elegido"]["flavor"] == "x0.2u.4g"
    assert [c["flavor"] for c in en["rejected"]] == \
        [c["flavor"] for c in es["descartados_por_familia"]]
    assert en["rejected"][0]["flavor"] == "t7.large.2"
    assert en["rejected"][0]["caveat"] == es["descartados_por_familia"][0]["salvedad"]
    assert "burstable" in en["rejected"][0]["caveat"]
    assert "salvedad" not in en["rejected"][0]
    assert en["notes"] == es["notas"] == r.notas
    # Sin salvedad no hay clave, ni en castellano ni en inglés (x0 es general):
    # quote.js pregunta `x.caveat ?`, y al modelo no se le manda un null.
    assert "salvedad" not in es["elegido"] and "caveat" not in en["chosen"]
