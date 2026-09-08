"""El reconciliador tiene que pasarle al módulo las variables que exige.

Bug encontrado por los evals: cuando el modelo resuelve el pedido instanciando
un módulo local, escribe `module "x" { source = "./modules/ecs" }` sin pasar
access_key/secret_key. El módulo las declara sin default, así que
`terraform validate` corta con "The argument secret_key is required" — y eso
rompía TODA generación que usara módulos.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

from app.tf_reconciler import _fin_de_bloque, _propagar_vars_a_modulos, _reconcile_tf_files

ROOT_VARS = (
    'variable "access_key" {\n  type = string\n}\n'
    'variable "secret_key" {\n  type = string\n}\n'
    'variable "region" {\n  type    = string\n  default = "la-south-2"\n}\n'
)


def _modulo(tmp_path: Path, nombre: str, variables: str) -> None:
    d = tmp_path / "modules" / nombre
    d.mkdir(parents=True)
    (d / "variables.tf").write_text(variables, encoding="utf-8")


def test_inyecta_las_obligatorias_que_el_root_declara(tmp_path):
    _modulo(tmp_path, "ecs",
            'variable "access_key" {\n  type = string\n}\n'
            'variable "secret_key" {\n  type = string\n}\n')
    (tmp_path / "main.tf").write_text(
        ROOT_VARS + 'module "ecs" {\n  source = "./modules/ecs"\n  name = "web"\n}\n',
        encoding="utf-8")

    _propagar_vars_a_modulos(tmp_path)

    texto = (tmp_path / "main.tf").read_text()
    assert "access_key = var.access_key" in texto
    assert "secret_key = var.secret_key" in texto
    assert 'name = "web"' in texto, "no puede pisar lo que ya escribió el modelo"


def test_no_pisa_una_que_ya_estaba(tmp_path):
    _modulo(tmp_path, "ecs", 'variable "access_key" {\n  type = string\n}\n')
    (tmp_path / "main.tf").write_text(
        ROOT_VARS + 'module "ecs" {\n  source = "./modules/ecs"\n  access_key = var.otra\n}\n',
        encoding="utf-8")

    _propagar_vars_a_modulos(tmp_path)

    texto = (tmp_path / "main.tf").read_text()
    assert texto.count("access_key =") == 1
    assert "var.otra" in texto


def test_no_inventa_valores_para_las_que_el_root_no_tiene(tmp_path):
    """image_id lo tiene que dar el modelo. Si falta, que terraform lo diga."""
    _modulo(tmp_path, "ecs", 'variable "image_id" {\n  type = string\n}\n')
    (tmp_path / "main.tf").write_text(
        ROOT_VARS + 'module "ecs" {\n  source = "./modules/ecs"\n}\n', encoding="utf-8")

    _propagar_vars_a_modulos(tmp_path)

    assert "image_id" not in (tmp_path / "main.tf").read_text().split("module")[1]


def test_ignora_las_que_tienen_default(tmp_path):
    _modulo(tmp_path, "ecs", 'variable "region" {\n  type    = string\n  default = "la-south-2"\n}\n')
    (tmp_path / "main.tf").write_text(
        ROOT_VARS + 'module "ecs" {\n  source = "./modules/ecs"\n}\n', encoding="utf-8")

    _propagar_vars_a_modulos(tmp_path)

    assert "region = var.region" not in (tmp_path / "main.tf").read_text().split("module")[1]


def test_ignora_modulos_remotos(tmp_path):
    """De un módulo del registry público no sabemos qué declara."""
    (tmp_path / "main.tf").write_text(
        ROOT_VARS + 'module "vpc" {\n  source = "terraform-aws-modules/vpc/aws"\n}\n',
        encoding="utf-8")

    _propagar_vars_a_modulos(tmp_path)

    assert "access_key = var.access_key" not in (tmp_path / "main.tf").read_text()


def test_maneja_bloques_anidados(tmp_path):
    """tags = { ... } anida llaves de verdad; el cierre del module es el de afuera."""
    _modulo(tmp_path, "ecs", 'variable "access_key" {\n  type = string\n}\n')
    (tmp_path / "main.tf").write_text(
        ROOT_VARS +
        'module "ecs" {\n  source = "./modules/ecs"\n  tags = {\n    env = "prod"\n  }\n}\n'
        'resource "huaweicloud_vpc" "x" {\n  name = "v"\n}\n',
        encoding="utf-8")

    _propagar_vars_a_modulos(tmp_path)

    texto = (tmp_path / "main.tf").read_text()
    assert "access_key = var.access_key" in texto
    assert texto.count('resource "huaweicloud_vpc"') == 1


def test_dos_modulos_en_el_mismo_archivo(tmp_path):
    _modulo(tmp_path, "ecs", 'variable "access_key" {\n  type = string\n}\n')
    _modulo(tmp_path, "obs", 'variable "secret_key" {\n  type = string\n}\n')
    (tmp_path / "main.tf").write_text(
        ROOT_VARS +
        'module "a" {\n  source = "./modules/ecs"\n}\n'
        'module "b" {\n  source = "./modules/obs"\n}\n',
        encoding="utf-8")

    _propagar_vars_a_modulos(tmp_path)

    texto = (tmp_path / "main.tf").read_text()
    assert "access_key = var.access_key" in texto
    assert "secret_key = var.secret_key" in texto


def test_una_llave_dentro_de_un_string_no_cuenta():
    texto = 'module "x" {\n  name = "raro{"\n}\nresto'
    apertura = texto.index("{")
    fin = _fin_de_bloque(texto, apertura)
    assert texto[fin] == "}"
    assert texto[fin + 1:].strip() == "resto"


def test_el_pipeline_completo_lo_aplica(tmp_path):
    """_reconcile_tf_files es lo que corre en producción antes de terraform.

    Usa un módulo REAL del registry (huawei-ecs): el pipeline lo materializa y
    recién ahí se puede leer qué variables exige.
    """
    (tmp_path / "main.tf").write_text(
        'module "ecs" {\n  source = "./modules/huawei-ecs"\n  name = "web"\n'
        '  image_id = "img-1"\n  admin_pass = "Sup3r!"\n}\n',
        encoding="utf-8")

    _reconcile_tf_files(tmp_path)

    texto = (tmp_path / "main.tf").read_text()
    assert "access_key = var.access_key" in texto, texto
    assert "secret_key = var.secret_key" in texto


# --- gateway_ip derivado del CIDR -------------------------------------------

def test_completa_el_gateway_que_el_modelo_olvida(tmp_path):
    """El provider exige gateway_ip y los tres modelos lo olvidan seguido.
    Es la primera IP usable del CIDR: no hay razón para depender del modelo."""
    from app.tf_reconciler import _completar_gateway_de_subnets

    (tmp_path / "main.tf").write_text(
        'resource "huaweicloud_vpc_subnet" "a" {\n'
        '  name   = "sub-a"\n  cidr   = "10.0.1.0/24"\n  vpc_id = "x"\n}\n',
        encoding="utf-8")

    _completar_gateway_de_subnets(tmp_path)

    assert 'gateway_ip = "10.0.1.1"' in (tmp_path / "main.tf").read_text()


def test_no_pisa_un_gateway_declarado(tmp_path):
    from app.tf_reconciler import _completar_gateway_de_subnets

    (tmp_path / "main.tf").write_text(
        'resource "huaweicloud_vpc_subnet" "a" {\n'
        '  cidr       = "10.0.1.0/24"\n  gateway_ip = "10.0.1.254"\n}\n',
        encoding="utf-8")

    _completar_gateway_de_subnets(tmp_path)

    texto = (tmp_path / "main.tf").read_text()
    assert "10.0.1.254" in texto
    assert texto.count("gateway_ip") == 1


def test_varias_subnets_cada_una_con_su_gateway(tmp_path):
    from app.tf_reconciler import _completar_gateway_de_subnets

    (tmp_path / "main.tf").write_text(
        'resource "huaweicloud_vpc_subnet" "a" {\n  cidr = "10.0.1.0/24"\n}\n'
        'resource "huaweicloud_vpc_subnet" "b" {\n  cidr = "172.16.8.0/22"\n}\n',
        encoding="utf-8")

    _completar_gateway_de_subnets(tmp_path)

    texto = (tmp_path / "main.tf").read_text()
    assert 'gateway_ip = "10.0.1.1"' in texto
    assert 'gateway_ip = "172.16.8.1"' in texto


def test_un_cidr_invalido_no_rompe(tmp_path):
    from app.tf_reconciler import _completar_gateway_de_subnets

    (tmp_path / "main.tf").write_text(
        'resource "huaweicloud_vpc_subnet" "a" {\n  cidr = "no-es-un-cidr"\n}\n',
        encoding="utf-8")

    _completar_gateway_de_subnets(tmp_path)  # no debe lanzar
    assert "gateway_ip" not in (tmp_path / "main.tf").read_text()
