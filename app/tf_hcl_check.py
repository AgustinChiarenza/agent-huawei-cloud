"""
Chequeo de sintaxis HCL en memoria, antes de tocar Terraform.

`terraform init` parsea la configuración para saber qué providers bajar: con
una llave sin cerrar o un string abierto, init FALLA — y el pipeline cortaba
ahí, sin self-heal (la curación arranca recién en validate). El usuario veía
"init falló" con un diagnóstico de parser y tenía que pedir a mano que lo
arreglen. Los errores más comunes del modelo son exactamente esos: una `}` de
menos al final de un recurso, un string cortado por el límite de tokens.

Esto NO es un parser de HCL. Es un scanner que entiende strings, heredocs y
comentarios lo justo para contar llaves/corchetes/paréntesis y detectar
strings sin cerrar. Lo que no detecta, lo detecta `terraform validate`.
"""
from __future__ import annotations

import re

_ABRE = {"{": "}", "[": "]", "(": ")"}
_CIERRA = {v: k for k, v in _ABRE.items()}
_RE_HEREDOC = re.compile(r"<<-?\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")


def _errores_de(nombre: str, contenido: str) -> list[str]:
    """Diagnósticos con el formato de Terraform (`on main.tf line 12`) para que
    el self-heal sepa qué archivo mostrar."""
    errores: list[str] = []
    pila: list[tuple[str, int]] = []      # (símbolo abierto, línea)
    heredoc: str | None = None
    en_comentario = False                 # dentro de un /* … */ multilínea
    lineas = contenido.split("\n")

    for nro, linea in enumerate(lineas, start=1):
        if heredoc is not None:
            if linea.strip() == heredoc:
                heredoc = None
            continue

        i, n = 0, len(linea)
        if en_comentario:
            fin = linea.find("*/")
            if fin < 0:
                continue
            en_comentario = False
            i = fin + 2
        while i < n:
            c = linea[i]
            # Comentarios: el resto de la línea no cuenta.
            if c == "#" or linea.startswith("//", i):
                break
            if linea.startswith("/*", i):
                fin = linea.find("*/", i + 2)
                if fin < 0:
                    # Sigue en las líneas siguientes: se saltan hasta el cierre.
                    en_comentario = True
                    break
                i = fin + 2
                continue
            if c == '"':
                # String: se salta hasta la comilla de cierre, respetando \" y
                # las interpolaciones ${…} (que pueden traer comillas adentro).
                j, prof = i + 1, 0
                cerrado = False
                while j < n:
                    ch = linea[j]
                    if ch == "\\":
                        j += 2
                        continue
                    if linea.startswith("${", j):
                        prof += 1
                        j += 2
                        continue
                    if prof and ch == "}":
                        prof -= 1
                    elif not prof and ch == '"':
                        cerrado = True
                        break
                    j += 1
                if not cerrado:
                    errores.append(f"on {nombre} line {nro}: string sin cerrar")
                    break
                i = j + 1
                continue
            m = _RE_HEREDOC.match(linea, i)
            if m:
                heredoc = m.group(1)
                break
            if c in _ABRE:
                pila.append((c, nro))
            elif c in _CIERRA:
                if not pila or pila[-1][0] != _CIERRA[c]:
                    esperado = _ABRE[pila[-1][0]] if pila else "nada"
                    errores.append(
                        f"on {nombre} line {nro}: `{c}` inesperado (se esperaba `{esperado}`)"
                    )
                    return errores
                pila.pop()
            i += 1

    if heredoc is not None:
        errores.append(f"on {nombre}: heredoc <<{heredoc} sin cerrar")
    if en_comentario:
        errores.append(f"on {nombre}: comentario /* sin cerrar")
    for simbolo, nro in pila:
        errores.append(f"on {nombre} line {nro}: `{simbolo}` sin cerrar (falta `{_ABRE[simbolo]}`)")
    return errores


def sanity_check(files: dict[str, str]) -> list[str]:
    """Errores de sintaxis obvios en un set de .tf. Lista vacía = nada obvio.

    Sólo mira `.tf` y `.tfvars`; lo demás no lo parsea Terraform.
    """
    errores: list[str] = []
    for nombre in sorted(files):
        if not nombre.lower().endswith((".tf", ".tfvars")):
            continue
        errores.extend(_errores_de(nombre, files[nombre] or ""))
    return errores
