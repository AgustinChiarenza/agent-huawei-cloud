"""Tests de la capa de normalización de análisis de infra.

Si el agente recibe un análisis de infra de AWS crudo, se equivoca: elige
flavors dedicados caros en vez de burstable, manda tipos de disco de AWS
(gp3) en vez de Huawei (GPSSD), etc. El normalizador parsea el texto y
devuelve items estructurados con los kinds correctos.
"""
from app import infra_normalizer

# Texto representativo de un análisis de infra de AWS.
_AWS_INFRA = """
ANÁLISIS DE INFRAESTRUCTURA AWS — Cliente X

EC2 Instances:
  2x t3.medium  (Linux, us-east-1)
  2x t3a.medium (Windows, us-east-1)

EBS Volumes:
  3 volúmenes gp3, total 1,075 GB

S3 Storage:
  29.7 TB Standard
  S3 → Internet: ~530 GB/mes

Transit Gateway:
  2 attachments, tráfico total 42.6 GB

Load Balancers:
  2 ALB (Internal, Active)

VPC Endpoints: 3 (Athena, Glue, S3)

Lambda: 26 funciones, 7.1M invocaciones/mes

Athena: ~13,000 queries/mes
Glue: 3,847 tablas catalogadas
"""

# Texto que NO es un análisis de infra.
_NO_INFRA = """
Hola, te paso el resumen de la reunión de ayer.
Decidimos avanzar con el proveedor B para el proyecto.
Saludos.
"""


def test_detecta_analisis_aws():
    """Un análisis de infra de AWS se normaliza a items estructurados."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "INFRAESTRUCTURA NORMALIZADA" in result


def test_texto_no_infra_devuelve_none():
    """Un texto que no es análisis de infra no se normaliza."""
    result = infra_normalizer.normalize(_NO_INFRA)
    assert result is None


def test_texto_vacio_devuelve_none():
    """Texto vacío o muy corto no se normaliza."""
    assert infra_normalizer.normalize("") is None
    assert infra_normalizer.normalize("hola") is None


def test_parsea_ec2_burstable():
    """t3.medium se mapea a ECS burstable con 2 vCPU y 4 GB."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=ecs" in result
    assert "t3.medium" in result
    assert "Burstable" in result


def test_parsea_s3_tb_a_gb():
    """29.7 TB se convierte a GB correctamente."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=obs_storage" in result
    # 29.7 * 1024 ≈ 30413
    assert "30413" in result or "30412" in result or "30414" in result


def test_parsea_ebs_gp3_a_gpssd():
    """EBS gp3 se mapea a EVS GPSSD."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=evs" in result
    assert "GPSSD" in result


def test_parsea_s3_egress():
    """El tráfico S3 → Internet se mapea a obs_bw."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=obs_bw" in result


def test_parsea_tgw_a_er():
    """Transit Gateway se mapea a Enterprise Router (er)."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=er" in result


def test_parsea_alb_a_elb():
    """ALB se mapea a ELB."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=elb" in result


def test_parsea_vpcep():
    """VPC Endpoints se detectan con qty."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=vpcep" in result


def test_parsea_lambda_a_functiongraph():
    """Lambda se mapea a FunctionGraph."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=functiongraph" in result


def test_parsea_athena_glue_a_dataarts():
    """Athena/Glue se mapea a DataArts."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "kind=dataarts" in result


def test_nota_trafico_interno_no_se_cotiza():
    """El output incluye la nota de que el tráfico interno no se cotiza."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "NO se cotiza" in result


def test_nota_usar_flexus_no_t():
    """El output avisa que hay que usar Flexus x0, no flavors T."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "Flexus x0" in result
    assert "NO flavors T" in result


def test_ec2_recomienda_flexus():
    """Los ECS burstable se mapean a Flexus x0, no a T."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "Flexus" in result
    assert "t7.large.2" not in result


def test_functiongraph_sin_source_cost_hardcodeado():
    """FunctionGraph no trae source_cost inventado del normalizador."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "source_cost=35" not in result


def test_dataarts_sin_source_cost_hardcodeado():
    """DataArts no trae source_cost inventado del normalizador."""
    result = infra_normalizer.normalize(_AWS_INFRA)
    assert result is not None
    assert "source_cost=55" not in result
