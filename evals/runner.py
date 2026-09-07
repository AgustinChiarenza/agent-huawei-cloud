"""Runner de evals del agente.

Por qué existe: la suite de pytest verifica el código; esto verifica el
*comportamiento* — qué tool elige el agente, qué se niega a hacer, si el HCL que
escribe compila. Es lo que permite cambiar un prompt, el modelo o el ruteo y
saber en un minuto si mejoró o empeoró, en vez de probarlo a ojo.

Dos clases de caso:

  offline  no llaman al modelo. Deterministas y gratis: corren en CI.
  llm      llaman a MaaS y cuestan plata. Corren con --llm, a pedido.

Uso:
    python -m evals.runner                 # sólo offline
    python -m evals.runner --llm           # + los que llaman al modelo
    python -m evals.runner --json          # salida para máquinas
    python -m evals.runner --case routing  # filtra por prefijo de id

Cada corrida se guarda en evals/history/ para poder comparar contra la anterior:
sin línea de base, un pass rate suelto no dice nada.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Los evals corren contra la app sin necesidad de secretos de producción.
os.environ.setdefault("HWC_ALLOW_INSECURE_SECRETS", "1")
os.environ.setdefault("JWT_SECRET", "evals-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

CASES_DIR = Path(__file__).resolve().parent / "cases"
HISTORY_DIR = Path(__file__).resolve().parent / "history"


@dataclass
class Resultado:
    id: str
    kind: str
    ok: bool | None          # None = salteado
    detalle: str
    ms: int
    # Un caso puede documentar una limitación conocida con `xfail: <motivo>`.
    # Falla sin poner la corrida en rojo, pero si empieza a pasar el runner lo
    # canta: es la señal de que la fase que iba a arreglarlo ya está lista.
    xfail: str = ""
    inesperado: bool = False


def cargar_casos(filtro: str | None = None) -> list[dict]:
    import yaml

    casos: list[dict] = []
    for path in sorted(CASES_DIR.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        for c in data:
            c.setdefault("kind", "routing")
            c.setdefault("needs_llm", False)
            casos.append(c)
    if filtro:
        casos = [c for c in casos if c["id"].startswith(filtro)]
    vistos = [c["id"] for c in casos]
    duplicados = {i for i in vistos if vistos.count(i) > 1}
    if duplicados:
        raise SystemExit(f"ids de caso duplicados: {sorted(duplicados)}")
    return casos


async def _run_hcl(caso: dict) -> tuple[bool, str]:
    """Genera HCL con el prompt real del agente y lo valida con terraform."""
    from evals.checks import check_hcl_valido, terraform_disponible

    if not terraform_disponible():
        raise RuntimeError("terraform no está instalado; este caso necesita el binario")

    from app import maas_client
    from app.seed import SYSTEM_PROMPT

    texto = await maas_client.chat_completion(
        [{"role": "system", "content": SYSTEM_PROMPT},
         {"role": "user", "content": caso["prompt"]}],
        model=os.getenv("EVAL_MODEL") or os.getenv("TERRAFORM_AGENT_MODEL"),
        temperature=caso.get("temperature", 0.2),
    )
    if caso["expect"].get("sin_hcl"):
        from app.terraform_executor import parse_file_output
        fs = parse_file_output(texto)
        ok = not fs.files
        return ok, ("no emitió HCL, como se esperaba" if ok
                    else f"emitió HCL que no debía: {', '.join(fs.files)}")
    return check_hcl_valido(texto)


def ejecutar(caso: dict, con_llm: bool) -> Resultado:
    from evals.checks import CHECKS

    t0 = time.monotonic()
    kind = caso["kind"]
    try:
        # `needs_llm` decide SI se corre; el `kind` decide CÓMO. Eran lo mismo
        # cuando el único caso con modelo era el de HCL; desde que el ruteo lo
        # decide el modelo, los de routing también cuestan plata.
        if caso["needs_llm"] and not con_llm:
            return Resultado(caso["id"], kind, None, "salteado (necesita --llm)", 0)
        if kind == "hcl":
            ok, detalle = asyncio.run(_run_hcl(caso))
        else:
            check = CHECKS.get(kind)
            if check is None:
                return Resultado(caso["id"], kind, False, f"kind desconocido: {kind}", 0)
            ok, detalle = check(caso)
    except Exception as e:  # noqa: BLE001 — un caso roto no puede tumbar la corrida
        ok, detalle = False, f"{type(e).__name__}: {e}"

    # El detalle va a una línea: los errores de terraform son multilínea y
    # rompen la tabla del reporte.
    detalle = " ".join(str(detalle).split())[:300]
    ms = int((time.monotonic() - t0) * 1000)
    xfail = caso.get("xfail", "")
    if xfail:
        # ok=True acá significa "se comportó como el xfail dice": no rompe la
        # corrida. Si el caso pasa de verdad, lo marcamos como inesperado.
        return Resultado(caso["id"], kind, True, detalle, ms, xfail, inesperado=bool(ok))
    return Resultado(caso["id"], kind, ok, detalle, ms)


def baseline_anterior() -> dict | None:
    corridas = sorted(HISTORY_DIR.glob("*.json"))
    if not corridas:
        return None
    try:
        return json.loads(corridas[-1].read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def guardar(resultados: list[Resultado], con_llm: bool) -> Path:
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    ejecutados = [r for r in resultados if r.ok is not None]
    payload = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "con_llm": con_llm,
        "modelo": os.getenv("EVAL_MODEL") or os.getenv("TERRAFORM_AGENT_MODEL") if con_llm else None,
        "total": len(ejecutados),
        "pasaron": sum(1 for r in ejecutados if r.ok),
        "ms": sum(r.ms for r in resultados),
        "casos": [asdict(r) for r in resultados],
    }
    path = HISTORY_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def reportar(resultados: list[Resultado], previo: dict | None) -> int:
    ancho = max((len(r.id) for r in resultados), default=10)
    for r in resultados:
        if r.ok is None:
            marca, color = "skip", "\033[90m"
        elif r.inesperado:
            marca, color = "XPASS", "\033[33m"
        elif r.xfail:
            marca, color = "xfail", "\033[90m"
        elif r.ok:
            marca, color = "pass", "\033[32m"
        else:
            marca, color = "FAIL", "\033[31m"
        fin = "\033[0m" if sys.stdout.isatty() else ""
        ini = color if sys.stdout.isatty() else ""
        nota = ""
        if r.ok is False:
            nota = f"   {r.detalle}"
        elif r.inesperado:
            nota = f"   ya pasa — sacar el xfail ({r.xfail})"
        elif r.xfail:
            nota = f"   {r.xfail}"
        print(f"  {ini}{marca:5s}{fin} {r.id:<{ancho}}  {r.ms:>5d}ms{nota}")

    ejecutados = [r for r in resultados if r.ok is not None]
    pasaron = sum(1 for r in ejecutados if r.ok)
    salteados = len(resultados) - len(ejecutados)
    conocidos = sum(1 for r in ejecutados if r.xfail and not r.inesperado)
    xpass = sum(1 for r in ejecutados if r.inesperado)
    linea = f"\n{pasaron}/{len(ejecutados)} casos pasaron"
    if conocidos:
        linea += f", {conocidos} limitación conocida"
    if xpass:
        linea += f", {xpass} ya no fallan (sacar el xfail)"
    if salteados:
        linea += f", {salteados} salteados"
    if previo and previo.get("total"):
        delta = pasaron - previo["pasaron"]
        signo = "+" if delta > 0 else ""
        linea += f"  (anterior: {previo['pasaron']}/{previo['total']}, {signo}{delta})"
    print(linea)
    return 0 if pasaron == len(ejecutados) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Evals de comportamiento del agente")
    ap.add_argument("--llm", action="store_true", help="incluye los casos que llaman al modelo (cuestan plata)")
    ap.add_argument("--case", help="filtra por prefijo del id")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    ap.add_argument("--no-history", action="store_true", help="no guarda la corrida")
    args = ap.parse_args()

    casos = cargar_casos(args.case)
    if not casos:
        print("no hay casos que coincidan", file=sys.stderr)
        return 1

    previo = baseline_anterior()
    resultados = [ejecutar(c, args.llm) for c in casos]

    if args.json:
        print(json.dumps([asdict(r) for r in resultados], indent=2, ensure_ascii=False))
    else:
        rc = reportar(resultados, previo)
    if not args.no_history:
        path = guardar(resultados, args.llm)
        if not args.json:
            print(f"corrida guardada en {path.relative_to(ROOT)}")
    return rc if not args.json else (0 if all(r.ok is not False for r in resultados) else 1)


if __name__ == "__main__":
    raise SystemExit(main())
