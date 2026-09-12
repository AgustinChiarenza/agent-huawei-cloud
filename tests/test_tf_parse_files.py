"""parse_file_output: sólo archivos de Terraform entran al workdir.

El modelo usa los marcadores <<<FILE:...>>> también para devolver otros
archivos (un CSV de cotización). Si esos entraran al file set, el chat
correría init/validate/plan sin ningún .tf y el self-heal terminaba
"arreglando" con un ECS inventado.
"""
from app import terraform_executor as tf


def test_un_csv_con_marcadores_no_dispara_el_pipeline():
    texto = (
        "<<<FILE:cotizacion.csv>>>\nItem,Costo\nECS,10\n<<<ENDFILE>>>\n"
        "Listo, el archivo está generado."
    )
    fs = tf.parse_file_output(texto)
    assert fs.files == {}
    assert any("cotizacion.csv" in e for e in fs.errors)


def test_los_tf_siguen_entrando_y_el_csv_queda_afuera():
    texto = (
        "<<<FILE:main.tf>>>\nresource \"x\" \"y\" {}\n<<<ENDFILE>>>\n"
        "<<<FILE:notas.md>>>\nhola\n<<<ENDFILE>>>\n"
        "<<<FILE:prod.tfvars>>>\nregion = \"la-south-2\"\n<<<ENDFILE>>>\n"
    )
    fs = tf.parse_file_output(texto)
    assert set(fs.files) == {"main.tf", "prod.tfvars"}


# --- El pipeline no corre con una región inventada ---------------------------


def test_la_nota_de_region_invalida_corta_el_pipeline():
    """`terraform init` tardaba 40 s en fallar contra el provider y el error
    no decía cuál era la región buena."""
    from app import chat_service
    nota = chat_service._nota_region_invalida(
        {"main.tf": 'provider "huaweicloud" {\n  region = "sa-east-1"\n}'})
    assert nota and "No se ejecutó" in nota and "sa-brazil-1" in nota
    # Con `var.region` no hay literal que validar: Terraform la resuelve.
    assert chat_service._nota_region_invalida(
        {"main.tf": 'provider "huaweicloud" {\n  region = var.region\n}'}) is None
