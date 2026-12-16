# Propuesta v4 del asistente, a partir del curso «Técnicas de IA aplicadas en modelos de lenguaje»

Fecha: 2026-12-16. Fuente: la carpeta del curso de la maestría (clases 1–9,
whitepapers de Google sobre LLM, prompt engineering y embeddings, la guía
técnica de agentes, los papers de chain-of-thought, y los proyectos taller1,
taller2, taller3 y OSINT Manuelita). Parte de la v3 descrita en
`asistente-v3-2026-12-16.md`.

## 1. Lo que el curso aporta y lo que no

La v3 ya cubre buena parte del temario aplicable: few-shot recuperados,
BM25 + fusión RRF, fragmentos por sección con metadatos, enrutamiento a un
modelo más fuerte, interruptores y una barrera de evaluación. Lo que el curso
agrega de verdad es **evaluación por capas** (guía de agentes, p. 50–51):

1. Pruebas de cada herramienta.
2. Trayectoria: ¿eligió la herramienta correcta con los argumentos correctos?
3. Resultado: ¿la respuesta está respaldada por los datos?
4. Monitoreo en producción.

La v3 mide bien la capa 2 en su primera mitad (la herramienta llega entre las
ofrecidas el 98–100 % de las veces) y casi nada de la capa 3: nada comprueba
que el texto final sea fiel a lo que devolvieron las herramientas.

No conviene traer al asistente:
- Bases vectoriales o índices ANN (HNSW, ScaNN): el corpus son cientos de
  fragmentos; BM25 + RRF ya funciona y un recorrido lineal alcanza.
- Embeddings locales: exigen torch y las PCs tienen ~4 GB de RAM.
- LangChain, LangGraph u otros orquestadores: el auto-pull de los nodos no
  instala paquetes y el loop propio ya hace lo necesario.
- Chain-of-thought en el modelo pequeño: los papers del curso muestran que la
  ganancia aparece en modelos grandes; en los pequeños sale razonamiento
  fluido pero equivocado.
- Multiagente, fine-tuning, GraphRAG, métricas BLEU/ROUGE.

Si algún día hay una clave de embeddings, bastaría con vectores precalculados
en DuckDB (`array_cosine_similarity`) como una lista más del RRF.

## 2. Propuestas v4, en orden

| # | Propuesta | Qué resuelve | Cómo medirlo | Esfuerzo |
|---|---|---|---|---|
| 1 | **Verificador de cifras.** Extraer del texto final montos, porcentajes y fechas y buscarlos en el JSON de las herramientas del turno (tolerando redondeo y derivadas simples: diferencia, variación %). Primero solo traza; después un reintento o anexar la tabla de la herramienta. | Respuestas con cifras inventadas o mal copiadas | % de cifras respaldadas por respuesta (ya existe `cifras_sin_respaldo` en la traza: se vuelve métrica de la barrera) | M |
| 2 | **Evaluación de trayectoria graduada.** Cada caso declara herramienta esperada (relevancia 2), aceptables (1) y argumentos clave (negocio, período, límite). | El 0,53 de «acierto en la primera herramienta» mezcla recuperación, elección del modelo y argumentos | recall@10, MRR, nDCG@5, precisión de argumentos, % respondido por ruta (router / modelo / respaldo) | S |
| 3 | **Pruebas de consistencia entre herramientas** y `metrica_id` del diccionario en cada salida. | Las 26 incoherencias (anuladas, «mes», stock, costo, base de ingresos) | Violaciones por negocio en DuckDB, sin modelo; 0 para pasar | M |
| 4 | **Reordenar las ~10 herramientas candidatas** (votos de ejemplos + señales del router), descripciones con «usar cuando / no usar cuando» para las parejas que se confunden, temperatura 0 al elegir herramienta. | Primera herramienta correcta solo 53 % | MRR, P@1, matriz de confusión por pareja | S–M |
| 5 | **Respuesta final estructurada** `{texto, cifras:[{valor, herramienta, campo}], periodo, negocio}` validada con Pydantic, con un reintento. | La respuesta final no se valida | % válidas al primer intento y tras reintento; tokens extra | M |
| 6 | **Sonda de salud del modelo** al arrancar y periódica, con paso al respaldo tras N fallos. | El nodo de MotoShop con la clave caída (401/402) pasa desapercibido | % de turnos servidos por el respaldo, por nodo | S |
| 7 | **Estado por campos para los seguimientos**: guardar herramienta, negocio, período y entidades de cada turno; es seguimiento solo si falta uno de esos campos y hay referencia implícita; si es ambiguo, preguntar. | Falsos positivos de la detección por reglas | Precisión y recall en un set multiturno etiquetado | M |
| 8 | **Casos desde producción y paráfrasis**: las 👎 y los turnos con planificador o reescritura pasan a ser casos; el modelo fuerte genera paráfrasis por herramienta y métrica en la PC de desarrollo, se revisan y se suben como texto. | Pocos ejemplos y ninguna recuperación semántica | recall@k sobre un conjunto de paráfrasis apartado | S–M |
| 9 | **Abstención y límites conocidos**: secciones de conocimiento con lo que no se puede responder (p. ej. 97 % de ventas anónimas en MotoShop), frase fija cuando las herramientas vienen vacías, texto recuperado marcado como «solo datos». | Respuestas inventadas cuando no hay datos | % de abstenciones correctas en casos no respondibles | S |
| 10 | **Juez offline con rúbrica**: el modelo fuerte contesta ítems sí/no con justificación sobre pregunta, salidas y respuesta. Calibrarlo contra 👍/👎 antes de usarlo en la barrera. | No se mide completitud ni relevancia | Tasa por criterio y acuerdo (kappa) con las calificaciones | M |

Menores: memoria de usuario destilada en pocos hechos (nunca cifras);
prefijo de prompt estable si el gateway cobra menos por caché; plantilla
«step-back» para los «¿por qué?» solo con el modelo fuerte.

Orden sugerido: 2 y 6 primero (baratos y destraban la medición), luego 1 y 9
(fidelidad), luego 3, 4, 5, 7, 8 y 10.

## 3. Patrones de los proyectos del curso

Reutilizables:
- `taller1/proyecto/results/agent_test_questions.csv`: casos con ruta
  esperada y propósito, incluidos los de «límite conocido» → plantilla para
  casos de abstención (propuesta 9).
- `taller1/proyecto/results/prompt_experiments.csv`: registro de cada cambio
  de prompt (versión, problema, ajuste, pregunta de validación) → enlazarlo
  con los ids de casos del harness.
- `proyecto-osint-manuelita/scripts/test_memoria_bloque4.py`: diálogo
  multiturno con herramienta esperada y `es_follow_up` por turno → base del
  set de la propuesta 7.
- `proyecto-osint-manuelita/scripts/test_agente_bloque3.py`: puntúa ruta y
  contenido por separado.

A evitar (son los mismos riesgos que la v3 debe vigilar):
- `taller1/proyecto/src/agent.py`: un `except Exception` esconde el fallo del
  agente y cae al router por regex, y el lote solo puntúa la ruta. En
  `agent_test_results.csv`, 31 de 33 respuestas dicen que vienen del
  respaldo, así que el «33/33» mide el regex, no al agente. Lección:
  puntuar por la ruta que realmente respondió.
- `proyecto-osint-manuelita/src/langchain_app/memory.py`: detecta
  seguimientos por subcadenas o por tener menos de 5 palabras, el mismo
  patrón de falsos positivos de la v3.
- `proyecto-osint-manuelita/scripts/test_20_preguntas.py`: cuenta como «OK»
  cualquier respuesta sin excepción.

## 4. Cruces con el taller 3 de la maestría

- Fase 5 (`/chat`, `/healthz`, salida con Pydantic): es el diseño de las
  propuestas 5 y 6.
- Fase 7 (t-SNE): el mismo cuaderno sirve para las trazas del asistente,
  coloreadas por herramienta y por 👍/👎, para ver grupos de fallos.
- Fase 8 (informe): las propuestas 1, 2 y 9 dan una sección de evaluación
  defendible para el criterio «sin alucinaciones».
