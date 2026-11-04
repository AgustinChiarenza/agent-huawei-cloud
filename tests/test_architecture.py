"""Tests del grafo de arquitectura de la vista "How it works".

El riesgo de un diagrama no es que explote: es que **mienta**. Un cuadrito que
dejó de corresponder a un módulo no rompe nada, no sale en los logs y queda
explicando un sistema que ya no existe. Estos tests son lo que convierte al
diagrama en algo verificable: cada nodo declara el archivo que lo implementa y
acá se chequea que exista, y los conteos se comparan contra la fuente real en
vez de contra un número escrito a mano.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

from app import architecture  # noqa: E402


def test_cada_nodo_apunta_a_un_archivo_que_existe():
    """El `src` de cada nodo es lo que hace al diagrama auditable.

    Si alguien renombra o borra un módulo, el cuadrito queda apuntando al
    vacío y el diagrama explica un sistema que ya no está. Esto es lo único
    que avisa.
    """
    faltan = [(n["id"], n["src"]) for n in architecture._nodes()
              if not (ROOT / n["src"]).exists()]

    assert faltan == [], f"nodos que apuntan a archivos inexistentes: {faltan}"


def test_las_aristas_unen_nodos_que_existen():
    """Una arista a un id mal escrito no se dibuja y desaparece sin aviso: el
    front hace `if (!a || !b) return`, así que el diagrama sale incompleto y
    nadie se entera."""
    ids = {n["id"] for n in architecture._nodes()}
    sueltas = [e for e in architecture.EDGES if e[0] not in ids or e[1] not in ids]

    assert sueltas == [], f"aristas a nodos inexistentes: {sueltas}"


def test_ningun_nodo_queda_desconectado():
    """Un nodo sin ninguna arista es un cuadrito flotando: o le falta la
    conexión, o no debería estar en el diagrama."""
    tocados = {x for e in architecture.EDGES for x in (e[0], e[1])}
    huerfanos = [n["id"] for n in architecture._nodes() if n["id"] not in tocados]

    assert huerfanos == [], f"nodos sin aristas: {huerfanos}"


def test_el_recorrido_guiado_solo_ilumina_nodos_reales():
    """Un paso que apunta a un id inexistente no prende nada: el paso se ve
    vacío y el recorrido parece roto."""
    ids = {n["id"] for n in architecture._nodes()}
    malos = [(i, x) for i, s in enumerate(architecture.STEPS)
             for x in s["ids"] if x not in ids]

    assert malos == [], f"pasos que apuntan a nodos inexistentes: {malos}"


def test_el_recorrido_pasa_por_todos_los_carriles():
    """Si el recorrido se saltea una etapa, la explicación tiene un agujero
    justo donde alguien que no conoce el sistema lo necesita."""
    por_id = {n["id"]: n for n in architecture._nodes()}
    visitados = {por_id[x]["x"] for s in architecture.STEPS for x in s["ids"]}
    carriles = {lane["x"] for lane in architecture.LANES}

    assert carriles - visitados == set(), "hay carriles que el recorrido no visita"


def test_todo_nodo_cae_en_un_carril():
    """El `x` de un nodo tiene que ser el centro de un carril. Un nodo a mano
    alzada queda entre dos columnas y el diagrama pierde la lectura por etapas."""
    carriles = {lane["x"] for lane in architecture.LANES}
    fuera = [(n["id"], n["x"]) for n in architecture._nodes() if n["x"] not in carriles]

    assert fuera == [], f"nodos fuera de carril: {fuera}"


def test_todo_tipo_de_nodo_esta_en_la_leyenda():
    """Un tipo sin entrada en la leyenda se dibuja con el color de fallback y
    queda indistinguible de `human`."""
    legales = {k["id"] for k in architecture.KINDS}
    usados = {n["kind"] for n in architecture._nodes()}

    assert usados - legales == set(), f"tipos sin leyenda: {usados - legales}"


def test_los_nodos_entran_en_el_canvas():
    """El canvas no scrollea en vertical: un nodo por debajo del alto queda
    cortado. El cuadrito mide 184x64 y se dibuja centrado en (x, y), así que el
    centro no puede acercarse al borde más que su media caja."""
    w, h = architecture.CANVAS_W, architecture.CANVAS_H
    fuera = [n["id"] for n in architecture._nodes()
             if not (92 <= n["x"] <= w - 92 and 32 <= n["y"] <= h - 32)]

    assert fuera == [], f"nodos que se salen del canvas: {fuera}"


def test_los_numeros_salen_del_codigo_y_no_de_la_pagina():
    """El punto del endpoint: los conteos se leen de lo que describen.

    Si mañana entran kinds nuevos al cotizador o detectores nuevos, la página
    los cuenta sola. Escritos a mano se vencen al primer cambio.
    """
    from app.insights_detectors import _DETECTORS
    from app.quote_pricing import PRODUCTS

    st = architecture.stats()

    assert st["kinds"] == len(PRODUCTS)
    assert st["detectors"] == len(_DETECTORS)


def test_los_conteos_reales_llegan_al_subtitulo_del_nodo():
    """El número es la prueba de que el diagrama describe ESTE sistema. Va en
    el subtítulo para que se vea sin abrir el detalle."""
    d = architecture.page_data()
    por_id = {n["id"]: n for n in d["nodes"]}

    assert str(d["stats"]["kinds"]) in por_id["quote"]["sub"]
    assert str(d["stats"]["detectors"]) in por_id["detect"]["sub"]
    assert d["stats"]["model"] == por_id["maas"]["sub"]


def test_sin_catalogo_la_pagina_igual_se_arma():
    """Que no haya catálogo es un estado válido: instalación nueva, o el
    volumen sin montar. Un 500 acá dejaría toda la vista en blanco por un
    número de adorno, así que el contador falla blando."""
    c = architecture._catalog_counts(Path("/no/existe/catalogo.db"))

    assert c == {"prices": 0, "flavors": 0, "specs": 0, "regions": 0}


def test_el_payload_trae_todo_lo_que_el_front_espera():
    """El front hace destructuring de estas claves. Una que falte lo rompe con
    un TypeError en el render, no con un error de red legible."""
    d = architecture.page_data()

    assert set(d) == {"canvas", "lanes", "kinds", "nodes", "edges", "steps", "stats"}
    assert set(d["canvas"]) == {"w", "h"}
    assert all(set(n) >= {"id", "x", "y", "kind", "icon", "label", "sub", "what", "how", "src"}
               for n in d["nodes"])
    assert all(len(e) == 3 for e in d["edges"])


def test_las_aristas_usan_solo_los_trazos_que_el_css_define():
    """Un tipo de arista sin estilo sale con el trazo de fallback y sin su
    marcador de punta: la flecha desaparece."""
    legales = {"data", "main", "tool", "loop", "feedback"}
    usados = {e[2] for e in architecture.EDGES}

    assert usados <= legales, f"tipos de arista sin CSS: {usados - legales}"


def test_el_rojo_de_marca_no_se_usa_como_categoria():
    """Regla del design system: `--brand-primary` sólo en CTA primario y estado
    crítico. `--cat-1` **es** el rojo, así que pintar un tipo de nodo con él
    haría leer el diagrama como una alarma. El único rojo permitido en esta
    hoja es el del botón del recorrido.
    """
    import re

    css = (ROOT / "frontend/styles/architecture.css").read_text()
    # Sin los comentarios: el contrato pide documentar cada decisión cromática,
    # así que nombrar `--cat-1` para explicar por qué NO se usa es correcto.
    # Lo que no puede aparecer es un uso real.
    codigo = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    tipos = [ln for ln in codigo.splitlines() if ln.strip().startswith(".k-")]

    assert not any("--cat-1" in ln for ln in tipos), "un tipo de nodo usa el rojo de marca"
    assert "--cat-1" not in codigo, "architecture.css usa --cat-1 fuera de un comentario"


def test_el_movimiento_se_puede_apagar():
    """`prefers-reduced-motion` es parte del contrato. El JS no crea las
    partículas y el CSS las esconde: hacen falta las dos, porque el media query
    no alcanza si el nodo ya está en el DOM animándose."""
    css = (ROOT / "frontend/styles/architecture.css").read_text()
    js = (ROOT / "frontend/js/architecture.js").read_text()

    assert "prefers-reduced-motion" in css
    assert "prefers-reduced-motion" in js
