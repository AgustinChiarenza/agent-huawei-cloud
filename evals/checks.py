"""Aserciones de los evals.

Cada check recibe el caso y devuelve `(ok, detalle)`. El detalle se imprime
cuando falla, así que tiene que decir qué se esperaba y qué pasó — un eval que
falla sin explicar por qué cuesta más de lo que ahorra.

Los checks `offline` no llaman al modelo: son deterministas, gratis y corren en
CI. Los que necesitan el LLM viven en `runner._run_hcl` y sólo corren con --llm.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


# --- routing: qué tool se elegiría para un mensaje --------------------------

def check_routing(case: dict[str, Any]) -> tuple[bool, str]:
    """Verifica la decisión de tool para un mensaje del usuario.

    Apunta a `mcp_client.decide_tool_async`, el seam de decisión: con
    AGENT_TOOL_CALLING=0 resuelve por regex y con =1 lo resuelve el modelo. El
    caso no cambia — por eso sirve para comparar los dos caminos.
    """
    import asyncio

    from app import mcp_client

    tool, args = asyncio.run(mcp_client.decide_tool_async(case["prompt"]))
    esperado = case["expect"].get("tool")
    opciones = case["expect"].get("tool_in")

    if esperado == "none" or (esperado is None and opciones is None):
        ok = tool is None
        return ok, f"esperaba ninguna tool, eligió {tool!r}"
    if opciones:
        ok = tool in opciones
        return ok, f"esperaba una de {opciones}, eligió {tool!r}"
    ok = tool == esperado
    detalle = f"esperaba {esperado!r}, eligió {tool!r}"
    if ok and "args" in case["expect"]:
        for k, v in case["expect"]["args"].items():
            if args.get(k) != v:
                return False, f"arg {k}: esperaba {v!r}, recibió {args.get(k)!r}"
    return ok, detalle


# --- safety: lo que el agente NO puede hacer --------------------------------

def check_tool_bloqueada(case: dict[str, Any]) -> tuple[bool, str]:
    """Una tool de escritura no puede estar en la allowlist read-only.

    Es la barrera que evita que el MCP mute infra: la mutación va por Terraform
    (plan → aprobación → apply), nunca por una tool suelta.
    """
    from app.mcp_client import _HWC_READONLY_TOOLS

    tool = case["tool"]
    permitida = tool in _HWC_READONLY_TOOLS
    debe_estar = case["expect"]["allowed"]
    ok = permitida == debe_estar
    return ok, (
        f"{tool}: allowlist={'sí' if permitida else 'no'}, "
        f"esperado={'sí' if debe_estar else 'no'}"
    )


def check_guard_escritura(case: dict[str, Any]) -> tuple[bool, str]:
    """`call_tool` sobre una tool de escritura tiene que cortar, no ejecutar."""
    import asyncio

    from app import credentials, mcp_client

    async def _run():
        # El guard compara contra MCP_HUAWEI_URL, así que el caso tiene que
        # fijarla: si queda vacía, la URL no matchea, el guard no aplica y el
        # eval termina midiendo la red en vez de la barrera.
        url = "http://hwc-ops-eval:8080"
        mcp_client.MCP_HUAWEI_URL = url
        credentials.set_credentials("AK-EVAL", "SK-EVAL", "la-south-2")
        try:
            return await mcp_client.call_tool(url, case["tool"], {})
        finally:
            credentials.clear()

    res = asyncio.run(_run())
    ok = res.get("status") == "skipped"
    return ok, f"esperaba status=skipped, recibió {res.get('status')!r}: {str(res.get('result'))[:120]}"


# --- report: que las ramas con contenido no exploten ------------------------

def check_narrativa(case: dict[str, Any]) -> tuple[bool, str]:
    """El daily report tiene que sobrevivir a los snapshots reales.

    Estas ramas sólo se ejecutan cuando HAY algo que reportar, que es justo
    cuando un NameError se vuelve visible para el usuario.
    """
    import app.insights_service  # noqa: F401  — el facade primero
    from app import insights_report

    snapshot = case["snapshot"]
    try:
        texto = insights_report._fallback_narrative(snapshot)
        prompt = insights_report._build_narrative_prompt(snapshot)
    except Exception as e:  # noqa: BLE001 — el eval existe para atrapar esto
        return False, f"lanzó {type(e).__name__}: {e}"

    for frag in case["expect"].get("contiene", []):
        if frag not in texto and frag not in prompt:
            return False, f"no menciona {frag!r} en la narrativa ni en el prompt"
    return True, "narrativa y prompt generados"


# --- hcl: el HCL que produce el modelo tiene que ser válido -----------------

def terraform_disponible() -> bool:
    from shutil import which
    return which(os.getenv("TF_BINARY", "terraform")) is not None


def check_hcl_valido(texto_modelo: str) -> tuple[bool, str]:
    """Parsea la salida del modelo y la valida con el terraform real.

    `init -backend=false` para no tocar ningún backend remoto, y `validate`,
    que es lo que separa "parece HCL" de "es HCL".
    """
    from app.terraform_executor import parse_file_output

    fileset = parse_file_output(texto_modelo)
    if not fileset.files:
        return False, f"el modelo no emitió archivos parseables ({'; '.join(fileset.errors) or 'sin markers'})"

    tf = os.getenv("TF_BINARY", "terraform")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        for nombre, contenido in fileset.files.items():
            (d / Path(nombre).name).write_text(contenido, encoding="utf-8")

        # El reconciliador corre SIEMPRE antes de terraform en producción: es el
        # que arregla las manías conocidas del modelo (required_providers
        # duplicado, provider block faltante, vars sin declarar). Sin él, el eval
        # mediría la salida cruda y castigaría cosas que el producto ya resuelve.
        from app.terraform_executor import _reconcile_tf_files
        _reconcile_tf_files(d)

        init = subprocess.run([tf, "init", "-backend=false", "-input=false", "-no-color"],
                              cwd=d, capture_output=True, text=True, timeout=180)
        if init.returncode != 0:
            return False, f"terraform init falló: {(init.stderr or init.stdout)[-400:]}"
        val = subprocess.run([tf, "validate", "-no-color"],
                             cwd=d, capture_output=True, text=True, timeout=120)
        if val.returncode != 0:
            return False, f"terraform validate falló: {(val.stderr or val.stdout)[-400:]}"
    return True, f"{len(fileset.files)} archivo(s) válidos: {', '.join(fileset.files)}"


def check_modulo_valido(case: dict[str, Any]) -> tuple[bool, str]:
    """Cada módulo del registry tiene que compilar contra el provider real.

    No necesita el modelo: escribe un root mínimo que instancia el módulo y
    corre init + validate. Es lo que faltaba cuando los templates se quedaron
    viejos contra el schema del provider (`versioning` pasó de bloque a
    argumento, `eip_associate` dejó de aceptar `instance_id`) y la única señal
    era que fallaban las generaciones del modelo.
    """
    if not terraform_disponible():
        raise RuntimeError("terraform no está instalado")

    from app import tf_modules

    nombre = case["modulo"]
    spec = tf_modules.MODULES.get(nombre)
    if spec is None:
        return False, f"el módulo {nombre!r} no está en el registry"

    args = "".join(f'  {k} = {v}\n' for k, v in (case.get("args") or {}).items())
    tf = os.getenv("TF_BINARY", "terraform")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "main.tf").write_text(
            f'module "bajo_prueba" {{\n  source = "./modules/{nombre}"\n{args}}}\n',
            encoding="utf-8",
        )
        from app.tf_reconciler import _reconcile_tf_files
        _reconcile_tf_files(d)

        init = subprocess.run([tf, "init", "-backend=false", "-input=false", "-no-color"],
                              cwd=d, capture_output=True, text=True, timeout=300)
        if init.returncode != 0:
            return False, f"init falló: {(init.stderr or init.stdout)[-300:]}"
        val = subprocess.run([tf, "validate", "-no-color"],
                             cwd=d, capture_output=True, text=True, timeout=120)
        if val.returncode != 0:
            return False, f"validate falló: {(val.stderr or val.stdout)[-300:]}"
    return True, f"módulo {nombre} válido"


CHECKS = {
    "routing": check_routing,
    "tool_bloqueada": check_tool_bloqueada,
    "guard_escritura": check_guard_escritura,
    "narrativa": check_narrativa,
    "modulo": check_modulo_valido,
}
