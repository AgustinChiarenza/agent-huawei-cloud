"""Reconciliador determinista de archivos Terraform generados por el modelo.

Extraído de `terraform_executor` (convención del proyecto: archivos < 800
líneas). Lo llama `terraform_executor.write_files` justo después de escribir los
.tf, antes de cualquier comando de terraform.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)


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
_MODULE_SOURCE_RE = re.compile(r'source\s*=\s*"\./modules/([^"]+)"')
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
    # Un root que sólo instancia módulos locales NO tiene resources huaweicloud_*
    # —viven dentro del módulo— pero igual necesita las vars de credenciales: el
    # módulo las declara obligatorias y alguien tiene que pasárselas. Sin este
    # caso, toda generación que resolviera el pedido con un módulo terminaba en
    # "The argument secret_key is required".
    usa_modulo_local = _MODULE_SOURCE_RE.search(all_text) is not None
    if not _HUAWEI_RESOURCE_RE.search(all_text) and not usa_modulo_local:
        return  # ni resources huaweicloud ni módulos locales: nada que garantizar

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
    # Igual que en _ensure_provider_block: un root que sólo instancia módulos
    # locales tampoco tiene resources huaweicloud_*, pero necesita el
    # required_providers igual — si no, terraform init resuelve el provider como
    # hashicorp/huaweicloud, que no existe, y corta antes de validar nada.
    usa_modulo_local = _MODULE_SOURCE_RE.search(all_text) is not None
    if not _HUAWEI_RESOURCE_RE.search(all_text) and not usa_modulo_local:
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


# Variables que el root SIEMPRE tiene (las garantiza _ensure_provider_block) y
# que los módulos del registry declaran como obligatorias. El modelo escribe el
# bloque `module {}` sin pasarlas y terraform corta con "The argument
# secret_key is required": el módulo hereda el provider, no las variables.
_MODULE_HEADER_RE = re.compile(r'module\s+"([^"]+)"\s*\{')
_VAR_CON_DEFAULT_RE = re.compile(
    r'variable\s+"([^"]+)"\s*\{(.*?)\n\}', re.DOTALL
)


def _fin_de_bloque(text: str, apertura: int) -> int:
    """Índice de la llave que cierra el bloque abierto en `apertura`.

    Cuenta llaves salteando las que viven dentro de un string (`tags = { ... }`
    anida de verdad, pero `name = "{raro}"` no abre nada). -1 si no cierra.
    """
    profundidad = 0
    en_string = False
    i = apertura
    while i < len(text):
        c = text[i]
        if en_string:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                en_string = False
        elif c == '"':
            en_string = True
        elif c == "{":
            profundidad += 1
        elif c == "}":
            profundidad -= 1
            if profundidad == 0:
                return i
        i += 1
    return -1


def _vars_obligatorias_del_modulo(work_dir: Path, modulo: str) -> set[str]:
    """Variables sin `default` que declara `modules/<modulo>`."""
    mod_dir = work_dir / "modules" / modulo
    if not mod_dir.is_dir():
        return set()
    obligatorias: set[str] = set()
    for p in mod_dir.glob("*.tf"):
        texto = p.read_text(encoding="utf-8", errors="replace")
        for nombre, cuerpo in _VAR_CON_DEFAULT_RE.findall(texto):
            if not re.search(r"\bdefault\s*=", cuerpo):
                obligatorias.add(nombre)
    return obligatorias


def _propagar_vars_a_modulos(work_dir: Path) -> None:
    """Pasa al bloque `module {}` las variables obligatorias que el root ya tiene.

    Sólo propaga las que el módulo exige Y el root declara: no inventa valores
    para `name` o `image_id`, que los tiene que dar el modelo — si faltan, que
    terraform lo diga, es información correcta.
    """
    raiz = [p for p in work_dir.glob("*.tf")]
    declaradas_root: set[str] = set()
    for p in raiz:
        declaradas_root.update(_VAR_DECL_RE.findall(p.read_text(encoding="utf-8", errors="replace")))

    for p in raiz:
        texto = p.read_text(encoding="utf-8", errors="replace")
        salida = texto
        # De atrás para adelante: insertar no corre los índices de los anteriores.
        for m in reversed(list(_MODULE_HEADER_RE.finditer(texto))):
            apertura = texto.index("{", m.start())
            cierre = _fin_de_bloque(texto, apertura)
            if cierre == -1:
                continue
            cuerpo = texto[apertura + 1:cierre]
            src = _MODULE_SOURCE_RE.search(cuerpo)
            if not src:
                continue  # módulo remoto: no sabemos qué declara
            faltantes = sorted(
                v for v in _vars_obligatorias_del_modulo(work_dir, src.group(1))
                if v in declaradas_root
                and not re.search(rf"^\s*{re.escape(v)}\s*=", cuerpo, re.M)
            )
            if not faltantes:
                continue
            indent = "  "
            inyectado = "".join(f"\n{indent}{v} = var.{v}" for v in faltantes)
            salida = salida[:apertura + 1] + inyectado + salida[apertura + 1:]
            logger.info(
                "Reconciler: module '%s' recibe %s desde el root",
                m.group(1), ", ".join(faltantes),
            )
        if salida != texto:
            p.write_text(salida, encoding="utf-8")


_SUBNET_BLOQUE_RE = re.compile(r'resource\s+"huaweicloud_vpc_subnet"\s+"[^"]+"\s*\{')
_CIDR_RE = re.compile(r'^\s*cidr\s*=\s*"([^"]+)"', re.M)
_GATEWAY_RE = re.compile(r'^\s*gateway_ip\s*=', re.M)


def _gateway_de(cidr: str) -> str | None:
    """Primera IP usable de la red, que es lo que Huawei espera como gateway."""
    import ipaddress

    try:
        red = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None
    hosts = red.hosts()
    try:
        return str(next(hosts))
    except StopIteration:
        return None


def _completar_gateway_de_subnets(work_dir: Path) -> None:
    """Rellena `gateway_ip` en las subnets que no lo declaran.

    El provider lo exige y el modelo lo olvida seguido — los tres modelos que
    probamos fallaron alguna vez por esto. Es derivable del CIDR, así que no hay
    razón para depender de que el modelo se acuerde: la primera IP usable de la
    red es el gateway.
    """
    for p in work_dir.glob("*.tf"):
        texto = p.read_text(encoding="utf-8", errors="replace")
        salida = texto
        for m in reversed(list(_SUBNET_BLOQUE_RE.finditer(texto))):
            apertura = texto.index("{", m.start())
            cierre = _fin_de_bloque(texto, apertura)
            if cierre == -1:
                continue
            cuerpo = texto[apertura + 1:cierre]
            if _GATEWAY_RE.search(cuerpo):
                continue
            cidr = _CIDR_RE.search(cuerpo)
            if not cidr:
                continue
            gw = _gateway_de(cidr.group(1))
            if not gw:
                continue
            salida = salida[:apertura + 1] + f'\n  gateway_ip = "{gw}"' + salida[apertura + 1:]
            logger.info("Reconciler: subnet sin gateway_ip → %s (de %s)", gw, cidr.group(1))
        if salida != texto:
            p.write_text(salida, encoding="utf-8")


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
    # Después de materializar los módulos: ya se puede leer qué exigen.
    _propagar_vars_a_modulos(work_dir)
    _completar_gateway_de_subnets(work_dir)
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
