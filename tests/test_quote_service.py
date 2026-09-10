"""Tests del paquete de ECS: build_lines arma las líneas que corresponden.

Sin red ni credenciales: sólo se testea la descomposición del pedido en líneas,
no el precio (eso va por BSS o catálogo).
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

from app.quote_service import Disk, EcsQuoteRequest, build_lines


def _req(os_type: str = "linux", flavor: str = "s6.large.2") -> EcsQuoteRequest:
    return EcsQuoteRequest(region="la-south-2", flavor=flavor,
                           system_disk=Disk("GPSSD", 40), os_type=os_type)


def test_linux_no_agrega_linea_de_licencia():
    """Linux no tiene licencia: sólo compute + disco."""
    lines = build_lines(_req("linux"))
    kinds = [ln.kind for ln in lines]
    assert "windows_license" not in kinds


def test_windows_agrega_linea_de_licencia_separada():
    """Windows desglosa compute y licencia: dos productos de BSS, dos líneas.

    Es el mismo patrón que la EIP (IP + ancho de banda). El ECS va con sufijo
    .linux (sólo compute) y la licencia va como línea propia.
    """
    lines = build_lines(_req("windows"))
    ecs = next(ln for ln in lines if ln.kind == "ecs")
    lic = next(ln for ln in lines if ln.kind == "windows_license")

    assert ecs.spec == "s6.large.2.linux"  # compute solo, no .windows
    assert lic.spec == "s6.large.2"        # el flavor identifica el tamaño
    assert lic.label == "Windows license — s6.large.2"


def test_byol_no_agrega_linea_de_licencia():
    """BYOL: el cliente lleva su propia licencia de Windows. Sólo compute."""
    lines = build_lines(_req("byol"))
    ecs = next(ln for ln in lines if ln.kind == "ecs")
    assert ecs.spec == "s6.large.2.linux"  # compute solo
    assert "windows_license" not in [ln.kind for ln in lines]


def test_compute_spec_siempre_linux_incluso_para_windows():
    """El ECS siempre se cotiza como .linux: la licencia va aparte."""
    for os_type in ("linux", "windows", "byol"):
        lines = build_lines(_req(os_type))
        ecs = next(ln for ln in lines if ln.kind == "ecs")
        assert ecs.spec.endswith(".linux")


# --- Punto 3: discos de datos reales -----------------------------------------


def test_tipos_de_disco_de_aws_se_traducen():
    """El inventario de un cliente viene en nomenclatura de AWS: gp2, io1, etc.

    normalize_disk_type los mapea al tipo de EVS más cercano para que no haya
    que pedirle al usuario que traduzca.
    """
    from app.quote_service import normalize_disk_type
    assert normalize_disk_type("gp2") == "GPSSD"
    assert normalize_disk_type("gp3") == "GPSSD"
    assert normalize_disk_type("io1") == "SSD"
    assert normalize_disk_type("io2") == "SSD"
    assert normalize_disk_type("st1") == "SATA"
    assert normalize_disk_type("sc1") == "SATA"


def test_disco_sin_tipo_marca_defaulted_y_lo_dice_en_la_nota():
    """Si el tipo venía vacío, la línea del disco lleva una nota diciendo que se
    asumió GPSSD. No es un error —el precio es válido— pero el que cotiza tiene
    que poder ver qué se asumió.
    """
    req = EcsQuoteRequest(region="la-south-2", flavor="s6.large.2",
                          system_disk=Disk("", 40), os_type="linux",
                          data_disks=[Disk("", 100)])
    lines = build_lines(req)
    evs_lines = [ln for ln in lines if ln.kind == "evs"]
    assert all("defaulted to GPSSD" in ln.note for ln in evs_lines)
    assert req.system_disk.defaulted is True
    assert req.data_disks[0].defaulted is True


def test_disco_con_tipo_explicito_no_marca_defaulted():
    """Si el usuario dijo el tipo, no hay nota de default."""
    req = EcsQuoteRequest(region="la-south-2", flavor="s6.large.2",
                          system_disk=Disk("SSD", 40), os_type="linux",
                          data_disks=[Disk("SAS", 100)])
    lines = build_lines(req)
    evs_lines = [ln for ln in lines if ln.kind == "evs"]
    assert all(not ln.note for ln in evs_lines)
    assert req.system_disk.defaulted is False
    assert req.data_disks[0].defaulted is False


# --- Punto 5: OBS + bandwidth -----------------------------------------------


def test_obs_almacenamiento_y_egress_son_dos_lineas():
    """OBS es como S3: el almacenamiento y el egress se facturan por separado.
    Dos productos de BSS, dos líneas — mismo patrón que la EIP.
    """
    from app.quote_service import build_obs_lines
    lines = build_obs_lines(region="la-south-2", storage_gb=5000, egress_gb=200)
    assert len(lines) == 2
    assert lines[0].kind == "obs_storage"
    assert lines[0].size == 5000
    assert lines[1].kind == "obs_bw"
    assert lines[1].size == 200


def test_obs_sin_egress_es_una_sola_linea():
    """Sin egress no se agrega la línea: no es un 0, es una línea que no existe."""
    from app.quote_service import build_obs_lines
    lines = build_obs_lines(region="la-south-2", storage_gb=5000)
    assert len(lines) == 1
    assert lines[0].kind == "obs_storage"


def test_obs_clase_de_almacenamiento_invalida_es_error():
    """STANDARD, INFREQUENT, ARCHIVE — cualquier otra cosa es un error claro."""
    from app.quote_service import QuoteError, build_obs_lines
    with pytest.raises(QuoteError, match="unknown OBS storage class"):
        build_obs_lines(region="la-south-2", storage_gb=100, storage_class="GLACIER")


# --- Punto 6: Productos de red (NAT, VPCEP, ER) -----------------------------


def test_nat_gateway_es_instancia_mas_datos():
    """NAT = instancia (por hora) + datos procesados (por GB). Sin datos, sólo
    la instancia.
    """
    from app.quote_service import build_network_lines
    lines = build_network_lines(region="la-south-2", nat=True, nat_data_gb=500)
    assert len(lines) == 2
    assert lines[0].kind == "nat"
    assert lines[1].kind == "nat_data"
    assert lines[1].size == 500


def test_nat_sin_datos_es_solo_instancia():
    from app.quote_service import build_network_lines
    lines = build_network_lines(region="la-south-2", nat=True)
    assert len(lines) == 1 and lines[0].kind == "nat"


def test_vpcep_multiplo_funciona():
    """3 VPC endpoints con datos: una línea de endpoints (qty=3) + una de datos."""
    from app.quote_service import build_network_lines
    lines = build_network_lines(region="la-south-2", vpcep=3, vpcep_data_gb=200)
    assert len(lines) == 2
    assert lines[0].kind == "vpcep" and lines[0].qty == 3
    assert lines[1].kind == "vpcep_data" and lines[1].size == 200


def test_er_sin_nada_da_lista_vacia():
    from app.quote_service import build_network_lines
    assert build_network_lines(region="la-south-2") == []


# --- Punto 7: RDS, ELB, CCE -------------------------------------------------


def test_rds_es_instancia_mas_almacenamiento():
    """RDS = instancia (por hora) + almacenamiento (por GB). Como ECS + EVS."""
    from app.quote_service import build_managed_lines
    lines = build_managed_lines(region="la-south-2", rds_flavor="rds.large.2",
                                rds_storage_gb=200, rds_qty=2)
    assert len(lines) == 2
    assert lines[0].kind == "rds" and lines[0].qty == 2
    assert "mysql" in lines[0].spec  # engine por defecto
    assert lines[1].kind == "rds_storage" and lines[1].size == 200


def test_elb_es_instancia_mas_datos():
    """ELB = instancia (por hora) + datos procesados (por GB). Como NAT."""
    from app.quote_service import build_managed_lines
    lines = build_managed_lines(region="la-south-2", elb=True, elb_data_gb=1000)
    assert len(lines) == 2
    assert lines[0].kind == "elb"
    assert lines[1].kind == "elb_data" and lines[1].size == 1000


def test_cce_es_solo_gestion_del_cluster():
    """CCE: sólo la gestión del cluster. Los nodos son ECS y se cotizan aparte."""
    from app.quote_service import build_managed_lines
    lines = build_managed_lines(region="la-south-2", cce=True)
    assert len(lines) == 1 and lines[0].kind == "cce"


def test_managed_sin_nada_da_lista_vacia():
    from app.quote_service import build_managed_lines
    assert build_managed_lines(region="la-south-2") == []




