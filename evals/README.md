# Evals

La suite de pytest verifica el código. Esto verifica el **comportamiento**: qué
tool elige el agente, qué se niega a hacer, si el HCL que escribe compila.

Es lo que permite cambiar un prompt, el modelo o el ruteo y saber en un minuto
si mejoró o empeoró — en vez de probar tres consultas a mano y confiar.

## Correr

```bash
make evals        # sólo offline: deterministas, gratis, corren en CI
make evals-llm    # + los que llaman al modelo (cuestan plata, ~2 min)
```

```bash
python -m evals.runner --case routing   # filtra por prefijo del id
python -m evals.runner --json           # salida para máquinas
```

## Los dos tipos de caso

**offline** no llaman al modelo: allowlist de escritura, narrativa del daily
report, y que cada módulo del registry compile. Son la red de regresión de cada
push.

**llm** (`needs_llm: true`) cuestan plata. Dos familias:

- *ruteo*: qué tool elige el agente para cada mensaje. Antes eran offline porque
  decidía una regex; desde que decide el modelo, necesitan MaaS.
- *HCL*: generan Terraform con el `SYSTEM_PROMPT` real y lo validan con
  `terraform validate` después de pasar por el reconciliador — el mismo camino
  que producción.

## Dónde apuntan

Los casos de ruteo apuntan a `mcp_client.decide_tool_async`, el **seam de
decisión**. Describen intención del usuario, no implementación: por eso
sobrevivieron al cambio de regex a function calling y sirvieron para medirlo.

| | resultado |
|---|---|
| ruteo por regex | 7/11 + 4 limitaciones conocidas |
| function calling | 11/11 |

Esa medición es la que justificó borrar la regex.

## `xfail`: limitaciones conocidas

Un caso con `xfail: "<motivo>"` falla sin poner la corrida en rojo, pero queda
escrito qué está roto y por qué. Si empieza a pasar, el runner lo marca
`XPASS` — la señal de que ya se puede sacar.

Hoy no queda ninguno: **27/27**. Los cinco que hubo se cerraron —tres los
resolvió function calling, dos eran bugs reales del reconciliador y de los
templates de módulos, encontrados por estos evals.

## Historia

Cada corrida se guarda en `evals/history/`. El runner compara contra la última
para poder decir "este cambio subió el pass rate de 16/20 a 19/20": un pass rate
suelto, sin línea de base, no dice nada.
