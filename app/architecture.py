"""Grafo de la arquitectura para la vista "How it works".

El diagrama es una explicación, así que el riesgo no es que se caiga: es que
**mienta**. Un diagrama dibujado a mano queda desactualizado al primer refactor
y nadie se entera, porque no hay test que falle cuando un cuadrito deja de
corresponder a un módulo.

Por eso los números no se escriben acá: se leen del código que describen
(`len(PRODUCTS)`, `len(_DETECTORS)`, el conteo de filas del catálogo). Si mañana
entran 10 kinds nuevos al cotizador, la página los cuenta sola. Y `test_architecture`
chequea que cada nodo apunte a algo que existe de verdad.

El texto de los nodos va en inglés porque es UI. Los comentarios, en español.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Geometría del canvas. El front posiciona los nodos en estas coordenadas y
# dibuja las aristas en un SVG con el mismo viewBox, así que los dos números
# tienen que coincidir con el CSS (`--arch-w` / `--arch-h`).
CANVAS_W = 1320
CANVAS_H = 780

# Carriles: una columna por etapa. El `x` de cada nodo cae en el centro de su
# carril — el front rotula la columna arriba.
LANES: list[dict[str, Any]] = [
    {"x": 110, "name": "Huawei Cloud"},
    {"x": 330, "name": "Ingest & storage"},
    {"x": 550, "name": "Agent"},
    {"x": 770, "name": "Engines"},
    {"x": 990, "name": "Control"},
    {"x": 1210, "name": "Output"},
]

# Tipos de nodo. El color sale de `--cat-*`, nunca de `--brand-primary`: el rojo
# está reservado para CTA y estado crítico, y una serie de 7 categorías pintada
# de rojo haría ver todo el diagrama como una alarma.
# `human` y `out` no toman hue propio a propósito — se distinguen por forma y
# por borde, que es lo que hace que el diagrama siga leyéndose en deuteranopía.
KINDS: list[dict[str, str]] = [
    {"id": "cloud", "label": "Huawei API"},
    {"id": "store", "label": "Storage"},
    {"id": "code", "label": "Deterministic code"},
    {"id": "llm", "label": "LLM agent"},
    {"id": "tool", "label": "Tool harness"},
    {"id": "human", "label": "Person"},
    {"id": "out", "label": "Output"},
]


def _nodes() -> list[dict[str, Any]]:
    """Los nodos, con el módulo real que implementa cada uno en `src`.

    `src` no es decorativo: es lo que hace verificable al diagrama. El test
    recorre esta lista y falla si un nodo apunta a un archivo que no existe.
    """
    return [
        # ── Carril 1: lo que está afuera, en la cuenta de Huawei ──────────
        {"id": "bss", "x": 110, "y": 108, "kind": "cloud", "icon": "receipt",
         "label": "BSS", "sub": "billing & rating", "src": "app/obs_billing.py",
         "what": "What Huawei actually charged, per service and per resource, "
                 "plus the on-demand rating API the quote engine prices against.",
         "how": "The console shows the billed amount, not the list price, so the "
                "field that matters is `amount`. ECS bills at ~96% of list; the "
                "discount is not uniform across services (EVS lands near 22%)."},
        {"id": "ces", "x": 110, "y": 213, "kind": "cloud", "icon": "pulse",
         "label": "CloudEye", "sub": "CES metrics", "src": "app/obs_client.py",
         "what": "Live CPU, memory, disk and network metrics for every resource "
                 "in the account.",
         "how": "Fanned out per region and per resource. A region that stops "
                "answering is skipped for 60s instead of blocking the whole call."},
        {"id": "rms", "x": 110, "y": 318, "kind": "cloud", "icon": "layers",
         "label": "RMS", "sub": "live inventory", "src": "app/observability_service.py",
         "what": "The real inventory: every ECS, EVS, RDS, ELB, security group "
                 "and VPC the account holds, across regions.",
         "how": "Read-only. This is the snapshot the detectors and the agent "
                "both read, so neither invents a resource that is not there."},
        {"id": "calc", "x": 110, "y": 423, "kind": "cloud", "icon": "calc",
         "label": "Public calculator", "sub": "portal-intl, no auth", "src": "app/scrape_calculator.py",
         "what": "Huawei's own public pricing calculator — the list price for "
                 "services the account has never used, so BSS cannot rate them.",
         "how": "Only services billed by duration are taken. The rest price per "
                "MB, per request or per day, and running them through an hourly "
                "formula would produce an invented total."},
        {"id": "maas", "x": 110, "y": 528, "kind": "llm", "icon": "brain",
         "label": "MaaS", "sub": "ModelArts", "src": "app/maas_client.py",
         "what": "The model behind the chat, the tool calls and the drafted alerts.",
         "how": "OpenAI-compatible endpoint. Tool calling is what keeps answers "
                "grounded: the loop re-prompts when the model answers a pricing "
                "question without calling a tool."},
        {"id": "registry", "x": 110, "y": 633, "kind": "cloud", "icon": "cube",
         "label": "Terraform Registry", "sub": "schemas and modules", "src": "app/tf_modules.py",
         "what": "Provider schemas and module sources for the generated code.",
         "how": "Reached through the Terraform MCP server, so the agent asks for "
                "a schema instead of guessing an argument name."},

        # ── Carril 2: lo que se guarda para no volver a pedirlo ───────────
        {"id": "obsclient", "x": 330, "y": 158, "kind": "code", "icon": "shuffle",
         "label": "Metric fan-out", "sub": "cached per region", "src": "app/obs_client.py",
         "what": "Collects CES and RMS across regions in parallel and normalizes "
                 "the shapes the SDK returns.",
         "how": "Eight threads, a per-region circuit breaker and a short cache. "
                "A dead region costs its timeout once, not on every resource."},
        {"id": "catalog", "x": 330, "y": 318, "kind": "store", "icon": "db",
         "label": "BSS catalog", "sub": "SQLite", "src": "app/bss_catalog.py",
         "what": "Every spec, price and flavor already seen, so a quote still "
                 "works when BSS is unreachable or the account lacks permission.",
         "how": "Matched by `resource_spec` only — which is why a wrong "
                "resource_type is invisible offline and fatal live. Specs BSS "
                "refuses to rate at all are kept as known prices with the "
                "conversion written down."},
        {"id": "scraper", "x": 330, "y": 478, "kind": "code", "icon": "download",
         "label": "Calculator scraper", "sub": "ratio-checked", "src": "app/scrape_calculator.py",
         "what": "Loads list prices for services the account has never used.",
         "how": "Every on-demand price is cross-checked against the same spec's "
                "monthly plan. Legitimate pay-per-use lands near 1.52x the "
                "prepaid month; a per-day price gives 24x and is rejected."},
        {"id": "pg", "x": 330, "y": 638, "kind": "store", "icon": "db",
         "label": "Postgres", "sub": "the writable store", "src": "app/models.py",
         "what": "Users, conversations, saved quotes, findings, audit log and "
                 "the Terraform run history.",
         "how": "The only writable store in the system. Everything else is "
                 "either read-only or a cache that can be rebuilt."},

        # ── Carril 3: el agente ───────────────────────────────────────────
        {"id": "chat", "x": 550, "y": 128, "kind": "llm", "icon": "chat",
         "label": "Chat", "sub": "streamed", "src": "app/chat_service.py",
         "what": "Where a request arrives in plain language and the answer "
                 "streams back.",
         "how": "History is compacted when it grows past the window, so a long "
                "conversation degrades in detail rather than failing."},
        {"id": "loop", "x": 550, "y": 268, "kind": "llm", "icon": "refresh",
         "label": "Agent loop", "sub": "tool calls, bounded", "src": "app/agent/loop.py",
         "what": "Runs the model, executes the tools it asks for, feeds results "
                 "back and stops when there is an answer.",
         "how": "Bounded steps, truncated tool output, and two guards that are "
                "there because the model failed them: invented URLs get stripped, "
                "and an answer asserting a number without a tool call is flagged."},
        {"id": "tools", "x": 550, "y": 408, "kind": "tool", "icon": "wrench",
         "label": "Tool harness", "sub": "local tools", "src": "app/agent/local_tools.py",
         "what": "The catalog the model can call: quote a bill, quote an "
                 "instance, read billing history, inspect the account, build a "
                 "landing zone.",
         "how": "Each tool validates its own arguments and returns JSON. The "
                 "model never touches the database or the cloud account directly."},
        {"id": "mcp", "x": 550, "y": 548, "kind": "tool", "icon": "plug",
         "label": "MCP servers", "sub": "registry and ops", "src": "app/mcp_client.py",
         "what": "Two separate servers: Terraform registry lookups, and "
                 "read-only queries against the live account and BSS.",
         "how": "Read-only by allowlist, not by convention. Mutating the account "
                "only ever happens through a Terraform plan a person approved."},

        # ── Carril 4: los motores deterministas ───────────────────────────
        {"id": "quote", "x": 770, "y": 128, "kind": "code", "icon": "calc",
         "label": "Quote engine", "sub": "", "src": "app/quote_pricing.py",
         "what": "Turns a bill or a described deployment into a priced package: "
                 "BSS first, catalog as fallback, never a made-up number.",
         "how": "A line that cannot be priced comes back marked, not guessed. "
                "When BSS rejects one spec the batch re-rates line by line, so "
                "one bad code costs a line instead of the whole quote."},
        {"id": "resolver", "x": 770, "y": 268, "kind": "code", "icon": "sliders",
         "label": "Flavor resolver", "sub": "", "src": "app/flavor_resolver.py",
         "what": "Picks the Huawei flavor that matches requested vCPU and RAM, "
                 "and the storage spec per database engine.",
         "how": "Flexus x0 by default, never burstable. Flavor price is not "
                "linear in vCPU and RAM — 5 of 14 families cannot be split into "
                "per-vCPU and per-GB rates, so the resolver looks the spec up "
                "instead of computing it."},
        {"id": "tf", "x": 770, "y": 408, "kind": "code", "icon": "cube",
         "label": "Terraform engine", "sub": "init, validate, plan", "src": "app/terraform_executor.py",
         "what": "Writes the .tf files, runs the pipeline and re-reads its own "
                 "errors to fix what it generated.",
         "how": "Credentials are injected through the environment. They are "
                "never written into the generated code and never persisted to "
                "disk, so a committed .tf file cannot leak the account."},
        {"id": "detect", "x": 770, "y": 548, "kind": "code", "icon": "radar",
         "label": "Detectors", "sub": "", "src": "app/insights_detectors.py",
         "what": "Pure functions over the account snapshot: idle instances, "
                 "stopped-but-billing, CPU spikes, open security groups, cost "
                 "anomalies, full disks.",
         "how": "No model involved in deciding whether something is wrong — only "
                "in writing it up. Findings are deduped by fingerprint over 24h, "
                "so the same problem does not alert twice a day."},
        {"id": "exporter", "x": 770, "y": 688, "kind": "code", "icon": "pulse",
         "label": "Metrics exporter", "sub": "CES to Prometheus", "src": "app/obs_prometheus.py",
         "what": "Re-publishes the account's CES metrics in Prometheus format so "
                 "they can be graphed and alerted on next to the app's own.",
         "how": "Authenticated — it returns the account inventory, so it cannot "
                "be public. Cached, because a scrape triggers a full fan-out."},

        # ── Carril 5: lo que impide que un error llegue a la cuenta ───────
        {"id": "guard", "x": 990, "y": 198, "kind": "code", "icon": "shield",
         "label": "Guardrails", "sub": "policy & drift", "src": "app/tf_guardrails.py",
         "what": "Blocks a plan that destroys a resource, drifts from state or "
                 "breaks a policy, before a person is ever asked to approve it.",
         "how": "Runs on the plan output, not on the generated code: what gets "
                "checked is what Terraform actually intends to do."},
        {"id": "creds", "x": 990, "y": 338, "kind": "code", "icon": "key",
         "label": "Credential store", "sub": "per session", "src": "app/credential_store.py",
         "what": "Holds the account keys for the length of a session and injects "
                 "them into the calls that need them.",
         "how": "Scoped per session rather than per process, which is why a "
                "script run outside the app cannot price against live BSS even "
                "on the same machine."},
        {"id": "human", "x": 990, "y": 478, "kind": "human", "icon": "user",
         "label": "Approval", "sub": "never automatic", "src": "app/agent/permissions.py",
         "what": "A person reads the plan and approves or rejects it. Nothing "
                 "mutates the account without this step.",
         "how": "The gate is in the backend, not the UI: an agent that decided "
                "to skip the confirmation still cannot apply."},

        # ── Carril 6: lo que sale ─────────────────────────────────────────
        {"id": "apply", "x": 1210, "y": 198, "kind": "out", "icon": "check",
         "label": "Terraform apply", "sub": "the only writer", "src": "app/terraform_executor.py",
         "what": "The single path that changes the cloud account.",
         "how": "State is kept server-side and reconciled against what the "
                "account really has, so the next plan starts from reality."},
        {"id": "excel", "x": 1210, "y": 338, "kind": "out", "icon": "sheet",
         "label": "Quote export", "sub": "Excel", "src": "app/quote_export.py",
         "what": "The priced package as a spreadsheet, with the source of every "
                 "line and what could not be priced.",
         "how": "Unpriced lines ship as unpriced. A quote that silently drops "
                 "them reads cheaper than the deployment is."},
        {"id": "alerts", "x": 1210, "y": 478, "kind": "out", "icon": "bell",
         "label": "Alerts & report", "sub": "proactive", "src": "app/insights_report.py",
         "what": "Findings surface in the topbar while you work, and once a day "
                 "they are collected into a FinOps and reliability report.",
         "how": "The loop runs on its own schedule, so the first time you hear "
                "about a stopped instance that is still billing is not when you "
                "think to ask."},
        {"id": "dash", "x": 1210, "y": 618, "kind": "out", "icon": "chart",
         "label": "Dashboards", "sub": "behind this login", "src": "app/grafana_proxy.py",
         "what": "Account metrics and the app's own, in the same place.",
         "how": "Grafana is proxied through the app so the dashboards sit behind "
                "the same login as everything else."},
    ]


# Aristas: (desde, hasta, tipo). El tipo define el trazo —`data` punteado,
# `main` sólido, `tool` para las llamadas a herramientas, `feedback` para los
# lazos que corren sin que nadie los pida.
EDGES: list[tuple[str, str, str]] = [
    # Las fuentes alimentan la capa de ingesta.
    ("bss", "obsclient", "data"), ("ces", "obsclient", "data"), ("rms", "obsclient", "data"),
    ("bss", "catalog", "data"), ("calc", "scraper", "data"), ("scraper", "catalog", "main"),
    ("registry", "mcp", "data"), ("maas", "chat", "data"), ("maas", "loop", "data"),
    # La ingesta alimenta al agente y a los motores.
    ("obsclient", "mcp", "main"), ("obsclient", "detect", "main"),
    ("catalog", "quote", "main"), ("catalog", "resolver", "main"),
    ("pg", "chat", "data"),
    # El agente: chat → loop → herramientas.
    ("chat", "loop", "main"), ("loop", "tools", "tool"), ("loop", "mcp", "tool"),
    ("tools", "loop", "loop"),
    # Las herramientas llaman a los motores.
    ("tools", "quote", "main"), ("tools", "tf", "main"), ("quote", "resolver", "main"),
    ("resolver", "quote", "loop"),
    # Control: nada muta la cuenta sin pasar por acá.
    ("tf", "guard", "main"), ("guard", "human", "main"), ("creds", "tf", "data"),
    ("creds", "obsclient", "data"), ("guard", "tf", "loop"),
    # Salidas.
    ("human", "apply", "main"), ("quote", "excel", "main"), ("detect", "alerts", "main"),
    ("exporter", "dash", "main"), ("obsclient", "exporter", "main"),
    # Lazos que corren solos.
    ("apply", "rms", "feedback"), ("alerts", "chat", "feedback"),
    ("detect", "pg", "feedback"), ("quote", "pg", "feedback"),
]

# Recorrido guiado: qué se ilumina en cada paso y qué se cuenta. Es la versión
# "dame la clase" del diagrama — el orden importa más que la completitud.
STEPS: list[dict[str, Any]] = [
    {"ids": ["bss", "ces", "rms", "calc", "registry"],
     "title": "Everything starts in the real account",
     "text": "Billing, metrics and inventory come from Huawei's own APIs, read-only. "
             "The public calculator fills the gap for services this account has "
             "never used, so there is nothing to rate them against."},
    {"ids": ["obsclient", "catalog", "scraper", "pg"],
     "title": "Cache what is expensive, never invent it",
     "text": "The catalog exists so a quote still works when BSS is unreachable. "
             "It is a cache of answers the account already got — not a guess. "
             "A spec nobody has priced yet comes back unpriced."},
    {"ids": ["chat", "loop", "maas"],
     "title": "The model decides what to ask, not what is true",
     "text": "The loop runs the model, executes the tools it requests and feeds "
             "the results back. If an answer asserts a price without having "
             "called a tool, the loop catches it and asks again."},
    {"ids": ["tools", "mcp"],
     "title": "The agent asks; the harness executes",
     "text": "The model has no database handle and no cloud credentials. It calls "
             "a tool, the harness runs the query and returns JSON. The MCP "
             "servers are read-only by allowlist."},
    {"ids": ["quote", "resolver", "catalog"],
     "title": "Pricing is deterministic code, not a model",
     "text": "BSS first, catalog second, and a line that cannot be priced is "
             "marked as such. No step of the quote path asks the model for a "
             "number — a plausible invented price is worse than a visible gap."},
    {"ids": ["tf", "guard", "human"],
     "title": "Nothing reaches the account without a person",
     "text": "Generated code runs init, validate and plan. Guardrails read the "
             "plan — not the code — and block destroys, drift and policy breaks. "
             "Then a person approves. The gate is in the backend, so an agent "
             "cannot skip it."},
    {"ids": ["detect", "alerts", "exporter", "dash"],
     "title": "It looks even when nobody asked",
     "text": "Detectors run on a schedule over the account snapshot. They are "
             "pure functions: the model writes the alert up, it does not decide "
             "whether something is wrong. Findings are deduped over 24h."},
    {"ids": ["apply", "excel", "alerts", "dash"],
     "title": "Four things come out",
     "text": "Infrastructure that was approved before it existed, a quote with "
             "its sources, alerts that arrive on their own, and dashboards behind "
             "the same login as the rest."},
]


def _catalog_counts(db_path: str | Path) -> dict[str, int]:
    """Filas y regiones del catálogo. Si no se puede leer, devuelve ceros.

    Falla blando a propósito: que no haya catálogo es un estado válido (una
    instalación nueva), y la página tiene que poder explicarse igual. Un 500 acá
    dejaría la vista entera en blanco por un número de adorno.
    """
    vacio = {"prices": 0, "flavors": 0, "specs": 0, "regions": 0}
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as c:
            out = dict(vacio)
            for tabla in ("prices", "flavors", "specs"):
                out[tabla] = c.execute(f"select count(*) from {tabla}").fetchone()[0]  # noqa: S608 — nombre de tabla literal, no viene de afuera
            out["regions"] = c.execute(
                "select count(distinct region) from prices").fetchone()[0]
            return out
    except Exception as e:  # noqa: BLE001
        logger.info("architecture: catálogo no legible (%s)", e)
        return vacio


def stats() -> dict[str, Any]:
    """Los números que se muestran, leídos de lo que describen."""
    from .bss_catalog import _DEFAULT_DB
    from .insights_detectors import _DETECTORS
    from .quote_pricing import PRODUCTS
    from .seed import DEFAULT_MODEL

    cat = _catalog_counts(_DEFAULT_DB)
    return {
        "kinds": len(PRODUCTS),
        "detectors": len(_DETECTORS),
        "prices": cat["prices"],
        "flavors": cat["flavors"],
        "regions": cat["regions"],
        "model": DEFAULT_MODEL,
    }


def _con_numeros(nodes: list[dict[str, Any]], st: dict[str, Any]) -> list[dict[str, Any]]:
    """Mete los conteos reales en el subtítulo de los nodos que los tienen.

    Van en `sub` y no en el texto largo para que se vean sin abrir el detalle:
    el número es la prueba de que el diagrama describe este sistema y no uno
    parecido.
    """
    subs = {
        "catalog": f"{st['prices']:,} prices offline",
        "quote": f"{st['kinds']} billable kinds",
        "resolver": f"{st['flavors']:,} flavors",
        "detect": f"{st['detectors']} detectors",
        "maas": st["model"],
    }
    for n in nodes:
        if n["id"] in subs:
            n["sub"] = subs[n["id"]]
    return nodes


def page_data() -> dict[str, Any]:
    """Todo lo que la vista necesita, en una sola respuesta."""
    st = stats()
    return {
        "canvas": {"w": CANVAS_W, "h": CANVAS_H},
        "lanes": LANES,
        "kinds": KINDS,
        "nodes": _con_numeros(_nodes(), st),
        "edges": [list(e) for e in EDGES],
        "steps": STEPS,
        "stats": st,
    }
