---
name: design-system
description: Contrato del design system de Huawei IaC Studio (consola editorial técnica). Fuente #1 de precedencia — gana sobre cualquier otra fuente.
metadata:
  type: reference
---

# Design System — Huawei IaC Studio

> **CONTRATO.** Esta es la fuente #1 de precedencia. Si cualquier otra fuente
> (frontend-design, ui-ux-pro-max, un prompt, una librería) la contradice, gana
> esta. Si hay duda, parar y preguntar.

## Dirección

Consola industrial dark → **consola editorial técnica**. Referencias: Vercel
dashboard, Linear, Railway, Grafana-dark con carácter. La dirección ya está
decidida; el trabajo es elevarla, no reemplazarla. No es landing page: no hay
hero, social proof ni CTA above the fold.

## 1. Paleta

Todo color de superficie, texto y dato se define en **oklch()**. El rojo de
marca es el único valor que se hereda del brand y se trata como señal, no como
campo.

### 1.1 Marca — regla del rojo (CRÍTICA)

`--brand-primary` se usa **SOLO** en:

- (a) CTA primario (botón de acción principal de la vista),
- (b) estado crítico o de error,
- (c) **máximo un** acento de marca por pantalla.

Ningún otro uso. KPIs, celdas numéricas, series de chart, labels, `<strong>`,
bordes decorativos y fondos de chip **no** usan rojo. El rojo que sobra se
reemplaza por `--data-*` (datos) o `--cat-*` (categorías) según corresponda.

```css
--brand-primary: oklch(0.58 0.24 27);   /* Huawei red, dark */
/* hover/active/subtle/border se DERIVAN con color-mix(), no como tokens nuevos */
--brand-primary-hover:  color-mix(in oklch, var(--brand-primary) 88%, white 12%);
--brand-primary-active: color-mix(in oklch, var(--brand-primary) 90%, black 10%);
--brand-primary-subtle: color-mix(in oklch, var(--brand-primary) 14%, transparent);
--brand-primary-border: color-mix(in oklch, var(--brand-primary) 40%, transparent);
```

### 1.2 Categórica para charts — `--cat-1..6`

Series perceptualmente equivalentes, **deuteranopía-safe**. L y C fijos, hue en
pasos parejos sobre un arco que evita la colisión rojo-verde:

```css
/* L=0.62  C=0.16  (dark). Huesos: 250, 205, 165, 95, 55, 15 */
--cat-1: oklch(0.62 0.16 250);  /* azul   */
--cat-2: oklch(0.62 0.16 205);  /* cian   */
--cat-3: oklch(0.62 0.16 165);  /* teal   */
--cat-4: oklch(0.62 0.16  95);  /* lima→amarillo en deuteranopía */
--cat-5: oklch(0.62 0.16  55);  /* ámbar  */
--cat-6: oklch(0.62 0.16  15);  /* rojo-naranja (no es brand; es serie) */
```

**Aceptación:** el `styleguide.html` renderiza las 6 + una vista simulada
deuteranopía; pares adyacentes deben distinguirse. Si un par colisiona, ajustar
L de uno de los dos ±0.08 y documentar la excepción en el comentario.

### 1.3 Semántica de datos

```css
--data-positive: oklch(0.70 0.13 165);  /* teal — bajas, salud, OK      */
--data-neutral:  oklch(0.72 0.02 250);  /* gris-azul — valor común      */
--data-warning:  oklch(0.75 0.15  85);  /* amarillo — atención          */
--data-negative: oklch(0.62 0.20  25);  /* rojo-naranja — sólo valores negativos */
```

`--data-negative` **no** es el rojo de marca. Es para indicar un valor
negativo (costo negativo, delta abajo). El rojo de marca es para CTA/crítico.

### 1.4 Estados semánticos (UI)

`--semantic-error`, `--semantic-success`, `--semantic-warning`, `--semantic-info`
con sus `-bg` derivados vía `color-mix`. La severity crítica de alertas usa
`--semantic-error`, no un literal ni `--brand-primary`.

## 2. Elevación

Resuelta con **superficie + borde**, no con sombra. En dark la sombra casi no
lee; es secundaria.

```css
--surface-1: var(--surface-sunken);   /* app bg / wells   */
--surface-2: var(--surface);          /* panels / sidebar */
--surface-3: var(--surface-alt);      /* cards raised    */

--border-1: oklch(0.28 0.005 250);   /* hairline decorativo (no funcional) */
--border-2: oklch(0.50 0.006 250);   /* cards / inputs — 3:1 sobre surface */
--border-3: oklch(0.55 0.007 250);   /* foco / enfasis — 3:1 sobre surface */

--elev-1: 0 1px 0 var(--border-1);                     /* hairline */
--elev-2: 0 1px 0 var(--border-2), 0 4px 14px rgba(0,0,0,0.35);
--elev-3: 0 1px 0 var(--border-3), 0 18px 48px rgba(0,0,0,0.55);
```

`--shadow-sm/md/lg` quedan como alias `/* deprecated */` apuntando a `--elev-*`.

## 3. Tipografía — tres familias con roles no superpuestos

| Familia | Rol | Dónde |
|---|---|---|
| `--font-sans` (Inter) | UI | todo el chrome, labels, botones, KPIs |
| `--font-mono` (JetBrains Mono) | datos | números, logs, código, celdas, CLI |
| `--font-serif` (nueva) | **sólo** h1/h2 + pull-quotes del daily report | nada más |

La serif es lo que hace que "editorial" signifique algo. **No aparece en ningún
otro rol.** Si aparece en un label, botón o KPI, es un bug.

```css
--font-serif: "Source Serif 4", "Iowan Old Style", Georgia, serif;
```

Utility `tabular-nums` se aplica a la **sans** (KPIs, celdas numéricas). La mono
ya es tabular; no la duplica.

**Labels y cabeceras.** Ningún label, título de panel, cabecera de tabla ni
línea de meta va en ALL CAPS: rol único `--label-size` / `--label-weight` /
`--label-tracking` (12px, 600, tracking neutro, sentence case). Las mayúsculas
quedan reservadas a los **badges tipo pill** (`.mcp-badge`, `.agent-tag`,
`.insight-sev`, `.conn-status`), donde sí son un rol tipográfico y no un
eyebrow.

Escala tipográfica con roles nombrados (no sólo tamaños): `--text-display`,
`--text-h1`, `--text-h2`, `--text-h3`, `--text-body`, `--text-sm`, `--text-xs`,
`--text-mono` — cada uno con familia + tamaño + peso + leading.

## 4. Tema por defecto

`:root` define **dark** explícito. `[data-theme="light"]` es el override.
`index.html` arranca con `data-theme="dark"` (alinear con `:root`). El theme se
persiste en `localStorage` y se aplica antes del primer paint para evitar FOUC.

## 5. Motion

`prefers-reduced-motion` se respeta siempre. Motion no disparado por el usuario:
con cuentagotas. Un momento orquestado vale más que efectos dispersos. La
animación que responde a una acción (hover, click, reveal de un paso del
pipeline) sí es bienvenida.

## 6. Anti-tells — prohibido

- eyebrows en ALL CAPS arriba de headings
- metadatos unidos con puntos medios (`A · B · C`)
- flechas `→` pegadas al texto de links/botones
- mismo `border-radius` y misma sombra en todo, sin jerarquía
- marcadores `01/02/03` salvo secuencia real
- `fade-and-slide-up` en cada sección; transición hover en cada card
- una sola palabra del titular en otro color o itálica
- gradientes como decoración. El panel de marca del login NO se pinta de rojo:
  usa `--brand-canvas` (mismo hue 27, croma 0.03–0.09) para que el rojo
  saturado quede libre para el CTA. `--brand-gradient` sobrevive sólo en la
  placa del logo, que es identidad.

## 7. Criterios de aceptación (medibles)

- Ningún texto < 4.5:1. Ningún borde o ícono funcional < 3:1.
- El rojo aparece **≤ 3** veces en una vista típica de obs. Conteo real por
  vista en el reporte de cierre de fase.
- Las series `--cat-1..6` se distinguen en deuteranopía (verificado en
  styleguide).
- Ningún estado se comunica **sólo** por color (severity = barra + ícono + color).
- Todo lo interactivo tiene foco visible sobre su superficie (no sólo sobre
  el fondo base).
- Responsive 375 / 768 / 1024 / 1440 sin clipping de texto ni chips.
- La app funciona igual que antes. Cero regresiones funcionales.

## 8. Reglas duras de implementación

- Zero-build. Fuentes self-hosted en `/vendor/`, nunca CDN externo (hoy `tokens.css` carga Google Fonts — se elimina en FASE 1).
- No renombrar ni eliminar tokens existentes. Sólo agregar. Obsoleto queda con alias y `/* deprecated */`.
- No tocar clases que consume `render.js` sin avisar antes (ver inventario FASE 0).
- Cero frameworks CSS. Ninguna clase de Tailwind.
- Cada decisión cromática comentada en el CSS con su porqué.
