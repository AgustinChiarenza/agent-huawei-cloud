"""
Local Terraform executor: writes files to disk and runs terraform CLI commands.

Each conversation gets its own working directory under TF_WORK_DIR/<conversation_id>/.
Supports: init, validate, plan, apply, destroy.
"""

import os
import re
import json
import logging
import asyncio
import shutil
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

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


# ---------------------------------------------------------------------------
# Reconciliador determinista de archivos Terraform.
#
# glm-5.2 suele generar archivos inconsistentes: main.tf referencia var.X que
# no se declara en variables.tf, o terraform.tfvars usa una key (image_name)
# que no matchea la variable declarada (image_id). En vez de depender de que
# el modelo se auto-cure (lo hace mal), reconciliamos los archivos después
# de escribirlos:
#   1. Credenciales: stripear access_key/secret_key de terraform.tfvars para
#      que TF_VAR_access_key/TF_VAR_secret_key (env) sean la única fuente.
#      En terraform v1.9 tfvars pisa a TF_VAR_, así que hay que sacarlos.
#   2. Auto-declarar var.X referenciadas pero no declaradas.
#   3. Remapear keys huérfanas de tfvars (image_name -> image_id) por prefix.
#   4. Dropear keys de tfvars sin variable declarada (silencia warnings).
# ---------------------------------------------------------------------------

_VAR_DECL_RE = re.compile(r'variable\s+"([^"]+)"')
_VAR_REF_RE = re.compile(r'\bvar\.([a-z_][a-z0-9_]*)')
_TFVARS_KEY_RE = re.compile(r'^([a-z_][a-z0-9_]*)\s*=')

# Argumentos que NUNCA son válidos en resources de Huawei Cloud y que el modelo
# iguala con frecuencia (p. ej. delete_eip no existe en huaweicloud_compute_instance
# ni en huaweicloud_vpc_eip). Se stripean de cualquier .tf.
_INVALID_ARGS = ("delete_eip",)

_PROVIDER_DECL_RE = re.compile(r'provider\s+"huaweicloud"')
_HUAWEI_RESOURCE_RE = re.compile(r'resource\s+"huaweicloud_')


def _fix_numeric_var_types(work_dir: Path) -> None:
    """Fuerza type=number en variables usadas como atributos numéricos.

    Defensa en profundidad contra un error recurrente del modelo: declarar
    p. ej. `eip_bandwidth_size` como `type = string, default = ""` y usarlo en
    `bandwidth { size = var.eip_bandwidth_size }`, donde `size` espera un number.
    terraform plan falla con "Inappropriate value for attribute size: a number
    is required". Acá lo arreglamos deterministamente:

    1. Detectar `size = var.<name>` (y otros attrs numéricos conocidos) en main.tf.
    2. En variables.tf, para esos <name>, si type=string → type=number y default
       numérico (5 para bandwidth size, o el valor existente si ya es número).
    3. En terraform.tfvars, descomillar/forzar valor entero para esos <name>.
    """
    NUMERIC_ATTRS = ("size",)
    main_path = work_dir / "main.tf"
    vars_path = work_dir / "variables.tf"
    tfvars_path = work_dir / "terraform.tfvars"
    if not main_path.exists() or not vars_path.exists():
        return

    main_text = main_path.read_text(encoding="utf-8", errors="replace")
    # size = var.<name>
    num_var_re = re.compile(
        r'\b(' + "|".join(NUMERIC_ATTRS) + r')\s*=\s*var\.([a-z_][a-z0-9_]*)\b'
    )
    num_vars = {m.group(2) for m in num_var_re.finditer(main_text)}
    if not num_vars:
        return

    # 2. variables.tf: forzar type=number + default numérico para esos vars.
    var_block_re = re.compile(
        r'(variable\s+"([a-z_][a-z0-9_]*)"\s*\{[^}]*?\})',
        re.DOTALL,
    )
    vars_text = vars_path.read_text(encoding="utf-8", errors="replace")
    changed_vars = False

    def _fix_block(m: re.Match) -> str:
        nonlocal changed_vars
        block, name = m.group(1), m.group(2)
        if name not in num_vars:
            return block
        # default razonable por nombre
        default_val = 5 if "bandwidth" in name or "size" in name else 1
        new_block = block
        # type = string -> type = number
        new_block2 = re.sub(r'\btype\s*=\s*string\b', 'type  = number', new_block)
        # default = "..." -> default = <int>  (si era string vacío o numérico entre comillas)
        def _default_repl(dm: re.Match) -> str:
            v = dm.group(1).strip().strip('"').strip("'")
            try:
                return f"default = {int(v)}"
            except ValueError:
                return f"default = {default_val}"
        new_block2 = re.sub(r'\bdefault\s*=\s*("([^"]*)"|\'([^\']*)\')', _default_repl, new_block2)
        # si no había default, agregarlo
        if "default" not in new_block2:
            new_block2 = new_block2.rstrip().rstrip("}") + f"\n  default = {default_val}\n}}"
        if new_block2 != block:
            changed_vars = True
        return new_block2

    new_vars_text = var_block_re.sub(_fix_block, vars_text)
    if changed_vars:
        vars_path.write_text(new_vars_text, encoding="utf-8")
        logger.info("Reconciler: forzado type=number en vars: %s", sorted(num_vars))

    # 3. terraform.tfvars: descomillar/forzar entero para esos keys.
    if not tfvars_path.exists():
        return
    tv_text = tfvars_path.read_text(encoding="utf-8", errors="replace")
    changed_tv = False
    out_lines = []
    for line in tv_text.splitlines():
        m = re.match(r'^(\s*)([a-z_][a-z0-9_]*)\s*=\s*(.+?)\s*(#.*)?$', line)
        if m and m.group(2) in num_vars:
            indent, key, val, comment = m.group(1), m.group(2), m.group(3), m.group(4) or ""
            v = val.strip().strip('"').strip("'")
            try:
                int(v)
                numeric_val = v
            except ValueError:
                numeric_val = "5" if "bandwidth" in key or "size" in key else "1"
            new_line = f"{indent}{key} = {numeric_val}  {comment}".rstrip()
            if new_line != line:
                changed_tv = True
            out_lines.append(new_line)
        else:
            out_lines.append(line)
    if changed_tv:
        tfvars_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        logger.info("Reconciler: normalizados a número los tfvars: %s", sorted(num_vars))


def _strip_invalid_args(tf_files: list[Path]) -> bool:
    """Elimina argumentos inválidos (p. ej. delete_eip) de todos los .tf.

    Defensa en profundidad: el system prompt ya dice que no los use, pero glm
    igual los agrega a veces y rompen `terraform validate`. Acá los sacamos
    deterministamente después de escribir los archivos.
    """
    changed = False
    bad_lines = re.compile(
        r"^\s*(" + "|".join(re.escape(a) for a in _INVALID_ARGS) + r")\s*=.*$\n?",
        re.MULTILINE,
    )
    for p in tf_files:
        text = p.read_text(encoding="utf-8", errors="replace")
        new_text = bad_lines.sub("", text)
        if new_text != text:
            p.write_text(new_text, encoding="utf-8")
            changed = True
            logger.info("Reconciler: stripped invalid args (%s) from %s", _INVALID_ARGS, p.name)
    return changed


def _ensure_provider_block(tf_files: list[Path], work_dir: Path) -> None:
    """Garantiza que exista un provider \"huaweicloud\" block y las vars de credenciales.

    Si hay resources huaweicloud_* pero ningún provider block, inyecta uno en
    providers.tf (o main.tf) referenciando var.region / var.access_key /
    var.secret_key. También asegura que variables.tf declare region, access_key
    y secret_key. Esto evita el error 'region should be provided' / 'requires
    explicit configuration' cuando el modelo se olvida del provider block.
    """
    all_text = "".join(p.read_text(encoding="utf-8", errors="replace") for p in tf_files)
    if not _HUAWEI_RESOURCE_RE.search(all_text):
        return  # no hay resources huaweicloud, nada que garantizar

    has_provider = _PROVIDER_DECL_RE.search(all_text) is not None

    if not has_provider:
        provider_block = (
            '\nprovider "huaweicloud" {\n'
            '  region     = var.region\n'
            '  access_key = var.access_key\n'
            '  secret_key = var.secret_key\n'
            '}\n'
        )
        target = work_dir / "providers.tf"
        if target.exists():
            target.write_text(target.read_text(encoding="utf-8", errors="replace") + "\n# auto-injected by reconciler\n" + provider_block, encoding="utf-8")
        else:
            target.write_text("# auto-injected by reconciler\n" + provider_block, encoding="utf-8")
        logger.info("Reconciler: injected missing provider \"huaweicloud\" block into providers.tf")

    # Asegurar declaraciones de region / access_key / secret_key en variables.tf.
    vp = work_dir / "variables.tf"
    declared: set[str] = set()
    if vp.exists():
        declared.update(_VAR_DECL_RE.findall(vp.read_text(encoding="utf-8", errors="replace")))

    cred_vars = {
        "region": 'variable "region" {\n  type    = string\n  default = "la-south-2"\n}\n',
        "access_key": 'variable "access_key" {\n  type      = string\n  sensitive = true\n}\n',
        "secret_key": 'variable "secret_key" {\n  type      = string\n  sensitive = true\n}\n',
    }
    missing = [v for v in cred_vars if v not in declared]
    if missing:
        block = "\n# credential vars auto-injected by reconciler\n" + "".join(cred_vars[v] for v in missing)
        if vp.exists():
            with vp.open("a", encoding="utf-8") as f:
                f.write(block)
        else:
            vp.write_text(block, encoding="utf-8")
        logger.info("Reconciler: ensured credential vars declared: %s", missing)


def _ensure_versions_tf(tf_files: list[Path], work_dir: Path) -> None:
    """Garantiza que versions.tf declare el provider huaweicloud con el source
    correcto (huaweicloud/huaweicloud). Sin esto, terraform init busca
    hashicorp/huaweicloud (que no existe) y falla.
    """
    all_text = "".join(p.read_text(encoding="utf-8", errors="replace") for p in tf_files)
    if not _HUAWEI_RESOURCE_RE.search(all_text):
        return
    if "huaweicloud/huaweicloud" in all_text:
        return  # ya está declarado con el source correcto

    versions_block = (
        '\nterraform {\n'
        '  required_version = ">= 1.5"\n'
        '  required_providers {\n'
        '    huaweicloud = {\n'
        '      source  = "huaweicloud/huaweicloud"\n'
        '      version = ">= 1.0"\n'
        '    }\n'
        '  }\n'
        '}\n'
    )
    target = work_dir / "versions.tf"
    if target.exists():
        target.write_text(target.read_text(encoding="utf-8", errors="replace") + "\n# auto-injected by reconciler\n" + versions_block, encoding="utf-8")
    else:
        target.write_text("# auto-injected by reconciler\n" + versions_block, encoding="utf-8")
    logger.info("Reconciler: ensured versions.tf with huaweicloud/huaweicloud provider source")


def _strip_balanced_block(text: str, start: int) -> tuple[str, int] | None:
    """Dado un índice `start` que apunta a una '{', devuelve (contenido_hasta_close, idx_close).
    Respeta llaves anidadas y strings. None si no encuentra el cierre."""
    depth = 0
    i = start
    in_str = False
    quote = ""
    while i < len(text):
        c = text[i]
        if in_str:
            if c == quote and text[i - 1] != "\\":
                in_str = False
        else:
            if c in ('"', "'"):
                in_str = True
                quote = c
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return (text[start:i + 1], i + 1)
        i += 1
    return None


def _dedupe_required_providers(work_dir: Path) -> None:
    """Garantiza un único bloque `required_providers` en todo el módulo.

    El modelo suele poner `terraform { required_providers { ... } }` en main.tf
    Y el reconciler lo garantiza en versions.tf → "Duplicate required providers
    configuration". Canonicalizamos: versions.tf es la única fuente. De cualquier
    otro .tf, sacamos los bloques `required_providers { ... }`; si el bloque
    `terraform { }` queda vacío, lo eliminamos entero. Si versions.tf no tenía
    required_providers, le inyectamos el que removimos.
    """
    versions = work_dir / "versions.tf"
    other_files = [p for p in work_dir.glob("*.tf") if p.name != "versions.tf"]

    removed_block: str | None = None  # un required_providers block rescatado

    for p in other_files:
        text = p.read_text(encoding="utf-8", errors="replace")
        if "required_providers" not in text:
            continue
        new_text = text
        idx = 0
        while True:
            m = re.search(r'\brequired_providers\s*\{', new_text[idx:])
            if not m:
                break
            brace_start = idx + m.end() - 1  # idx of '{'
            res = _strip_balanced_block(new_text, brace_start)
            if not res:
                break
            block, _end = res
            rp_start = idx + m.start()
            # rescatar el primer block con huaweicloud (preferido) si no hay
            captured = new_text[rp_start:brace_start + len(block)]
            if removed_block is None or "huaweicloud" in captured:
                removed_block = captured
            new_text = new_text[:rp_start] + new_text[brace_start + len(block):]
            idx = rp_start
        # Limpiar bloques terraform { } que quedaron vacíos
        i = 0
        while True:
            m = re.search(r'\bterraform\s*\{', new_text[i:])
            if not m:
                break
            brace_start = i + m.end() - 1
            res = _strip_balanced_block(new_text, brace_start)
            if not res:
                break
            tf_block, _end = res
            block_body = new_text[brace_start + 1:brace_start + len(tf_block) - 1]
            stripped = re.sub(r'required_version\s*=\s*"[^"]*"', '', block_body)
            stripped = re.sub(r'#.*', '', stripped)
            if stripped.strip() == "":
                tf_start = i + m.start()
                new_text = new_text[:tf_start] + new_text[brace_start + len(tf_block):]
                i = tf_start
            else:
                i = brace_start + len(tf_block)
        if new_text != text:
            p.write_text(new_text, encoding="utf-8")
            logger.info("Reconciler: deduped required_providers from %s", p.name)

    # Si versions.tf no tiene required_providers pero rescatamos uno, inyectarlo.
    if removed_block:
        v_text = versions.read_text(encoding="utf-8", errors="replace") if versions.exists() else ""
        if "required_providers" not in v_text:
            inj = f"\n# consolidated by reconciler\nterraform {{\n  {removed_block.strip()}\n}}\n"
            if versions.exists():
                versions.write_text(v_text + inj, encoding="utf-8")
            else:
                versions.write_text(inj, encoding="utf-8")
            logger.info("Reconciler: consolidated required_providers into versions.tf")


def _infer_default(var_name: str, tfvars: dict[str, str]) -> str:
    n = var_name.lower()
    if "gateway" in n:
        cidr = tfvars.get("subnet_cidr", "")
        if "/" in cidr:
            base = cidr.split("/")[0]
            parts = base.split(".")
            if len(parts) == 4:
                parts[3] = "1"
                return ".".join(parts)
        return "192.168.0.1"
    if "cidr" in n:
        return "192.168.0.0/24"
    if "name" in n:
        return f"tf-{var_name}"
    if "region" in n:
        return "cn-north-4"
    return ""


def _ensure_backend_block(work_dir: Path) -> None:
    """Inyecta/actualiza el bloque `backend "obs" {}` en versions.tf cuando el
    backend OBS está habilitado. Usa el conversation_id del work dir para el key.

    Si versions.tf no tiene bloque `terraform {}`, lo crea. Si ya tiene un backend
    "obs", lo reemplaza (para que el key siga al conv_id actual).
    """
    try:
        from . import tf_backend
        if not tf_backend.is_enabled():
            return
    except Exception:  # noqa: BLE001
        return

    # conv_id desde el nombre del work dir (TF_WORK_DIR/<conv_id>).
    try:
        conv_id = int(work_dir.name)
    except ValueError:
        return
    if conv_id < 0:
        # work dirs sintéticos (imports/acciones) — backend con key propio.
        pass

    versions = work_dir / "versions.tf"
    text = versions.read_text(encoding="utf-8", errors="replace") if versions.exists() else ""

    new_backend = tf_backend.backend_block(conv_id)
    # ¿Ya hay un backend "obs"?
    if re.search(r'backend\s+"obs"\s*\{', text):
        # Reemplazar el bloque existente (de "backend "obs" {" al "}" que lo cierra).
        def _repl(m: re.Match) -> str:
            return new_backend
        text = re.sub(
            r'  backend "obs" \{[^}]*\}\n',
            _repl, text, count=1, flags=re.DOTALL,
        )
        versions.write_text(text, encoding="utf-8")
        return

    # No hay backend obs → inyectar dentro del bloque terraform { }.
    m = re.search(r'terraform\s*\{', text)
    if m:
        # Insertar justo después de la llave de apertura del bloque terraform.
        insert_at = m.end()
        text = text[:insert_at] + "\n" + new_backend + text[insert_at:]
    else:
        # Crear el bloque terraform { backend "obs" {} } completo.
        text = text + "\nterraform {\n" + new_backend + "}\n"
    versions.write_text(text, encoding="utf-8")
    logger.info("Reconciler: inyectado backend \"obs\" en versions.tf (key=%s)", tf_backend.state_key(conv_id))


def _ensure_modules(work_dir: Path) -> None:
    """Materializa módulos locales referenciados desde root main.tf.

    Si un .tf raíz tiene `module "X" { source = "./modules/<name>" }` y <name>
    es un módulo conocido del registry, escribe `modules/<name>/*.tf` desde el
    template. Así `terraform init` encuentra el módulo local.
    """
    try:
        from . import tf_modules
    except Exception:  # noqa: BLE001
        return
    try:
        tf_modules.ensure_modules(work_dir)
    except Exception as e:  # noqa: BLE001
        logger.warning("Reconciler: ensure_modules falló (no bloquea): %s", e)


def _reconcile_tf_files(work_dir: Path) -> None:
    tf_files = [p for p in work_dir.glob("*.tf")]
    if not tf_files:
        return

    # 0. Sanitizar argumentos inválidos (delete_eip, ...) y garantizar provider
    #    block + versions.tf + vars de credenciales antes de cualquier otra
    #    reconciliación.
    _strip_invalid_args(tf_files)
    _ensure_provider_block(tf_files, work_dir)
    _ensure_versions_tf(tf_files, work_dir)
    _fix_numeric_var_types(work_dir)
    _dedupe_required_providers(work_dir)
    _ensure_backend_block(work_dir)
    _ensure_modules(work_dir)
    tf_files = [p for p in work_dir.glob("*.tf")]

    declared: set[str] = set()
    referenced: set[str] = set()
    for p in tf_files:
        text = p.read_text(encoding="utf-8", errors="replace")
        declared.update(_VAR_DECL_RE.findall(text))
        referenced.update(_VAR_REF_RE.findall(text))

    # 1. Credenciales: stripear access_key/secret_key de terraform.tfvars.
    tfvars_path = work_dir / "terraform.tfvars"
    tfvars: dict[str, str] = {}
    tfvars_lines: list[str] = []
    if tfvars_path.exists():
        for line in tfvars_path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _TFVARS_KEY_RE.match(line.strip())
            if m and m.group(1) in ("access_key", "secret_key"):
                continue  # drop — TF_VAR_* env is the source
            tfvars_lines.append(line)
            if m:
                # capture value (best effort, strip quotes)
                val = line.split("=", 1)[1].strip().strip('"')
                tfvars[m.group(1)] = val
        tfvars_path.write_text("\n".join(tfvars_lines) + "\n", encoding="utf-8")

    tfvars_keys = set(tfvars.keys())

    # 2. Auto-declarar var.X referenciadas pero no declaradas.
    missing_decl = sorted(referenced - declared)
    if missing_decl and (work_dir / "variables.tf").exists():
        vp = work_dir / "variables.tf"
        blocks = []
        for name in missing_decl:
            default = _infer_default(name, tfvars)
            blocks.append(
                f'\nvariable "{name}" {{\n  type    = string\n'
                f'  default = "{default}"\n}}\n'
            )
        with vp.open("a", encoding="utf-8") as f:
            f.write("\n# auto-declared by reconciler\n" + "".join(blocks))
        declared.update(missing_decl)
        logger.info("Reconciler: auto-declared %d vars: %s", len(missing_decl), missing_decl)

    # 3. Remapear keys huérfanas de tfvars por prefix (image_name -> image_id).
    orphan_keys = sorted(tfvars_keys - declared)
    if orphan_keys and tfvars_path.exists():
        unset_declared = sorted(declared - tfvars_keys)
        remap: dict[str, str] = {}
        for k in orphan_keys:
            ktok = k.split("_")[0]
            cands = [v for v in unset_declared if v.split("_")[0] == ktok and v not in remap.values()]
            if len(cands) == 1:
                remap[k] = cands[0]
        if remap:
            text = tfvars_path.read_text(encoding="utf-8", errors="replace")
            for old, new in remap.items():
                text = re.sub(rf'^({re.escape(old)})\s*=', f"{new} =", text, count=1, flags=re.MULTILINE)
            tfvars_path.write_text(text, encoding="utf-8")
            logger.info("Reconciler: remapped tfvars keys: %s", remap)
            tfvars_keys = (tfvars_keys - set(remap)) | set(remap.values())

    # 4. Dropear keys de tfvars sin variable declarada (silencia warnings).
    drop_keys = sorted(tfvars_keys - declared)
    if drop_keys and tfvars_path.exists():
        text = tfvars_path.read_text(encoding="utf-8", errors="replace")
        for k in drop_keys:
            text = re.sub(rf'^{re.escape(k)}\s*=.*$\n?', "", text, flags=re.MULTILINE)
        tfvars_path.write_text(text, encoding="utf-8")
        logger.info("Reconciler: dropped orphan tfvars keys: %s", drop_keys)

    # 5. Remapear referencias a recursos no declarados (outputs.tf suele usar
    #    labels como vpc_1 que no matchean los declarados en main.tf).
    _RES_DECL_RE = re.compile(r'resource\s+"([^"]+)"\s+"([^"]+)"')
    _RES_REF_RE = re.compile(r'\b(huaweicloud_[a-z_]+)\.([a-z_][a-z0-9_]*)\b')
    res_by_type: dict[str, list[str]] = {}
    for p in tf_files:
        for t, n in _RES_DECL_RE.findall(p.read_text(encoding="utf-8", errors="replace")):
            res_by_type.setdefault(t, []).append(n)
    if res_by_type:
        fixed_any = False
        for p in tf_files:
            if p.name == "variables.tf":
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            def _remap_ref(m: re.Match) -> str:
                t, n = m.group(1), m.group(2)
                names = res_by_type.get(t, [])
                if names and n not in names:
                    return f"{t}.{names[0]}"
                return m.group(0)
            new_text = _RES_REF_RE.sub(_remap_ref, text)
            if new_text != text:
                p.write_text(new_text, encoding="utf-8")
                fixed_any = True
        if fixed_any:
            logger.info("Reconciler: remapped undeclared resource references")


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
        content = match.group(2).strip()

        # Validate filename (mismo criterio que write_files).
        if filename not in TF_ALLOWED_FILES and not filename.lower().endswith(TF_ALLOWED_EXT):
            errors.append(f"Unusual filename: {filename}")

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
    except asyncio.TimeoutError:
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
    elif command == "apply":
        args.extend(["-input=false", "-no-color", "-auto-approve"])
    elif command == "destroy":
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
            returncode=proc.returncode or 1,
            working_dir=str(work_dir),
        )

        logger.info(
            "terraform %s: success=%s rc=%d stdout=%d stderr=%d",
            command, success, result.returncode,
            len(stdout_str), len(stderr_str),
        )
        return result

    except asyncio.TimeoutError:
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


def extract_error_summary(result: TFResult) -> str:
    """Extract a concise error summary from a failed TFResult for the model to fix."""
    output = (result.stdout or "") + (("\n" + result.stderr) if result.stderr else "")
    # Truncate very long outputs but keep the error lines
    if len(output) > 3000:
        lines = output.split("\n")
        # Keep first 20 and last 40 lines (errors are usually at the end)
        if len(lines) > 60:
            kept = lines[:20] + ["... [truncated] ..."] + lines[-40:]
            output = "\n".join(kept)
    return output
