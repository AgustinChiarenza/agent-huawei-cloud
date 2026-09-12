"""
Local Terraform executor: writes files to disk and runs terraform CLI commands.

Each conversation gets its own working directory under TF_WORK_DIR/<conversation_id>/.
Supports: init, validate, plan, apply, destroy.
"""

import asyncio
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

from . import credentials  # noqa: E402 — env por-request para el subprocess

TF_WORK_DIR = Path(os.getenv("TF_WORK_DIR", "/tmp/terraform_workdirs"))
TF_BINARY = os.getenv("TF_BINARY", "terraform")
TF_TIMEOUT = int(os.getenv("TF_TIMEOUT", "120"))  # seconds
# apply/destroy tocan infra real y tardan MUCHO más que un plan: con los 120s de
# TF_TIMEOUT un apply normal se cortaba a la mitad. Timeout propio y generoso.
TF_APPLY_TIMEOUT = int(os.getenv("TF_APPLY_TIMEOUT", "1800"))  # seconds
# Margen para que terraform cierre ordenado tras el SIGTERM (escribe el state).
TF_TERM_GRACE_SEC = float(os.getenv("TF_TERM_GRACE_SEC", "15"))


def _timeout_for(command: str) -> int:
    return TF_APPLY_TIMEOUT if command in ("apply", "destroy") else TF_TIMEOUT

# Allowlist de nombres de archivo Terraform aceptados. Cualquier otro nombre
# debe terminar en .tf / .tfvars / .tfplan para ser escrito a disco.
TF_ALLOWED_FILES = {
    "main.tf", "variables.tf", "terraform.tfvars",
    "outputs.tf", "versions.tf", "providers.tf",
    "locals.tf", "data.tf",
}
TF_ALLOWED_EXT = (".tf", ".tfvars", ".tfplan")


@dataclass(frozen=True)
class TFResult:
    """Immutable result of a terraform command."""
    command: str
    success: bool
    stdout: str
    stderr: str
    returncode: int
    working_dir: str

    @property
    def output(self) -> str:
        return self.stdout + ("\n" + self.stderr if self.stderr.strip() else "")

    @property
    def is_error(self) -> bool:
        return not self.success


@dataclass(frozen=True)
class TFFileSet:
    """A set of Terraform files parsed from model output."""
    files: dict = field(default_factory=dict)  # filename -> content
    errors: list = field(default_factory=list)  # parse errors


def get_work_dir(conversation_id: int) -> Path:
    """Get (and create) the working directory for a conversation."""
    d = TF_WORK_DIR / str(conversation_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def clean_work_dir(conversation_id: int) -> None:
    """Remove the working directory for a conversation."""
    d = TF_WORK_DIR / str(conversation_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
        logger.info("Cleaned TF work dir: %s", d)


# Cache compartido de providers. Sin esto, CADA conversación se baja su propia
# copia del provider de huaweicloud (cientos de MB) dentro de su .terraform/.
PLUGIN_CACHE_DIR = Path(os.getenv("TF_PLUGIN_CACHE_DIR", str(TF_WORK_DIR / ".plugin-cache")))

# Días que sobrevive un work dir sin tocarse. Nadie llamaba a clean_work_dir(),
# así que los work dirs se acumulaban para siempre: mientras TF_WORK_DIR apuntaba
# a /tmp el restart del contenedor los limpiaba de casualidad, pero apuntando a un
# volumen persistente (que es lo que hay que hacer para no perder el state) el
# disco se llena y se lleva puesto también a Postgres.
WORKDIR_TTL_DAYS = int(os.getenv("TF_WORKDIR_TTL_DAYS", "7"))


def prune_work_dirs(ttl_days: int | None = None) -> list[str]:
    """Borra work dirs sin actividad en `ttl_days`. Devuelve los borrados.

    Sólo toca directorios cuyo nombre es un id de conversación (numérico, con el
    `-` de los ids sintéticos): el cache de plugins y cualquier otra cosa que
    viva ahí quedan intactos.
    """
    ttl = WORKDIR_TTL_DAYS if ttl_days is None else ttl_days
    if ttl <= 0 or not TF_WORK_DIR.exists():
        return []
    cutoff = time.time() - ttl * 86400
    borrados: list[str] = []
    for d in TF_WORK_DIR.iterdir():
        if not d.is_dir():
            continue
        nombre = d.name
        if not (nombre.lstrip("-").isdigit()):
            continue  # .plugin-cache y demás: no son conversaciones
        try:
            # mtime del propio dir: se toca al escribir archivos o correr terraform.
            if max((f.stat().st_mtime for f in d.rglob("*")), default=d.stat().st_mtime) >= cutoff:
                continue
            shutil.rmtree(d, ignore_errors=True)
            borrados.append(nombre)
        except OSError as e:
            logger.warning("prune_work_dirs: no se pudo revisar %s: %s", d, e)
    if borrados:
        logger.info("prune_work_dirs: %d work dirs viejos borrados (ttl=%dd)", len(borrados), ttl)
    return borrados


def _safe_filename(filename: str) -> str | None:
    """Sanitize a filename for safe writing under the work dir.

    Returns the basename if the name is allowed (allowlist or .tf/.tfvars/.tfplan
    extension), otherwise None. Defends against path traversal (``..``, absolute
    paths, separators) — only the basename is ever used.
    """
    if not filename or not isinstance(filename, str):
        return None
    # Take only the basename — strips any directory components.
    base = os.path.basename(filename.strip())
    if not base or base in {".", ".."}:
        return None
    if base in TF_ALLOWED_FILES:
        return base
    if base.lower().endswith(TF_ALLOWED_EXT):
        return base
    return None


def write_files(conversation_id: int, files: dict[str, str]) -> Path:
    """Write Terraform files to the working directory. Returns the work dir path.

    Only allowlisted filenames (or ``*.tf``/``*.tfvars``/``*.tfplan``) are written,
    and only their basename is used — path traversal via ``..`` or absolute paths
    is rejected. Unsafe names are skipped and logged.
    """
    work_dir = get_work_dir(conversation_id)
    for filename, content in files.items():
        safe = _safe_filename(filename)
        if safe is None:
            logger.warning("Skipping unsafe TF filename: %r", filename)
            continue
        filepath = work_dir / safe
        # Final guard: the resolved path must live inside the work dir.
        try:
            filepath.resolve().relative_to(work_dir.resolve())
        except ValueError:
            logger.warning("Skipping TF filename escaping work dir: %r", filename)
            continue
        filepath.write_text(content, encoding="utf-8")
        logger.info("Wrote %s (%d bytes)", filepath, len(content))
    _reconcile_tf_files(work_dir)
    return work_dir


# El reconciliador determinista vive en `tf_reconciler` (este archivo ya pasaba
# las 800 líneas de la convención). `_ensure_modules` se re-exporta porque
# `tf_modules` la referencia por el nombre viejo.
from .tf_reconciler import _ensure_modules, _reconcile_tf_files  # noqa: E402,F401


def parse_file_output(model_text: str) -> TFFileSet:
    """Parse file-by-file output from the model using <<<FILE:name>>> markers.

    Returns a TFFileSet with the parsed files and any errors.
    """
    files: dict[str, str] = {}
    errors: list[str] = []

    # Pattern: <<<FILE:filename>>> content <<<ENDFILE>>>
    pattern = re.compile(
        r"<<<FILE:(.+?)>>>\s*\n(.*?)<<<ENDFILE>>>",
        re.DOTALL,
    )

    matches = list(pattern.finditer(model_text))

    if not matches:
        # Fallback: el modelo no usó markers <<<FILE:name>>>. Antes asignábamos
        # bloques markdown a filenames por índice (main.tf, variables.tf, …), pero
        # eso es frágil: si el modelo devuelve los bloques en otro orden, se escribe
        # main.tf con el contenido de variables.tf y el plan rompe silenciosamente.
        # Ahora devolvemos vacío y dejamos que el caller/self-heal regenere con
        # markers. Sólo logueamos para observabilidad.
        md_pattern = re.compile(
            r"```(?:hcl|terraform)?\s*\n(.*?)```",
            re.DOTALL,
        )
        md_matches = list(md_pattern.finditer(model_text))
        if md_matches:
            logger.warning(
                "parse_file_output: %d bloque(s) markdown sin marker <<<FILE:name>>>. "
                "No se adivina filename por índice (frágil). Devolviendo vacío.",
                len(md_matches),
            )
        errors.append("No <<<FILE:name>>> markers found in model output")
        return TFFileSet(files=files, errors=errors)

    for match in matches:
        filename = match.group(1).strip()
        # NO hacer .strip() al contenido: los archivos HCL pueden tener
        # indentación o blank lines significativos. Strip sólo el \n final
        # que deja el patrón, no el contenido del archivo.
        content = match.group(2).rstrip("\n")

        # Sólo archivos de Terraform. El modelo usa los mismos marcadores para
        # devolver otros archivos (un CSV de cotización, por ejemplo): si eso
        # entrara acá, handle_chat_with_terraform vería "hay archivos" y
        # correría init/validate/plan sobre un workdir sin .tf — y el
        # self-heal terminaba inventando un ECS para que el plan pasara.
        if filename not in TF_ALLOWED_FILES and not filename.lower().endswith(TF_ALLOWED_EXT):
            errors.append(f"Unusual filename: {filename}")
            continue

        files[filename] = content

    return TFFileSet(files=files, errors=errors)


async def _terminate(proc, grace: float = TF_TERM_GRACE_SEC) -> None:
    """Corta un terraform colgado y espera a que muera.

    Sin esto, al vencer el timeout sólo se cancelaba el `communicate()`: el
    proceso seguía vivo creando o destruyendo infra REAL, con el lock del state
    tomado, mientras la app ya había reportado "timed out". El siguiente intento
    del usuario se encontraba con el state lockeado o con recursos duplicados.

    SIGTERM primero — terraform lo maneja: termina la operación en curso y
    escribe el state — y SIGKILL sólo si no afloja dentro del margen.
    """
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
        logger.info("terraform: proceso terminado con SIGTERM tras el timeout")
        return
    except TimeoutError:
        logger.warning("terraform: no respondió al SIGTERM en %ss → SIGKILL", grace)
    try:
        proc.kill()
        await proc.wait()
    except ProcessLookupError:
        pass


async def run_terraform(command: str, work_dir: Path, extra_args: list[str] | None = None) -> TFResult:
    """Run a terraform command and return the result.

    Args:
        command: The terraform subcommand (init, validate, plan, apply, destroy).
        work_dir: The working directory containing .tf files.
        extra_args: Additional arguments to pass to terraform.

    Returns:
        TFResult with success status and output.
    """
    args = [TF_BINARY, command]
    if extra_args:
        args.extend(extra_args)

    # Command-specific defaults
    if command == "plan":
        args.extend(["-input=false", "-no-color"])
    elif command in ("apply", "destroy"):
        args.extend(["-input=false", "-no-color", "-auto-approve"])
    elif command == "validate":
        args.append("-no-color")
    elif command == "init":
        args.extend(["-input=false", "-no-color"])

    logger.info("Running: %s (cwd=%s)", " ".join(args), work_dir)

    # El bucket de state se asegura acá (no en el startup): es el primer punto
    # donde existen las creds del usuario. Idempotente y una sola vez por proceso.
    if command == "init":
        try:
            from . import tf_backend
            if tf_backend.is_enabled():
                r = await asyncio.to_thread(tf_backend.ensure_state_bucket_once)
                if not r.get("ok"):
                    logger.warning("tf_backend: bucket de state no asegurado: %s", r.get("error"))
        except Exception as e:  # noqa: BLE001
            logger.warning("tf_backend: ensure_state_bucket_once falló: %s", e)

    # Env por-request: heredamos el del proceso PERO inyectamos TF_VAR_* desde
    # las creds request-scoped del usuario. Así nunca
    # escribimos AK/SK en os.environ del padre: viven solo en el subprocess.
    env = dict(os.environ)
    # Cache compartido de providers entre conversaciones: sin esto cada init se
    # baja de nuevo el provider entero y lo deja dentro del work dir.
    try:
        PLUGIN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        env["TF_PLUGIN_CACHE_DIR"] = str(PLUGIN_CACHE_DIR)
    except OSError as e:
        logger.warning("No se pudo preparar TF_PLUGIN_CACHE_DIR (%s): %s", PLUGIN_CACHE_DIR, e)
    creds = credentials.resolve_creds()
    if creds is not None:
        env["TF_VAR_access_key"] = creds.access_key
        env["TF_VAR_secret_key"] = creds.secret_key
        env["HUAWEI_DEFAULT_REGION"] = creds.region
        # Backend OBS (S3-compatible) lee las creds de AWS_* env vars.
        # Sólo cuando el backend está habilitado → no contaminar otros comandos.
        try:
            from . import tf_backend
            if tf_backend.is_enabled():
                env["AWS_ACCESS_KEY_ID"] = creds.access_key
                env["AWS_SECRET_ACCESS_KEY"] = creds.secret_key
        except Exception:  # noqa: BLE001
            pass

    proc = None
    timeout = _timeout_for(command)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(work_dir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout,
        )

        stdout_str = stdout.decode("utf-8", errors="replace")
        stderr_str = stderr.decode("utf-8", errors="replace")
        success = proc.returncode == 0

        result = TFResult(
            command=command,
            success=success,
            stdout=stdout_str,
            stderr=stderr_str,
            # proc.returncode puede ser 0 (success) — `0 or 1` da 1 y rompe
            # drift detection (todo plan sin drift se reporta como error).
            returncode=proc.returncode if proc.returncode is not None else 1,
            working_dir=str(work_dir),
        )

        logger.info(
            "terraform %s: success=%s rc=%d stdout=%d stderr=%d",
            command, success, result.returncode,
            len(stdout_str), len(stderr_str),
        )
        if success and command in ("apply", "destroy"):
            # La cuenta cambió: el snapshot del agente tiene que enterarse o le
            # sigue contando al usuario el inventario de antes del apply.
            from .agent import snapshot

            snapshot.marcar_mutacion()
        return result

    except TimeoutError:
        logger.error("terraform %s timed out after %ds", command, timeout)
        await _terminate(proc)
        return TFResult(
            command=command, success=False,
            stdout="",
            stderr=(
                f"terraform {command} superó el timeout de {timeout}s y se abortó. "
                f"Si era un apply, puede haber recursos a medio crear: revisá el "
                f"state y la consola de Huawei antes de reintentar."
            ),
            returncode=-1, working_dir=str(work_dir),
        )
    except FileNotFoundError:
        logger.error("terraform binary not found: %s", TF_BINARY)
        return TFResult(
            command=command, success=False,
            stdout="", stderr=f"terraform binary not found: {TF_BINARY}",
            returncode=-1, working_dir=str(work_dir),
        )
    except asyncio.CancelledError:
        # El cliente cortó (fetch abortado, SSE cerrado): no dejamos el proceso
        # suelto tocando infra.
        await _terminate(proc)
        raise
    except Exception as e:
        logger.error("terraform %s failed: %s", command, e)
        await _terminate(proc)
        return TFResult(
            command=command, success=False,
            stdout="", stderr=str(e),
            returncode=-1, working_dir=str(work_dir),
        )


async def tf_init(conversation_id: int) -> TFResult:
    """Run terraform init in the conversation's work directory.

    Si el backend OBS está habilitado y hay state local previo (migración de
    local → remoto), reintenta con `-migrate-state` si el primer init lo requiere.
    """
    work_dir = get_work_dir(conversation_id)
    result = await run_terraform("init", work_dir)
    if not result.success and _needs_migrate(result):
        logger.info("tf_init: reintentando con -migrate-state (state local → backend OBS)")
        result = await run_terraform("init", work_dir, extra_args=["-migrate-state"])
    return result


def _needs_migrate(result: TFResult) -> bool:
    """Detecta si init falló pidiendo -migrate-state (cambio de backend con state local)."""
    text = f"{result.stdout}\n{result.stderr}".lower()
    return "migrate-state" in text or "migrate state" in text


async def tf_validate(conversation_id: int) -> TFResult:
    """Run terraform validate in the conversation's work directory."""
    work_dir = get_work_dir(conversation_id)
    return await run_terraform("validate", work_dir)


async def tf_plan(conversation_id: int) -> TFResult:
    """Run terraform plan in the conversation's work directory."""
    work_dir = get_work_dir(conversation_id)
    return await run_terraform("plan", work_dir)


async def tf_apply(conversation_id: int) -> TFResult:
    """Run terraform apply in the conversation's work directory."""
    work_dir = get_work_dir(conversation_id)
    return await run_terraform("apply", work_dir)


async def tf_destroy(conversation_id: int) -> TFResult:
    """Run terraform destroy in the conversation's work directory."""
    work_dir = get_work_dir(conversation_id)
    return await run_terraform("destroy", work_dir)


async def tf_plan_out(conversation_id: int) -> TFResult:
    """Run `terraform plan -out=plan.tfplan` guardando el plan binario para luego
    inspeccionarlo con `tf_show_json` (cost estimation pre-apply)."""
    work_dir = get_work_dir(conversation_id)
    return await run_terraform("plan", work_dir, extra_args=["-out=plan.tfplan"])


async def tf_show_json(conversation_id: int) -> TFResult:
    """Run `terraform show -json plan.tfplan` → stdout es el plan en JSON.
    Requiere que `tf_plan_out` haya corrido antes en el mismo work dir."""
    work_dir = get_work_dir(conversation_id)
    return await run_terraform("show", work_dir, extra_args=["-json", "plan.tfplan"])


async def tf_import(conversation_id: int, address: str, resource_id: str) -> TFResult:
    """Run `terraform import <address> <id>` para traer un recurso existente al state.
    Usado por las acciones correctivas de resize."""
    work_dir = get_work_dir(conversation_id)
    return await run_terraform("import", work_dir, extra_args=[address, resource_id])


async def tf_plan_generate_config(conversation_id: int) -> TFResult:
    """Run `terraform plan -out=plan.tfplan -generate-config-out=generated.tf`.

    Después de un `terraform import` sobre un resource block vacío, esto genera el
    HCL completo del recurso desde el state (TF >= 1.5). El archivo `generated.tf`
    queda en el work dir listo para leer.
    """
    work_dir = get_work_dir(conversation_id)
    return await run_terraform(
        "plan", work_dir,
        extra_args=["-out=plan.tfplan", "-generate-config-out=generated.tf"],
    )


# Flavors con stock histórico en la-south-2 / la-north-2. Se usan como fallback
# cuando el flavor elegido por el modelo está agotado ("is sold out", Ecs.0018).
# Orden: de más chico/barato a más grande. Se saltean los ya probados.
FALLBACK_FLAVORS = (
    "s6.large.2",   # 2 vCPU / 4 GB — general purpose, buena disponibilidad
    "s3.small.1",   # 1 vCPU / 1 GB — el más barato
    "s7n.small.1",
    "t6.small.1",
    "s6.medium.4",
    "s6.large.4",
    "c6.large.2",
)

_SOLD_OUT_RE = re.compile(r"is\s+sold\s+out", re.IGNORECASE)
_FLAVOR_IN_MSG_RE = re.compile(r"[Ff]lavor\s+([a-z0-9.]+)\s+is\s+sold\s+out")


def _substitute_flavor(work_dir: Path, new_flavor: str) -> bool:
    """Reemplaza flavor_id/flavor_name en main.tf y terraform.tfvars por new_flavor."""
    changed = False
    for fname in ("main.tf", "terraform.tfvars"):
        p = work_dir / fname
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        new = re.sub(r'(flavor_id\s*=\s*)"[^"]*"', rf'\1"{new_flavor}"', text)
        new = re.sub(r'(flavor_name\s*=\s*)"[^"]*"', rf'\1"{new_flavor}"', new)
        if new != text:
            p.write_text(new, encoding="utf-8")
            changed = True
    return changed


async def tf_apply_with_healing(conversation_id: int, max_tries: int = 5) -> TFResult:
    """terraform apply con auto-curación de flavors agotados.

    Si apply falla con "is sold out" (Ecs.0018), prueba flavors alternativos
    con stock, re-plan y re-apply. Los recursos ya creados (VPC, subnet, secgroup,
    etc.) quedan en state y no se recrean. Devuelve el resultado final.
    """
    work_dir = get_work_dir(conversation_id)
    result = await run_terraform("apply", work_dir)
    if result.success:
        return result

    combined = f"{result.stdout}\n{result.stderr}"
    if not _SOLD_OUT_RE.search(combined):
        return result  # no es un issue de flavor agotado

    tried: set[str] = set()
    m = _FLAVOR_IN_MSG_RE.search(combined)
    if m:
        tried.add(m.group(1))
    logger.warning("Apply falló por flavor agotado; intentando fallbacks %s", FALLBACK_FLAVORS)

    for _ in range(max_tries):
        cand = next((f for f in FALLBACK_FLAVORS if f not in tried), None)
        if not cand:
            break
        tried.add(cand)
        logger.info("Apply heal: probando flavor %s", cand)
        if not _substitute_flavor(work_dir, cand):
            # no había flavor para reemplazar; nada que hacer
            break
        plan = await run_terraform("plan", work_dir)
        if not plan.success:
            logger.warning("Apply heal: plan falló con %s, probando siguiente", cand)
            continue
        result = await run_terraform("apply", work_dir)
        if result.success:
            logger.info("Apply heal: éxito con flavor %s", cand)
            return result
        combined = f"{result.stdout}\n{result.stderr}"
        if not _SOLD_OUT_RE.search(combined):
            return result  # otro error, no es flavor
    return result


def read_files(conversation_id: int) -> dict[str, str]:
    """Los .tf/.tfvars del work dir, por nombre. No entra en `.terraform/` ni
    lee state ni planes: es lo que el modelo escribió (o el reconciliador
    agregó) y lo único que tiene sentido pedirle que corrija."""
    work_dir = TF_WORK_DIR / str(conversation_id)
    if not work_dir.is_dir():
        return {}
    out: dict[str, str] = {}
    for f in sorted(work_dir.iterdir()):
        if f.is_file() and f.name.lower().endswith((".tf", ".tfvars")):
            try:
                out[f.name] = f.read_text(encoding="utf-8")
            except OSError as e:
                logger.warning("no se pudo leer %s para el self-heal: %s", f, e)
    return out


# Tope de HCL que viaja en el prompt de self-heal. Un módulo grande son ~10k
# chars; más que esto y el error queda enterrado entre archivos que no son
# el problema.
_HEAL_MAX_CHARS = 16_000
# Terraform nombra el archivo en cada diagnóstico: `on main.tf line 12,`.
_RE_ARCHIVO_EN_ERROR = re.compile(r"\bon\s+([\w.\-]+\.tf(?:vars)?)\s+line\s+\d+", re.I)


def archivos_para_heal(error_message: str, files: dict[str, str]) -> dict[str, str]:
    """Qué archivos mostrarle al modelo junto con el error.

    Primero los que el diagnóstico nombra (`on main.tf line 12`): ahí está el
    problema. Si no nombra ninguno (fallo del provider, variable sin declarar
    que puede estar en cualquiera) van todos. En ambos casos se corta en
    `_HEAL_MAX_CHARS` priorizando los nombrados, para no reventar el contexto.
    """
    nombrados = []
    for m in _RE_ARCHIVO_EN_ERROR.finditer(error_message or ""):
        nombre = m.group(1)
        if nombre in files and nombre not in nombrados:
            nombrados.append(nombre)
    orden = nombrados + [n for n in sorted(files) if n not in nombrados]
    out: dict[str, str] = {}
    usado = 0
    for nombre in orden:
        contenido = files[nombre]
        if usado + len(contenido) > _HEAL_MAX_CHARS and out:
            break
        out[nombre] = contenido[:_HEAL_MAX_CHARS]
        usado += len(out[nombre])
    return out


def formatear_archivos_para_heal(files: dict[str, str]) -> str:
    """Los archivos en el mismo formato en que el modelo los devuelve, así el
    ejemplo de salida está en el propio prompt."""
    return "\n\n".join(
        f"<<<FILE:{nombre}>>>\n{contenido}\n<<<ENDFILE>>>" for nombre, contenido in files.items()
    )


def extract_error_summary(result: TFResult) -> str:
    """Extract a concise error summary from a failed TFResult for the model to fix."""
    output = (result.stdout or "") + (("\n" + result.stderr) if result.stderr else "")
    # Truncate very long outputs but keep the error lines. El corte final es a
    # 3000 chars para que el prompt no explote el contexto del modelo.
    if len(output) > 3000:
        lines = output.split("\n")
        # Keep first 20 and last 40 lines (errors are usually at the end)
        if len(lines) > 60:
            kept = lines[:20] + ["... [truncated] ..."] + lines[-40:]
            output = "\n".join(kept)
    return output[:3000]
