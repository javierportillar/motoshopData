# Asistente v3: qué cambia, cómo se mide y cómo se enciende

Fecha: 2026-12-16. Código en `motoshop-app/api`. Todo lo nuevo está detrás de
interruptores apagados por defecto: desplegar esta versión no cambia lo que ve
nadie hasta que se enciendan.

## 1. Interruptores

Se resuelven en `src/motoshop_api/llm/features.py`, en este orden:

1. El parámetro `features` (lo usan las evaluaciones).
2. La variable de entorno `ASSISTANT_V3` del nodo: `none`, `all` o una lista
   separada por comas.
3. `agent.v3` del negocio en `tenants.yaml`.

`all` enciende los interruptores seguros. `sql_lectura` nunca entra en `all`:
hay que nombrarlo.

| Interruptor | Qué hace |
|---|---|
| `seleccion_tools` | Ofrece al modelo ~10 herramientas relevantes en vez de las 32–38 (BM25 + ejemplos, fusión RRF). Siempre incluye `search_products` y `get_data_freshness`, y las acompañantes de cada herramienta. |
| `ejemplos` | Agrega hasta 3 ejemplos pregunta→herramienta parecidos (`knowledge/ejemplos.yaml`). |
| `definiciones` | Agrega la definición oficial de las métricas que nombra la pregunta (`knowledge/metricas.yaml`, 52 métricas). |
| `conocimiento` | Habilita `search_business_knowledge` sobre `knowledge/docs` (secciones `##` con metadatos; se reindexa solo al cambiar un archivo), fusionada con Supabase si hay índice. |
| `seguimientos` | Reescribe preguntas cortas que dependen de la anterior («¿y en octubre?») antes de elegir herramientas. |
| `planificador` | Separa preguntas compuestas y arma un plan para «¿por qué…?» y recomendaciones. |
| `modelo_analisis` | Manda las preguntas de análisis a `ASSISTANT_ANALYSIS_MODEL` si está configurado; si no, no cambia nada. |
| `productos_hibrido` | Búsqueda de productos v2 fusionada con BM25 + sinónimos de mostrador + variantes de modelo de moto (DR150 / DR 150). |
| `sql_lectura` | Último recurso: SELECT de solo lectura sobre tablas `silver_`/`gold_`, validado por el árbol sintáctico de DuckDB, 8 s y 200 filas como máximo. |

Cada respuesta guarda en su traza `assistant_version`, `prompt_version`,
`tools_version`, las herramientas ofrecidas, los interruptores y el modelo.

## 2. Calificación 👍/👎

`POST /api/llm/chat/answers/{answer_id}/feedback` con `rating` (`up`/`down`),
`reason` (`dato_incorrecto`, `no_entendio`, `incompleta`, `lenta`, `otro`) y
`comment` (≤ 500). Solo se califica una respuesta propia; volver a calificar
reemplaza. Se guarda con un resumen de la traza para poder cruzar 👎 con la
versión, las herramientas y el modelo.

En Supabase necesita la migración
`infra/supabase/migrations/20261216_002_agent_feedback.sql` (aún sin aplicar).
Mientras no exista la tabla, el endpoint responde 503 `feedback_unavailable` y
el frontend oculta los botones.

## 3. Cómo se mide

| Herramienta | Qué mide | Cuándo |
|---|---|---|
| `evals/run_offline.py --features all` | Router, archivos, escenarios del loop y todo lo de v3, sin modelo | En la PC de desarrollo |
| `evals/gate.py` | Falla si algo empeora contra `evals/results/gate-baseline.json` | Antes de subir; en CI (`.github/workflows/assistant-evals.yml`); opcional en `.githooks/pre-push` |
| `evals/product_search_eval.py` | Búsqueda v2 contra híbrida con consultas de mostrador sobre el catálogo real | En cada nodo |
| `evals/run_live.py --features none/all` | A/B con el modelo real y la DuckDB real | En cada nodo |

Conjuntos: `golden_v0.yaml` (preguntas reales) y `holdout_v3.yaml` (64
preguntas escritas a ciegas por un agente que no vio el selector). El primer
pase sobre el ciego, antes de ajustar nada, quedó en
`evals/results/v3-ciego-primer-pase.json`: después de ese pase el conjunto ya
no es ciego para el selector, el planificador ni los seguimientos.

## 4. Resultados offline (sin modelo)

| Medida | v2 | v3 |
|---|---|---|
| Herramienta esperada entre las ofrecidas, 60 preguntas reales | 100 % (ofrece todas) | 59/60 |
| Ídem, 64 preguntas ciegas, **primer pase sin ajustar** | 100 % | 61/64 |
| Ídem, 64 ciegas después de ajustar (ya no ciego) | 100 % | 64/64 |
| Herramientas ofrecidas por llamada | 32–38 | ~10 (mínimo 8, máximo 16) |
| Tokens fijos por llamada (prefijo, sin historial ni resultados) | ~11.700 | ~5.100–6.000 |
| Seguimientos «¿y en octubre?»: herramienta correcta ofrecida | 0,75 (sin reescribir) | 1,0 |
| Validador SQL: hostiles rechazadas / válidas aceptadas | — | 36/36 · 7/7 |
| Router, archivos y escenarios del loop | igual | igual |
| Búsqueda de productos, catálogo sintético de 3.000 repuestos, producto entre los 5 primeros | 76,3 % | 83,1 % |
| … consultas sin sinónimo ni modelo (nombre, 2–3 palabras, otro orden, typo) | 75–100 % | igual (el primero baja 1–2 puntos) |
| … con sinónimo del oficio / modelo con o sin espacio | 21 % / 46 % | 68 % / 78 % |
| … tiempo por búsqueda (3.000 productos) | 0,19 s | 0,41 s |

Límites honestos (auditoría independiente):
- «Cobertura» solo mide que la herramienta correcta esté entre las
  ofrecidas; v2 tiene 100 % por definición. Lo que v3 promete (menos
  distractores → mejor elección y menos tokens) solo se prueba en vivo.
- Parte del vocabulario curado se escribió viendo el conjunto ciego; las
  variantes sin esas partes curadas bajan a 0,81–0,97.
- Los tokens son del prefijo fijo; no incluyen la caché del proveedor, que
  v2 aprovechaba mejor porque su prompt no cambia entre preguntas.
- La búsqueda de productos sintética usa la misma lista de sinónimos que v3;
  ver abajo la medición con los catálogos reales.

### A/B en vivo con datos reales (2026-12-16)

Copias de R2 del mismo día de los dos negocios, modelo
`deepseek-v4.1-flash`, v2 (`none`) contra la primera ola
(`seleccion_tools,seguimientos`) corriendo al mismo tiempo, 41 preguntas en
MasVital y 43 en MotoShop (10 en vivo + las ciegas), 3 veces cada una.
Comparación pareada por pregunta con intervalo de confianza del 95 %.

| Medida | MasVital v2 → v3 | MotoShop v2 → v3 |
|---|---|---|
| Puntaje (checks deterministas) | 0,95 → 0,96, sin diferencia demostrable | 0,97 → 0,97, sin diferencia demostrable |
| Primera tool correcta | 87,8 % → 87,8 % | 89,9 % → 89,9 % |
| Precisión de tools usadas | 0,77 → 0,82 | 0,81 → 0,80 |
| Tokens por pregunta | 29.654 → 15.409 (−48 %), **mejor** | 31.239 → 15.272 (−51 %), **mejor** |
| Tokens que se pagan completos (sin caché) | 9.046 → 7.420 (−18 %), **mejor** | 8.904 → 7.603 (−15 %), **mejor** |
| Entrada servida desde la caché | 72 % → 55 % | 74 % → 54 % |
| Tiempo p50 / p95 | 17,1 s → 20,7 s / 58,8 s → 60,0 s | 19,6 s → 22,1 s / 57,3 s → 56,2 s |
| Diferencia de tiempo pareada | +2,1 s, sin diferencia demostrable | +1,0 s, sin diferencia demostrable |
| Sin respuesta (`unavailable`) | 17,9 % → 13,8 % | 7,0 % → 6,2 % |
| Cifras sin respaldo por respuesta | 0,78 → 0,77 | 1,72 → 1,69 |

Lectura: la primera ola **responde igual** (no mejor ni peor de forma
demostrable) y **cuesta la mitad de tokens**; los que se pagan enteros bajan
15–18 % porque v3 aprovecha menos la caché del proveedor (la sospecha de la
auditoría se confirmó, pero no alcanza a comerse el ahorro). El tiempo tiende
a subir 1–2 s sin que se demuestre. Los casos que cambiaron se explican sobre
todo por respuestas `unavailable` al azar, no por la selección de tools.

Hallazgo para v4: con las dos versiones, 7–18 % de las preguntas se quedan
sin respuesta y el p95 roza el límite de 60 s. En esta prueba el respaldo
(zen) rechazó la clave (401) y corrían cuatro procesos a la vez, así que en
los nodos puede ser menor, pero es la primera causa de fallas.

Búsqueda de productos con los catálogos reales (`productos_hibrido`, fuera
de la primera ola):

| | MasVital (786 productos) | MotoShop (6.659 productos) |
|---|---|---|
| Producto 1.º / entre los 5 primeros | 81,9 % → 83,3 % / 97,0 % → 99,0 % | 71,7 % → 77,2 % / 86,4 % → 92,9 % |
| Modelo con o sin espacio, entre los 5 | 68 % → 100 % | 53 % → 96 % |
| Con error de tipeo, entre los 5 | 97 % → 97 % | 79 % → 77 % |
| Sin resultado | 1,8 % → 0 % | 1,7 % → 0 % |
| Tiempo por búsqueda | 0,04 s → 0,05 s | 0,41 s → 0,76 s |

## 5. Encender por negocio

1. Desplegar con todo apagado (no cambia nada).
2. Medir con `evals/run_live.py` (sección 4: así se hizo el A/B en vivo).
3. Si no empeora, encender la primera ola en `tenants.yaml`
   (`agent: {v3: "seleccion_tools,seguimientos"}`) o con
   `ASSISTANT_V3=seleccion_tools,seguimientos` en el `.env` del nodo, un
   negocio a la vez, y mirar las 👎 de la semana.
4. Las demás, de a una y con su propio A/B (ver sección 6).

## 6. Decisión

1. **Desplegar con todo apagado: sí.** Con los interruptores apagados el
   prompt, las herramientas ofrecidas y el modelo son los de v2. Cambian solo
   tres arreglos que aplican a todos: las cuatro herramientas v2 que nunca se
   podían llamar (`get_listado_productos`, `get_proveedores_resumen`,
   `get_clientes_recurrentes`, `get_estado_pipeline`), la tabla de
   vencimientos de MasVital (lote y stock salían vacíos) y la ruta de
   calificación.
2. **Primera ola:** `seleccion_tools,seguimientos`. El A/B en vivo dio la
   misma calidad con la mitad de tokens; se puede encender en un negocio a la
   vez mirando tiempo de respuesta y 👎. La v4
   (`asistente-v4-2026-12-16.md`) agrega a esta ola `reintento_modelo`,
   `respaldo_datos` y `familias_tools`.
3. **Esperar:** `definiciones` (se agrega en demasiadas preguntas; falta
   medir su precisión), `ejemplos` en el prompt, `planificador` (marca como
   causales preguntas como «¿qué pasó con la factura 3321?»),
   `productos_hibrido` (con catálogos reales mejora mucho con el modelo de
   moto, pero en MotoShop tarda casi el doble y baja 2 puntos con errores de
   tipeo: segunda ola tras arreglar eso),
   `modelo_analisis` (el modelo de análisis puede consumir casi todo el tiempo
   del turno y dejar sin margen al respaldo).
4. **No encender** `sql_lectura` hasta correrla en un proceso aparte con
   límite de memoria: el validador ya cierra las fugas que encontró la
   auditoría, pero una consulta pesada sigue compartiendo el proceso de la API.

Arreglos hechos después de la auditoría: validador SQL con alcance de CTE y
lista blanca de referencias (cerraba lectura de `app_users` y `SHOW ALL
TABLES`), generadores bloqueados (`range`, `generate_series`, `repeat`,
`unnest`), tope de caracteres en el resultado; búsqueda híbrida con el orden
y desempate por stock de v2 (las variantes solo suben productos y las
aproximadas solo rellenan); un fallo de v3 vuelve al camino v2 en vez de dar
500; mínimo de 8 herramientas ofrecidas; calificación: Supabase caído = 503 y
tabla faltante recordada 10 minutos; el error del pipeline se muestra sin
rutas ni claves.
