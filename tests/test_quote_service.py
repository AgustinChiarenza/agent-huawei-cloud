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

