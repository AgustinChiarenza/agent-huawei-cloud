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

**offline** no llaman al modelo. Ruteo de tools, allowlist de escritura,
narrativa del daily report. Son la red de regresión: van en cada push.

**llm** (`needs_llm: true`) generan HCL con el `SYSTEM_PROMPT` real del agente y
lo validan con `terraform validate`, después de pasar por el reconciliador — el
mismo camino que en producción. Necesitan `MAAS_API_KEY` y el binario de
terraform.

## Dónde apuntan

Los casos de ruteo apuntan a `mcp_client.decide_tool`, que es el **seam de
decisión**: hoy resuelve por regex y mañana lo va a resolver el modelo con
function calling. Los casos describen intención del usuario, no implementación,
así que sobreviven ese cambio y se vuelven la vara para medirlo.

## `xfail`: limitaciones conocidas

Un caso con `xfail: "<motivo>"` falla sin poner la corrida en rojo, pero queda
escrito qué está roto y por qué. Si empieza a pasar, el runner lo marca
`XPASS` — la señal de que ya se puede sacar.

Hoy hay cinco:

| caso | qué falla |
|---|---|
| `routing.ops.vpc` | la regex de verbos de lectura no cubre "hay" |
| `routing.ops.discos` | "volúmenes" no está en los patrones de recurso |
| `routing.charla.concepto` | una pregunta conceptual dispara una llamada real a la cuenta |
| `tf.ecs_basica` | el reconciliador no propaga `access_key`/`secret_key` al bloque `module` |
| `tf.obs_bucket` | idem |

Los tres de ruteo los resuelve la fase 2 (function calling). Los dos de HCL son
un bug puntual del reconciliador, encontrado por estos evals.

## Historia

Cada corrida se guarda en `evals/history/`. El runner compara contra la última
para poder decir "este cambio subió el pass rate de 16/20 a 19/20": un pass rate
suelto, sin línea de base, no dice nada.
