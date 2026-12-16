# Asistente de MotoShop y MasVital: segundo análisis del RAG y del agente

Corte: **2026-12-15**. Este análisis compara el asistente con las prácticas de un RAG en producción de una organización de datos públicos. La fuente es un estudio privado del usuario, que no se copia aquí: solo se usan los patrones y sus efectos medidos, sin tickets, personas ni costos internos.

Complementa el análisis de Excel del mismo día ([analisis-excel-asistente-2026-12-15.md](analisis-excel-asistente-2026-12-15.md)) y el plan original ([plan-agente-rag-multitenant.md](plan-agente-rag-multitenant.md)).

---

## 0. Resumen

1. **El diseño de base es el correcto, y es el mismo que funciona allá:** las cifras salen de tools tipadas y el modelo no escribe SQL ni calcula (ADR-0025). La diferencia es que allá esas reglas **las hace cumplir el código**; aquí casi todas son prosa en el prompt.
2. **El "RAG" de documentos no existe en la práctica.** Las tablas `rag_documents` y `rag_chunks` están vacías en las dos empresas. La tool `search_business_knowledge` se ofrece en cada pedido y se llamó 5 veces, siempre sin resultados. Hoy el asistente es un agente con tools sobre DuckDB.
3. **El mayor problema de calidad es la disponibilidad, no la búsqueda.** El 27 % de los turnos reales terminó en «no disponible» por fallas del proveedor del modelo, y otro 6 % quedó parcial por la misma causa.
4. **El costo y la latencia vienen de reenviar contexto.** Cada llamada al modelo carga unos 11.000 tokens fijos (prompt y 28–35 esquemas de tools), y se repiten en cada iteración. La mediana de un turno con LLM es de 12–13 s y el p90, de 24–28 s.
5. **Hay un error concreto de configuración en MasVital.** El prompt le dice que use `get_productos_comportamiento`, pero esa tool no está habilitada para MasVital. Resultado: 193 llamadas sueltas a `get_producto_detalle`, con hasta 28 en un mismo turno; en MotoShop fueron 9.
6. **No hay evaluaciones.** El conjunto dorado del plan original (§15) nunca se construyó. Sin él no se puede saber si un cambio de prompt, de tools o de modelo mejora o empeora.

---

## 1. Qué se revisó

| Fuente | Qué se leyó |
|---|---|
| Estudio de referencia (11 documentos) | Ingesta, recuperación, servicios, evaluaciones, exposición de datos a modelos, agentes, observabilidad y memoria. Se leyó completo, en paralelo por bloques |
| Código del asistente | `llm/qa_chat.py`, `llm/tools.py`, `llm/retrieval.py`, `llm/client.py`, `embeddings.py`, `scripts/index_business_knowledge.py`, migración `20260914_001_agent_chat.sql` y `tenants.yaml` |
| Datos reales, solo lectura | `agent_messages` en Supabase: 265 turnos del asistente entre el 2026-09-16 y el 2026-12-15 (133 de MasVital y 132 de MotoShop), y conteos de las tablas `rag_*` |

---

## 2. Lo que dicen los datos reales

| Ruta y resultado | Turnos | % | Latencia p50 / p90 | Tokens de entrada (promedio) |
|---|---|---|---|---|
| LLM, completo | 122 | 46 % | 12–13 s / 24–28 s | 13.600–17.200 |
| Router determinista (sin LLM) | 54 | 20 % | 0,3 s / 0,5 s | 0 |
| No disponible por falla del proveedor | 72 | 27 % | — | — |
| Parcial (llegó al tope o se cortó el proveedor) | 18 | 7 % | 32–42 s / 45–60 s | 18.700–37.300 |

Más datos:
- **Errores del proveedor:**
  - `PermanentLLMError`: 32. Se concentran en la semana del 12 de octubre (23), en la del 30 de noviembre (7) y en la del 14 de diciembre (1).
  - `TransientLLMError`: 40 terminaron en «no disponible» y 15 en respuesta parcial.
- **Tools más usadas:**

  | Tool | Llamadas |
  |---|---|
  | `get_producto_detalle` | 202 |
  | `search_products` | 83 |
  | `get_detalle_compra` | 68 |
  | `buscar_compras_por_proveedor` | 42 |
  | `get_productos_para_reponer` | 35 |
  | `search_business_knowledge` | 5 |
  | `generate_report` | 2 |

- **Turnos con 8 o más llamadas a tools:** 24 (16 en MasVital). Turnos que repiten una tool: 31 en MasVital y 21 en MotoShop.
- **Archivos adjuntos entregados en toda la historia:** 2.
- **Uso reciente:** desde el 20 de octubre hay muy pocas conversaciones. No se puede saber cuánto se debe a la falta de confianza tras las fallas.

---

## 3. Hallazgos y mejoras

Cada hallazgo trae la evidencia propia, el patrón de referencia y la propuesta. El esfuerzo va de S (horas) a L (semanas).

### H1 · El proveedor del modelo es el punto más débil · P0 · S–M

**Evidencia.** Uno de cada tres turnos falla total o parcialmente por el proveedor. Los `PermanentLLMError` llegan en rachas: parecen causas de configuración (clave, cuota o modelo retirado) más que fallas sueltas.

**Patrón de referencia.**
- Plazos anidados: cada capa corta antes que la que la llama.
- Reintentos solo ante 5xx o fallas de red, y nunca en la capa que atiende al usuario.
- «Rechazar antes que degradar».
- Los errores de configuración se detectan al arrancar, no en el primer pedido.

**Propuesta.**
1. Clasificar las rachas de `PermanentLLMError` con los logs de los nodos y guardar en `error_code` la causa fina (`clave_invalida`, `cuota`, `modelo_inexistente`, `respuesta_invalida`), no solo la clase.
2. Prueba del proveedor al arrancar la API y estado del LLM en `/health`, como ya se hace con `permisos_bd`. Agregar una alerta cuando haya N fallas permanentes seguidas.
3. Con el proveedor caído, decirlo en una línea y ofrecer lo que el router determinista sí responde. Hoy el router ya contesta el 20 % de los turnos en 0,3 s; ampliar su cobertura es la mejor protección contra estas caídas.
4. Revisar la cadena de plazos: el proxy o el frontend deben esperar más de 60 s, y la última iteración debe dejar tiempo para redactar.

### H2 · MasVital: el prompt nombra una tool que no tiene · P0 · S

**Evidencia.** El prompt común dice «usá `get_productos_comportamiento` con la lista de SKUs», pero `tenants.yaml` no la habilita para MasVital.

| | MasVital | MotoShop |
|---|---|---|
| Turnos que usaron la tool por lotes | 0 | 7 |
| Llamadas a `get_producto_detalle` | 193 | 9 |
| Turnos con 4 o más fichas seguidas | 21 | 0 |

Cada ficha entra completa al contexto, y por eso los turnos parciales llegan a 37.000 tokens.

**Patrón de referencia.** Un test exige que el prompt no nombre tools que no existen o no están registradas.

**Propuesta.**
1. Verificar que `get_productos_comportamiento` funciona con el DuckDB de MasVital y habilitarla. Si no se puede, dar a `get_producto_detalle` un parámetro `codigos` (lista de 10 como máximo).
2. Agregar un test por tenant: toda tool nombrada en el prompt debe estar habilitada, y el prompt se arma solo con las reglas de las tools disponibles.

### H3 · Los límites están en el prompt, no en el código · P0 · S–M

**Evidencia.**
- «No llames `search_products` múltiples veces», «una sola llamada» y «no generes un archivo si no lo pidió» son reglas en prosa.
- Los datos muestran repeticiones y turnos que llegan al tope de 8 iteraciones.
- La excepción es `generate_report`: una guarda en código le impide generar un archivo que nadie pidió. Ese es el modelo a seguir.

**Patrón de referencia.** «Un límite que solo se le pide respetar al modelo no es un límite.» Allá, la validación de identificadores pasó de prosa a código porque la regla escrita no se sostenía en las mediciones.

**Propuesta, en el loop de `qa_chat`:**
1. **Llamada idéntica (misma tool y mismos argumentos) en el mismo turno:** no se ejecuta otra vez. Se devuelve el resultado anterior con `_notice: "ya consultado"`.
2. **Tope por tool y por turno** (por ejemplo, 3 fichas de producto). Al llegar al tope, se devuelve un error con pista: «usá `get_productos_comportamiento` con la lista».
3. **Recorte del resultado de cada tool** antes de pasarlo al modelo, con `truncado: true` y el total. La referencia recorta a unos 4.000 caracteres y pagina.

### H4 · Errores escritos para el modelo · P1 · M

**Evidencia.** Hoy una tool que falla devuelve `{"error": "Tool execution failed"}`, el texto de la excepción o `"Tool not allowed for this tenant"`. El modelo no sabe si reintentar, cambiar de tool o preguntar.

**Patrón de referencia.**
- Contrato `{kind, message, hint, retryable}`, más una marca aparte para un vacío legítimo, que no se trata como error.
- Lo midieron con jueces ciegos. Tras reescribir los errores:

  | Métrica | Antes | Después |
  |---|---|---|
  | Siguiente paso correcto después de una búsqueda fallida | 22 % | 100 % |
  | Repetir la misma búsqueda | 94–100 % | 0 % |
  | Llamadas después del error | ~3,5 | 1,1 |

- Un test falla si un tipo de error no tiene pista.

**Propuesta.** Tipos iniciales: `producto_no_encontrado`, `ambiguo`, `fecha_fuera_de_corte`, `argumento_invalido`, `tool_no_habilitada`, `sin_datos` (como aviso, no como error), `falla_interna` y `datos_no_listos`. Cada uno lleva una pista accionable, por ejemplo: «buscá primero con `search_products` y usá el código». `respuesta_fallback` sigue siendo para el usuario; el contrato nuevo es para el modelo.

### H5 · Comprobar que las cifras de la respuesta vienen de una tool · P1 · M

**Evidencia.** «NUNCA inventés cifras» es prosa. No hay ningún control después de redactar. El modelo resume, redondea y a veces suma, por ejemplo totales de compras de varios proveedores.

**Patrón de referencia.**
- Allá, cada texto generado pasa al final por dos chequeos deterministas: las cifras deben coincidir, redondeadas, con la hoja de hechos, y hay una lista de palabras prohibidas. Lo agregaron porque «las reglas del prompt solas no se sostuvieron».
- Lección escrita: el chequeo de cifras no alcanza para afirmaciones como «el mayor». Por eso el ranking pasó a la hoja de hechos.

**Propuesta.**
1. Extraer las cifras de la respuesta final, normalizadas a es-CO (`$1.234.567`, `12,5 %`).
2. Comprobar que cada una aparece en algún resultado de tool del turno, con tolerancia de redondeo.
3. Primero solo registrar la métrica «cifras sin respaldo por turno». Cuando esté medida, avisar o regenerar.
4. Que las tools entreguen ya calculados los totales, variaciones, participaciones y posiciones que el usuario suele pedir.

### H6 · El RAG de documentos: apagarlo o rehacerlo pequeño · P0 (apagar) / P2 (rehacer) · S / M

**Evidencia.**
- El corpus está vacío y no hay ninguna carpeta de conocimiento en el repo.
- Aun si se cargara, `retrieval.py` tiene los defectos que allá costaron caro:
  - **Fusión inválida:** une los resultados vectoriales (similitud coseno de 0 a 1) y los léxicos (`ts_rank_cd`, otra escala) quedándose con el puntaje mayor. No son comparables. El plan original pedía «fusionar rankings».
  - **Partición ciega:** trozos fijos de 900 caracteres después de juntar todas las líneas. Se pierden los encabezados, y la «sección» es el nombre del archivo. El plan pedía partir por encabezado y párrafo y no cortar tablas.
  - **Estado engañoso:** devuelve `status: "ok"` con cero resultados, así que no distingue «no hay documentos» de «falló la búsqueda».
  - **Dos módulos de embeddings incompatibles:** uno de 384 dimensiones por HuggingFace y otro de 1.536 por API. Ninguno guarda qué modelo generó cada vector.

**Patrón de referencia.**
- El RAG vectorial es solo para texto, y el texto devuelto es literal, con cita por documento.
- La fusión usa RRF con k = 60.
- No se le pasan puntajes crudos al modelo. Allá, un puntaje mal etiquetado le hizo creer que no había respuesta.
- El reranker se apagó porque ocupaba el 91–93 % del tiempo.
- Cada búsqueda informa el estado de cada fuente: ok, vacía o falló.

**Propuesta.**
1. **Ya:** quitar `search_business_knowledge` de `enabled_tools` mientras no haya corpus. Ahorra un esquema por llamada y una vía muerta.
2. **Para el conocimiento que sí sirve** (glosario, definiciones de KPIs, políticas de compra, vencimientos y devoluciones), con decenas de páginas y no miles: un **YAML curado por empresa**, servido por una tool determinista con cita, sin vectores. Es el «playbook» de la referencia, con presupuestos de longitud verificados por test.
3. **Solo si el corpus crece:** rehacer la búsqueda.
   - RRF en una sola consulta SQL: dos CTE, vectorial y FTS, con 20–50 candidatos cada una y el filtro de tenant en ambas.
   - Partición por encabezados.
   - Por cada fragmento: modelo de embedding, versión del particionador y `content_hash`.
   - Estado por fuente, y la decisión «relevante / sin resultados» tomada por el servidor.
   - Sin reranker.

### H7 · Evaluaciones: construir el conjunto dorado con las preguntas reales · P1 · M

**Evidencia.** No hay evals. Hay 265 preguntas reales en `agent_messages` con la tool que se usó y el resultado.

**Patrón de referencia.**
- Allá **no hay juez LLM** en lo que decide. Los scorers son deterministas:
  - llamada esperada;
  - argumentos válidos;
  - redundancia;
  - recuperación tras un error;
  - dato presente;
  - cita presente.
- Los valores esperados vienen de una fuente independiente y nunca se tocan para que una corrida pase.
- Hay un *holdout* que no se usa para ajustar.
- Piso = mediana − rango. Solo sube, y para bajarlo hay que escribir el motivo.
- Las corridas con LLM no bloquean el CI.
- Midieron el ruido: el 8,7 % de las corridas sin cambios fallaba el piso.

**Propuesta.**
1. **Conjunto dorado v0 por empresa**, sacado de las preguntas reales sin datos personales:
   - unos 60 casos de router;
   - unos 50 de tool y argumentos con la cifra esperada, calculada por SQL escrito a mano sobre un DuckDB fijo de prueba;
   - unos 10 de errores;
   - casos sin respuesta, ambiguos y de acceso cruzado entre empresas.
2. **En CI, bloqueante y sin costo de modelo:**
   - exactitud del router;
   - cada tool sobre el DuckDB fijo;
   - aislamiento entre empresas;
   - el loop del agente con respuestas del modelo grabadas: no repite, respeta los topes y maneja los errores;
   - el chequeo de cifras de H5 sobre transcripciones grabadas;
   - un test que falla si aparece una tool sin caso.
3. **A mano antes de cambiar el prompt, las tools o el modelo, y una vez por semana:** 3 repeticiones con deepseek y los scorers deterministas de arriba. Se compara con «casos que cambiaron» contra `main`, no con estadística. El *holdout* (20 % con semilla) se corre solo antes de desplegar.
4. Con esto se puede comparar `deepseek-v4-flash` con otros modelos con datos propios. La referencia vio diferencias de 2 a 7 puntos en elegir la tool correcta y recuperarse de errores al cambiar de modelo.

### H8 · Menos contexto fijo por llamada · P2 · M

**Evidencia.**

| | MotoShop | MasVital |
|---|---|---|
| Prompt del sistema | 16.400 caracteres | 16.400 caracteres |
| Esquemas de tools | 35 tools, 25.200 caracteres | 28 tools, 22.700 caracteres |
| Total estimado por llamada | ~11.500 tokens | ~10.900 tokens |

La descripción de `generate_report` sola tiene 1.327 caracteres.

**Patrón de referencia.**
- Divulgación por pasos: primero el catálogo, después el detalle y después los esquemas. Bajó un 20 % los tokens por pregunta sin perder exactitud; los argumentos fueron válidos en el 99 % de los casos.
- Lecciones: «lo que cuesta es lo que el modelo vuelve a leer»; la **posición** de una pista importa más que su texto; «una regla condicional es una regla que el agente rompe».
- Presupuestos con test: descripción de operación ≤ 1.200 caracteres, resumen ≤ 200, instrucciones del servidor ≤ 2.048.

**Propuesta.**
1. **Presupuestos con test:**
   - descripción de tool ≤ 600 caracteres;
   - prompt del sistema con un tope;
   - sin fechas fijas en la prosa;
   - reglas incondicionales al inicio.
2. **Tools por dominio:** el router o una clasificación barata elige el dominio (ventas, compras, inventario, producto, caja, reportes) y se envían solo esas tools, más una `ver_herramientas(dominio)` para cambiar. Se mide con la eval de H7 antes de dejarlo.
3. Verificar si el proveedor reporta tokens en caché. Las fechas de corte están hacia el 83 % del prompt; moverlas al final mantiene estable todo lo anterior entre días.

### H9 · Trazabilidad por respuesta · P1 · M

**Evidencia.**
- Se guardan, por turno: tokens, latencia, tools usadas, estado y `error_code`.
- No se guardan:
  - los argumentos de cada tool, que la Fase 1 de Excel necesita para «exportar lo que viste»;
  - la latencia y el resultado de cada tool;
  - los tokens por iteración;
  - la versión del prompt;
  - un identificador que el usuario pueda reportar.

**Patrón de referencia.**
- Identificador determinista por corrida y una tabla de evidencia que solo admite inserciones, con un registro por paso y un resumen final con el linaje.
- Un evento por llamada a tool: argumentos truncados a 4 KB, resultado, tipo de error y culpable.
- Lección: «si no hay tokens o el costo es 0, es una regresión de la traza».

**Propuesta.**
1. `answer_id` en la respuesta y en la tarjeta del chat.
2. Tabla `agent_evidence` de solo inserción, con estos registros:
   - `route`;
   - `llm_call`: tokens, ms y modelo;
   - `tool_call`: nombre, argumentos truncados, ms, filas, resultado y tipo de error;
   - `final`: hash del prompt, cortes y cifras sin respaldo.
3. Que una falla al escribir la traza nunca haga fallar la respuesta.

### H10 · Mejoras a lo hecho hoy en Excel (Fase 0) · P1–P2 · S–M

| Lo hecho | Lo que enseña la referencia | Ajuste |
|---|---|---|
| `tool_export` adivina el tipo de columna por el nombre del campo | «El tipo viaja explícito»; cada perilla o campo está clasificado y un test falla si aparece uno sin clasificar | Que cada tool exportable declare sus columnas (`_columnas: [{campo, tipo, aditiva}]`); la heurística queda de respaldo; test que falla si una tool exportable no declara sus columnas |
| `generate_report` devuelve `ValueError` como texto | Contrato de errores (H4) | Migrar a `{kind: "argumento_invalido", hint: "valores válidos: …"}` |
| Solo se exportan resultados del turno actual | La traza por respuesta (H9) | Con los argumentos guardados, «pasame eso en Excel» puede reejecutar la consulta del turno anterior |
| La pista `archivo_para_el_usuario` va dentro del resultado de la tool | La posición importa; las reglas incondicionales funcionan mejor | Medirla con la eval de H7, sin cambiarla a ciegas |

---

## 4. Lo que no conviene copiar

- **Multiagente** (planificador, agente de acceso a datos, auditor): allá corren solo en desarrollo y se desalinearon del contrato. El loop de deepseek ya es el agente.
- **Reranker:** con poca RAM y un plazo de 60 s no cabe. Allá se apagó por costo.
- **Grafo de entidades, ontología y embeddings locales** (BGE-M3): son para un corpus de miles de documentos. Aquí el corpus está vacío.
- **Juez LLM que bloquea:** allá no lo usan para decidir; solo para medir la redacción, a ciegas y sin bloquear.

---

## 5. Plan priorizado

| # | Mejora | Hallazgo | Esfuerzo | Impacto |
|---|---|---|---|---|
| 1 | Habilitar la tool por lotes en MasVital (o `codigos` en la ficha) y test prompt ↔ tools | H2 | S | Alto en tokens y latencia de MasVital |
| 2 | Quitar `search_business_knowledge` mientras no haya corpus | H6 | S | Bajo costo, menos ruido |
| 3 | Llamadas idénticas, tope por tool y recorte de resultados, en código | H3 | S–M | Alto en turnos parciales |
| 4 | Diagnóstico del proveedor: causa fina, `/health` y alerta | H1 | S–M | El mayor en disponibilidad |
| 5 | Conjunto dorado v0 y CI determinista | H7 | M | Hace medible todo lo demás |
| 6 | Contrato de errores para el modelo | H4 | M | Menos reintentos ciegos |
| 7 | Traza por respuesta con argumentos | H9 | M | Diagnóstico y Fase 1 de Excel |
| 8 | Chequeo de cifras (primero solo métrica) | H5 | M | Confianza en las cifras |
| 9 | Presupuestos de prosa y tools por dominio | H8 | M | −10–20 % de tokens (a medir) |
| 10 | Columnas declaradas por tool en `tool_export` | H10 | S–M | Excel más confiable |
| 11 | Glosario y políticas curadas por empresa; RAG vectorial solo si crece el corpus | H6 | M | Responder «qué significa…» con fuente |

Orden: 1–4 son baratas y atacan lo que hoy falla. La 5 va antes de cambiar prompts o modelo. De la 6 en adelante, cada cambio se valida con la eval.

---

## 6. Preguntas abiertas

1. ¿Qué causó las rachas de `PermanentLLMError` (semanas del 12 de octubre y del 30 de noviembre)? Hace falta revisar los logs de los nodos.
2. ¿Por qué `get_productos_comportamiento` está apagada para MasVital: falta una tabla o fue un descuido?
3. ¿Qué conocimiento escrito quieren consultar de verdad? Glosario, políticas, manual de módulos u otro.
4. ¿El proveedor (OpenCode Go) aplica caché de prefijo y lo reporta en `usage`?
5. ¿Las 265 preguntas reales tienen datos personales? Hay que limpiarlas antes de llevarlas al conjunto dorado del repo.

---

## 7. Estado de la implementación (2026-12-16)

Todo está en el árbol de trabajo de `motoshopData`, **sin commit**. Un commit a `main` es un despliegue: los nodos lo traen solos cada 30 minutos.

### 7.1 Un hallazgo nuevo al cruzar los datos

Las fallas del proveedor no son una sola cosa. Separadas por latencia y por número de tools:

| Tipo | Turnos | Qué era en realidad |
|---|---|---|
| `PermanentLLMError` el 16 de octubre, en 0–16 ms | 23 | No había proveedor configurado: la lectura de credenciales falló y el cliente no tenía con qué llamar |
| `PermanentLLMError` el 30/11, 2/12 y 15/12, en ~300 ms | 8 | Rechazo rápido del proveedor (clave, modelo o petición). La causa exacta no quedó guardada |
| `TransientLLMError` con 8 o más tools y ~60 s | 16 | **No es el proveedor:** el agente agotó el plazo de 60 s encadenando tools (hasta 27) |
| `TransientLLMError` sin tools, en menos de 1 s | ~20 | Rechazo rápido (429, 5xx o 402) en los dos backends |
| `TransientLLMError` sin tools, en 10 o 30 s | ~9 | Timeouts del proveedor |

Además, la columna `tokens_input` guarda solo la **última** llamada al modelo del turno, no la suma. El costo real por turno es mayor que el que se veía.

### 7.2 Qué se hizo, por ítem del plan

| # | Mejora | Estado | Dónde |
|---|---|---|---|
| 1 | Tool por lotes en MasVital y test prompt ↔ tools | Hecho. La tool por lotes ahora tolera que falten las tablas de alertas o dormidos y avisa los códigos que no existen | `tenants.yaml`, `tools.py`, `test_agent_quality.py` |
| 2 | Quitar `search_business_knowledge` | Hecho en las dos empresas | `tenants.yaml` |
| 3 | Límites en código | Hecho: llamada idéntica no se ejecuta, tope por tool (fichas 3, búsquedas 3, detalle de compra 4, resto 4) con la tool sugerida, recorte a 16.000 caracteres con `_recorte` | `llm/agent_guards.py`, `qa_chat.py` |
| 4 | Diagnóstico del proveedor | Hecho: `error_code` con causa (`PermanentLLMError:sin_proveedor`, `…:go:401,zen:404`, `TransientLLMError:plazo_agotado`), estado `llm` en `/health`, log de error tras 3 fallas seguidas y reuso de las últimas credenciales buenas si la recarga falla. Con el proveedor caído, el error ofrece lo que el router responde sin modelo | `llm/client.py`, `main.py`, `llm/router.py` |
| — | Router | **Agregado:** 8 errores reales corregidos («top 5 productos más vendidos» iba a compras; «última compra» pedía un mes; «productos para reponer» no se resolvía sin modelo; compras de un proveedor sin período) | `purchase_queries.py`, `inventory_queries.py` |
| 5 | Conjunto dorado y CI | Hecho: 33 casos de router, 19 de control, 16 casos en vivo; el CI corre router, escenarios del loop y presupuestos sin costo de modelo | `evals/`, `test_agent_quality.py` |
| 6 | Contrato de errores | Hecho: `{error, error_kind, hint, retryable}` y `siguiente_tool` cuando hay una alternativa clara. Lo que devuelve `ToolExecutor.run` no cambió; el contrato se arma para el modelo | `agent_guards.py`, `tools.py` |
| 7 | Traza por respuesta | Hecho **sin migración**: la traza va como un elemento `kind = "agent_trace"` dentro de la columna `evidence` (que nadie leía). Guarda `answer_id`, tools con argumentos, ms, tokens por llamada y su suma, límites aplicados y cifras sin respaldo. `answer_id` sale en la respuesta y en el error | `qa_chat.py`, `conversations/repository.py`, `contracts.py` |
| 8 | Chequeo de cifras | Hecho, **solo mide**: no cambia ni bloquea la respuesta | `llm/grounding.py` |
| 9 | Presupuestos y tools por dominio | Presupuestos hechos (descripción ≤ 600, prompt ≤ 16.500, fechas al final, reglas solo de tools disponibles). **Tools por dominio no se hizo:** puede impedir responder preguntas que cruzan dominios y hay que medirlo primero con la eval en vivo | `qa_chat.py`, `test_agent_quality.py` |
| 10 | Excel | «Pasame eso en Excel» ahora repite las consultas del turno anterior con sus argumentos guardados en la traza, aunque el modelo no vuelva a llamar tools. `generate_report` con argumentos inválidos ya recibe el contrato de errores. **No se hizo** la declaración de columnas por tool: requiere revisar la salida real de cada tool exportable | `qa_chat.py` |
| 11 | Glosario curado | **No se hizo:** falta el contenido (pregunta abierta 3). La búsqueda ya usa RRF con k = 60 y distingue `empty` de `unavailable`, por si se carga un corpus | `llm/retrieval.py` |

### 7.3 Antes y después, sin modelo (`evals/run_offline.py`)

Mismo guion de modelo antes y después; cambia solo el código. «Antes» es `main` (commit `b00bcba0`), corrido desde una copia aparte.

| Medida | Antes | Después |
|---|---|---|
| Router, 33 casos reales | 25 (76 %) | 33 (100 %) |
| Router, 19 casos de control no usados para corregir | 18 (95 %) | 19 (100 %) |
| Tools nombradas en el prompt sin estar habilitadas (MasVital) | 1 | 0 |
| Descripción de tool más larga | 701 caracteres | 584 |
| Posición de las fechas en el prompt | 86 % | 99 % |
| Fichas en serie (8 productos): tools ejecutadas / llamadas al modelo | 7 / 8 (llegó al tope) | 4 / 6 (3 fichas + 1 por lotes) |
| Fichas en serie: texto total enviado al modelo | 404.177 caracteres | 287.944 (−29 %) |
| Búsqueda repetida 3 veces: ejecuciones | 3 | 1 |
| Resultado de 400 filas: tamaño de la última llamada | 123.601 caracteres | 51.310 (−58 %) |
| Argumento inválido repetido: ejecuciones | 3 | 1 |
| Proveedor sin configurar: `error_code` | `PermanentLLMError` | `PermanentLLMError:sin_proveedor` |
| Respuesta con una cifra inventada | no se detecta | 2 cifras sin respaldo detectadas |
| Turnos con traza y `answer_id` | 0 | todos |

Lo que **no** mejoró: el contexto fijo por llamada casi no bajó. Contra `main`, MasVital pasó de ~10.500 a ~10.740 tokens estimados, porque ahora tiene la tool por lotes y las reglas de Excel de la Fase 0; MotoShop quedó igual (~11.200). El ahorro de tokens viene de hacer menos vueltas, no de un prompt más corto. Bajar el contexto fijo es el ítem 9 pendiente.

El modelo de guion obedece las pistas (`siguiente_tool`). Eso prueba el mecanismo, no que deepseek las obedezca: para eso está la eval en vivo.

### 7.4 Pruebas

- `tests/test_agent_quality.py`: 94 pruebas nuevas (prompt ↔ tools, presupuestos, contrato de errores, límites, traza, cifras, proveedor, router dorado, RRF y tool por lotes sin tablas de alertas).
- Suite completa: 1687 pasan. Las 30 fallas y 11 errores son los mismos de antes de este cambio (rutas de Windows, la DuckDB local que no existe y la guarda de entorno de pruebas).
- Se ajustaron 5 pruebas existentes por cambios intencionales: el sobre ahora trae `answer_id` (2), una llamada idéntica ya no se ejecuta otra vez (2) y la lista de tools de MasVital cambió (1).

### 7.5 Cómo validar si mejoró o empeoró

**1. Sin modelo, en cualquier PC** (segundos):

```
.venv/Scripts/python.exe evals/run_offline.py --compare evals/results/offline-antes-head.json
```

**2. Con el modelo y los datos reales, en cada nodo** (unos minutos; no escribe nada, copia la DuckDB a una carpeta temporal):

```
.venv/Scripts/python.exe evals/run_live.py --tenant masvital --reps 3 --out evals/results/live-masvital-antes.json
```

El script funciona con el código viejo y con el nuevo. Para una comparación limpia: primero se sube **solo** la carpeta `evals/` (no cambia el comportamiento), se corre en cada nodo con `--out …-antes.json`, después se sube el resto y se corre con `--compare …-antes.json`. Lo que hay que mirar son los casos que cambiaron, no el promedio: allá midieron que el 8,7 % de las corridas sin cambios fallaba el piso por puro ruido.

**3. En producción, con el uso real** (`evals/production_metrics.sql`, solo lectura en Supabase): se corre con la ventana anterior y la posterior al despliegue. Línea base hasta el 2026-12-16:

| Empresa | Turnos | No disponible | Parcial | Plazo agotado por tools | Tools por turno LLM (p90) | Turnos con 4+ fichas | p50 / p90 LLM |
|---|---|---|---|---|---|---|---|
| MasVital | 133 | 30,1 % | 6,8 % | 9 | 3,57 (10,1) | 21 | 13,3 s / 24,5 s |
| MotoShop | 132 | 24,2 % | 6,8 % | 7 | 2,05 (6,4) | 0 | 11,8 s / 30,7 s |

Después del despliegue, la misma consulta suma columnas que antes no existían: tokens reales por turno, llamadas repetidas bloqueadas, topes aplicados, resultados recortados y cifras sin respaldo. Para ver la causa de cada falla del proveedor está la consulta comentada al final del archivo.

### 7.6 Validación en producción que quedó pendiente

La regla es validar en las dos empresas. El 2026-12-16 no se pudo: la sesión de la app en Chrome estaba cerrada (401) y el nodo de MasVital no respondía ni por el túnel (error 1033 de Cloudflare) ni por Radmin. Que MasVital tiene las tablas de la tool por lotes se apoya en el código de su pipeline (`masvitalData/pipeline/gold.py` crea `gold_alertas_quiebre` y `gold_mart_productos_dormidos`). Si faltaran, la tool responde igual y avisa en `campos_no_disponibles`.

---

## 8. Segunda tanda: archivos deterministas y temas nuevos (2026-12-16)

Sin commit, igual que la §7.

### 8.1 Qué dicen las respuestas guardadas en Supabase

Revisión de solo lectura de `agent_messages`: 265 turnos entre el 16 de septiembre y el 15 de diciembre.

**Pedidos de archivo: 4 en total, y ninguno salió bien.**

| Fecha | Empresa | Pedido | Qué pasó |
|---|---|---|---|
| 01-10 | MasVital | «pasamelos en un excel» (después de la lista para comprarle a un proveedor) | Adjuntó «inventario crítico», no la lista que vio el usuario |
| 12-10 | MotoShop | «excel con todos mis productos en inventario» | Adjuntó «inventario crítico», no todos los productos |
| 12-10 | MotoShop | «excel con todos mis proveedores que he comprado» | Sin archivo: 8 llamadas a `get_compras_periodo` |
| 30-11 | MasVital | «excel con TODOS LOS PRODUCTOS, nombre, proveedor (tercero) y cantidad disponible» | Proveedor caído, sin respuesta. Igual no existía una tool que lo resolviera |

**La pregunta más repetida no la resolvía el router.** «Voy a hacer una compra a X, ¿qué productos debería comprar?» apareció 9 veces: DISTRIOLAM, VITAD, WHY NOT, BIONATURALES, Sublime, Atmopel, entre otros. El modelo la resolvía con 5 o más tools.

**Temas que no aparecen nunca:** clientes, vendedores, punto de venta (POS) y estado del pipeline. Nadie los preguntó, así que no hay línea base de producción para ellos.

### 8.2 Qué datos existen por tema

Fuente: lectura del código de los dos pipelines y de las tools.

| Tema | MasVital | MotoShop | Límite |
|---|---|---|---|
| **Clientes (terceros que compran)** | Cada factura trae `nit_cliente` y `nombre_cliente` | Igual | La tabla `terceros` del ERP no se carga en DuckDB: no hay teléfono, correo, ciudad ni tipo de tercero. Los compradores se identifican solo por el NIT de la factura. Consumidor final (222222222, y 222222222222 en el POS) no se puede seguir |
| **Clientes recurrentes** | Se pueden calcular: facturas, primera y última compra por NIT | Igual | Ya existía la consulta (`/metrics/clientes`), pero ninguna tool del asistente la usaba |
| **Vendedores** | `nit_vendedor` vacío en ~99 % de las facturas | Vendedor en ~99,6 % (es obligatorio en el POS) | En MasVital el reparto por vendedor no es representativo: la tool sigue apagada |
| **POS / caja** | `get_cash_closure` = ventas del día por forma de pago | Igual, más `silver_fact_ventas_pagos` | El arqueo real (efectivo contado, diferencias) está en MySQL (`cajaarqueo`) y no en DuckDB. El asistente no puede responderlo |
| **Pipeline** | Historial en `masvital_pipeline_runs.duckdb`, más estado de frescura | `motoshop_pipeline_runs.duckdb` | Antes el asistente solo sabía la fecha de corte, no si la corrida falló |
| **Productos con proveedor** | El proveedor es el de la última compra. En el ERP `nit_proveedor` del producto está vacío | Igual | El stock de MasVital viene del inventario del ERP; el de MotoShop es una estimación (compras − ventas) |

### 8.3 Qué se hizo

**Decisiones deterministas de archivo** (`llm/export_queries.py`; entran solo si el router no resolvió la pregunta).

1. **«Pásamelo en Excel / PDF / Word»:** si el mensaje solo pide el archivo y no trae un tema propio, se repiten las consultas del turno anterior con los argumentos de su traza y se adjuntan, sin llamar al modelo.
   - «pasámelos segmentados por proveedor en excel» no entra, porque pide algo nuevo.
   - Si el turno anterior no dejó consultas exportables, decide el modelo, como antes.
2. **Listados completos con tool fija:**

| Pedido | Tool |
|---|---|
| Todos los productos, o productos con proveedor y cantidad | `get_listado_productos` |
| Todos mis proveedores | `get_proveedores_resumen` |
| Clientes (con «recurrentes», «frecuentes», «varias veces»: 2 o más compras) | `get_clientes_recurrentes` |
| Vendedores (solo MotoShop) | `get_vendedor_performance` |

**Router:** «Voy a hacer una compra a X, ¿qué debería comprar?» va directo a `get_productos_para_reponer` con el proveedor.

**Tools nuevas (en las dos empresas):**

- **`get_listado_productos`:** todos los productos (sin servicios) con proveedor de la última compra, stock, precio, ventas de la ventana, ABC y estado.
  - No incluye costo ni valor de inventario, igual que el catálogo actual: un Excel con el costo de todo es más exposición de la que existe hoy. Se puede agregar cuando exista el permiso de ver costos (diferido).
- **`get_proveedores_resumen`:** todos los proveedores del rango; el módulo Análisis cortaba en 10.
- **`get_clientes_recurrentes`:** clientes por NIT con compras, total, ticket, primera y última compra. Informa qué porcentaje de las ventas fue a consumidor final.
- **`get_estado_pipeline`:** últimas corridas (inicio, fin, estado, error) y fechas de corte. Si el historial no se puede leer, lo dice y da solo las fechas.

**Correcciones:**

- **`get_vendedor_performance`:**
  - antes sumaba facturas anuladas y duplicadas, y cortaba en 5 vendedores;
  - ahora usa solo facturas válidas, devuelve hasta 50, agrega el ticket promedio y avisa si más de la mitad de las ventas no tiene vendedor.
- **Cliente genérico:** el NIT de 12 dígitos 222222222222 (el que usan el POS y el ERP) contaba como un cliente real en el ranking de clientes. Ahora cuenta como no identificado, igual que 222222222. Esto también cambia `/metrics/clientes` del tablero.
- **Prompt:**
  - el cierre de caja ya no se describe como «arqueo»;
  - se aclara qué es un cliente (NIT de la factura, sin datos de contacto);
  - nueva línea de datos y pipeline;
  - vendedores en su propia línea, que solo aparece donde la tool está habilitada.

### 8.4 Antes y después

«Antes» es el código del asistente en `main` (`b00bcba0`). El commit de gastos `85fdde15`, posterior, no toca el asistente.

| Medida | Antes | Después |
|---|---|---|
| Pedidos de archivo reales (9 casos) | 2 de 9 (solo los 2 que deben ir al modelo) | 9 de 9 |
| Router con preguntas reales (37 casos, 4 nuevos de «voy a hacer una compra») | 26 de 37 | 37 de 37 |
| Router, casos de control | 18 de 19 | 19 de 19 |
| Tools: MasVital / MotoShop | 28 / 35 | 32 / 38 |
| Contexto fijo estimado por llamada al modelo: MasVital | 10.498 tokens | 11.456 (+9 %) |
| Contexto fijo estimado por llamada al modelo: MotoShop | 11.197 tokens | 11.948 (+7 %) |

**Lo que empeora:** cada llamada al modelo lleva ~700–950 tokens más por las 4 tools nuevas.

Se compensa en parte, porque los pedidos de archivo, «voy a hacer una compra a X» y los listados ya no usan el modelo. Si el costo importa más que cubrir estos temas, el paso siguiente es el ítem 9 pendiente: mandar solo las tools del dominio de la pregunta.

**Pruebas:**

- 28 pruebas nuevas en `tests/test_assistant_listados.py`. Incluyen una DuckDB real para clientes y vendedores, con facturas anuladas, duplicadas y los dos NIT genéricos.
- 9 casos de archivo y 4 de router en el conjunto dorado, que corren en `test_agent_quality.py`.
- 4 casos nuevos en vivo (l17–l20).
- Suite completa: las mismas 30 fallas y 11 errores preexistentes. Se ajustaron 2 pruebas por cambios intencionales: la lista de tools de MasVital, y que «pásamelo en Excel» ya no llama al modelo.

### 8.5 Qué puede responder ahora, por tema

| Tema | Puede | No puede (y lo dice) |
|---|---|---|
| Terceros / clientes | Quién compra más, quién vuelve, cada cuánto, primera y última compra, qué parte de las ventas es consumidor final | Datos de contacto, tipo de tercero, clientes que no dieron NIT |
| Productos / catálogo | Lista completa con proveedor y stock, en el chat o en Excel; ficha de un producto | Costo y valor en el listado completo (hasta que exista el permiso) |
| Proveedores | Todos los proveedores del período, con frecuencia y ventas de sus productos | Vínculo exacto entre las unidades compradas y las vendidas (se atribuye al último proveedor) |
| Vendedores | MotoShop: facturas, total y ticket por vendedor | MasVital: la factura casi nunca trae vendedor |
| POS / caja | Ventas del día por forma de pago y facturas grandes | Arqueo: efectivo contado, base, diferencias |
| Pipeline | Última corrida, si falló y con qué error, fechas de corte | Reintentar la corrida o diagnosticar el PC |

### 8.6 Validación con datos reales (2026-12-16, solo lectura)

Se usaron los endpoints de la app que ejecutan las mismas consultas que las tools nuevas: `/metrics/clientes`, `/metrics/product-analytics`, `/metrics/analisis-proveedores`, `/metrics/vendedores-summary` y `/admin/pipeline/runs`. Respondieron los nodos `masvital-local` y `motoshop-local`. Solo se miraron agregados; ningún nombre ni NIT.

**Clientes, último año**

| | MasVital | MotoShop |
|---|---|---|
| Facturas válidas | 4.990 | 2.694 |
| Facturas sin cliente identificado | 75,0 % | 95,4 % |
| Ventas sin cliente identificado | 60,5 % | 97,2 % |
| Clientes con NIT | 544 | 11 |
| Compraron 2 o más veces | 166 | 8 |
| Compraron 3 o más veces | 91 | 6 |
| Parte de las ventas que hacen los recurrentes | 26,0 % | 2,3 % |

- **MasVital:** el análisis de clientes tiene valor.
- **MotoShop:** casi nadie factura con NIT. La tool ahora lo advierte con fuerza cuando pasa del 90 %.
- El NIT 222222222222 no apareció en el último año en ninguno de los dos. El arreglo no cambia cifras hoy y evita el error si el POS empieza a usarlo.

**Productos, proveedores, vendedores y pipeline**

| | MasVital | MotoShop |
|---|---|---|
| Productos | 786 (6 servicios) | **6.659** |
| Con stock | 602 | 3.700 (en 5.200 leídos) |
| Con stock negativo | 3 | 60 en 5.200 leídos (es una estimación) |
| Sin proveedor | 11 | 85 en 5.200 leídos |
| Códigos con espacios o saltos de línea | 16 | 15 en 5.200 leídos |
| Proveedores con compras en el año | 64 (el módulo Análisis mostraba 10) | 29 (Análisis mostraba 10) |
| Ventas del top de vendedores sin vendedor asignado | 87,5 % | 0 % |
| Historial de corridas del pipeline | Al día: 10 de 10 exitosas, la última hoy a las 10:03 | **Parado el 28/11** (2 fallidas y 1 en «running»), aunque las ventas llegan al 16/12 |

En MotoShop la lectura de productos se cortó en 5.200 de 6.659 por el límite de peticiones de la app (429). Por eso esas cifras son parciales.

**Correcciones que salieron de esta validación**

1. **Listado de productos:** leía hasta 5.000 y entregaba 3.000, y MotoShop tiene 6.659.
   - Ahora lee todo en una sola consulta y entrega hasta 10.000. El tope por hoja del Excel subió de 5.000 a 10.000.
   - Prueba de carga con 6.700 filas: 1,9 s, 354 KB y ~42 MB de memoria en el pico.
   - Además avisa cuántos productos tienen stock negativo.
2. **Estado del pipeline:** si la última corrida registrada es anterior al corte de ventas, ya no responde «última corrida: …». Dice que los datos están al día y que el historial de corridas está atrasado.
3. **Clientes:** advertencia fuerte cuando más del 90 % de las ventas no tiene cliente identificado.
4. **Vendedores:** sigue apagada en MasVital, confirmado con el 87,5 % sin vendedor.

**Hallazgo aparte:** el historial de corridas del pipeline de MotoShop se quedó en el 28 de noviembre. La causa y la corrección están en §8.8.

### 8.7 Pendiente

1. `get_cohortes_clientes` probablemente falla en tiempo de ejecución: usa `INTERVAL '?' MONTH` con el marcador dentro del texto, y `mes_cohorte` es texto. El endpoint `/metrics/cohortes` del tablero sí responde: 27 filas en MasVital y 184 en MotoShop. No se tocó.
2. El cierre de caja marca su frescura siempre como «current».
3. Después del despliegue, confirmar que `/admin/pipeline/runs` de MotoShop muestra las corridas de hoy (ver §8.8).
4. El log de auto-pull que muestra el nodo de MotoShop (`/admin/etl/refresh/status`) termina el 11/12, aunque el nodo sí tiene el commit de hoy. No se investigó.

### 8.8 Historial de corridas de MotoShop parado desde el 28/11 (2026-12-16)

**Síntoma.** `/admin/pipeline/runs` del nodo de MotoShop termina en la corrida #42357 (28/11 12:32). Las ventas sí llegan al 16/12. El 71,5 % de éxito «en 30 días» se calcula sobre ese archivo congelado: son capturas del 16 al 28 de noviembre, y las 2 fallidas y el `run_all` en «running» son de los minutos en que se congeló.

**Evidencia en el nodo (solo lectura, `/admin/etl/refresh/status`):** el PC sigue registrando corridas en su archivo local y subiéndolas a R2. Por ejemplo, la #46318 de hoy a las 08:48, con «Upload a R2 completado» a las 09:06. El PC escribe bien; lo que no se actualiza es la copia que lee la API.

**Causa (reproducida en Windows).**
1. La API lee `out/motoshop_pipeline_runs.duckdb` y lo reemplaza con lo que baja de R2 mediante `publish_duckdb_snapshot`.
2. `/admin/data/status`, que el tablero consulta, abre ese archivo directamente con `get_shared_connection` antes de que exista ninguna publicación.
3. En Windows, un archivo abierto no se puede reemplazar. `tmp_path.replace(db_path)` falla con `PermissionError [WinError 5]`, la API sigue sirviendo el archivo viejo y lo vuelve a bajar de R2 cada minuto sin poder publicarlo.
4. En Linux (Render) no pasa, porque allí reemplazar un archivo abierto está permitido.
5. Tres pruebas que ya existían lo mostraban en Windows y se daban por «fallas de rutas de Windows»: dos en `test_sales_consistency.py` y `test_pipeline_runs_snapshot.py::test_pipeline_r2_publish_keeps_active_old_query_and_serves_new_snapshot`.

**Corrección** (`metrics/repo_duckdb.py`, `publish_duckdb_snapshot`; vale para todo archivo DuckDB que se publique):
- Si la conexión actual tiene abierto el archivo directamente, se retira antes de reemplazarlo. Se cierra en ese momento, o cuando termina su última consulta en curso.
- Si el reemplazo igual falla porque hay una consulta en curso, la versión nueva se sirve desde una copia privada y el archivo se pone al día en la siguiente publicación. Ya no queda congelado, y la descarga se da por hecha, así que deja de bajarse cada minuto.
- 3 pruebas nuevas en `tests/test_snapshot_publish_windows.py`. Simulan el bloqueo de Windows, así que también corren en Linux. Con el código anterior fallan las 3.
- Suite completa: de 30 fallas pasa a 27, sin fallas nuevas.

**Qué pasa al desplegar.** La API se reinicia, baja de R2 el historial vigente y lo publica aunque el tablero ya lo tenga abierto. El historial debería verse al día en el siguiente minuto.
