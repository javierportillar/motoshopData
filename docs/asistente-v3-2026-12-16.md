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
- La búsqueda de productos solo se midió con un catálogo sintético cuyas
  consultas usan la misma lista de sinónimos: hay que medirla en los nodos.

## 5. Encender por negocio

1. Desplegar con todo apagado (no cambia nada).
2. Correr el A/B en cada nodo (`dat_empre/asistente_v3/INSTRUCCIONES_PC_AB_ASISTENTE.md`).
3. Si gana, encender la primera ola en `tenants.yaml`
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
2. **Primera ola, tras el A/B:** `seleccion_tools,seguimientos`.
3. **Esperar:** `definiciones` (se agrega en demasiadas preguntas; falta
   medir su precisión), `ejemplos` en el prompt, `planificador` (marca como
   causales preguntas como «¿qué pasó con la factura 3321?»),
   `productos_hibrido` (hasta medirla con el catálogo real),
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
