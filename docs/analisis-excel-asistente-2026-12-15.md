# Análisis · Generación de archivos Excel del asistente (agente RAG)

**Fecha:** 2026-12-15
**Alcance:** `motoshop-app/api/src/motoshop_api/llm/` (agente), `reports/` (generador, almacenamiento, descarga), `frontfambus/components/chat/` (tarjeta de reporte).
**Método:** lectura del código + pruebas locales con el `.venv` de la API (enrutamiento real de frases y archivos `.xlsx` generados e inspeccionados con openpyxl).
**No validado con datos reales:** la sesión de Chrome en `app.fragloesja.uk` no estaba iniciada (401). El error de conteo de facturas (§2.3) está demostrado por construcción del SQL; falta medir su tamaño real en MasVital y MotoShop.

---

## 0. Resumen ejecutivo

1. **Hoy el asistente no genera Excel dinámicos: tiene 4 plantillas fijas** (`ventas_resumen`, `top_productos`, `inventario_critico`, `productos_dormidos`), de las cuales **2 son idénticas**, con un tope de **100 filas** y sin filtros (ni proveedor, ni vendedor, ni bodega, ni línea, ni cliente).
2. **Casi la mitad de los pedidos explícitos de Excel nunca llegan al generador.** El enrutador determinista responde antes que el LLM y contesta en texto, sin archivo: 6 de 14 frases probadas («pasame en excel los 10 más vendidos de noviembre», «exportame a excel las compras de noviembre», «quiero un excel del cierre de caja de hoy»…).
3. **El Excel sale con datos y formatos incorrectos:** facturas infladas y ticket promedio subestimado, cantidades y días con signo `$`, filas TOTAL que suman días y mezclan unidades, y la columna A con 95 caracteres de ancho.
4. **No puede exportar lo que acaba de mostrar en el chat.** El generador vuelve a consultar con su SQL fijo; no recibe los datos de las otras 34 tools. «Pásamelo en Excel» después de una respuesta casi nunca da el mismo contenido.
5. **No sabe decir qué no puede hacer.** Cambia en silencio un tipo de reporte inválido por `top_productos`, un formato inválido por Excel y un límite alto por 100, sin avisar. El prompt promete «generación de archivos Excel, PDF o Word» sin límites, así que el modelo tiende a sustituir el pedido por la plantilla más parecida.
6. **Hay huecos de permisos:** un usuario con solo el dominio de inventario puede exportar ventas, y el asistente no aplica el ajuste «margen por rol» (`ve_margen`).

**Propuesta:** respetar ADR-0025 (el LLM nunca escribe SQL) y construir tres capas: (1) **exportar cualquier respuesta** volviendo a ejecutar las tool calls del turno; (2) **constructor de reportes sobre un catálogo semántico tipado** (datasets, dimensiones, medidas y filtros en listas blancas, con grano y aditividad declarados); (3) **motor de Excel v2** con tipos, tablas, fórmulas, hoja de notas y un **manifiesto de capacidades** que devuelve rechazos con motivo y alternativas.

---

## 1. Cómo funciona hoy

```
Mensaje del usuario (≤ 500 caracteres)
   │
   ├─► Enrutador determinista (qa_chat.py:1257-1300)
   │     catálogo ABC · top compras · top ventas · compras del período · auditoría de compras
   │     · compra planeada · reposición · cierre de caja · vencimientos · módulo Análisis
   │     └─► si coincide: ejecuta la tool, responde EN TEXTO, attachments=[]   ← (qa_chat.py:1381)
   │
   └─► LLM (deepseek-v4-flash por OpenCode Go; respaldo Qwen2.5-72B), hasta 8 iteraciones, 60 s
         └─► generate_report(format, report_type∈{4}, period, date_from, date_to, limit≤100)
               ├─ SQL fijo sobre gold_mart_ventas_diarias_sku / gold_alertas_quiebre / gold_mart_productos_dormidos
               ├─ ReportData(columns, rows, summary_metrics como TEXTO)
               ├─ generate_excel(): 1 hoja, formato decidido por el nombre de la columna
               └─ ReportStorage: disco local out/reports, TTL 24 h, /api/reports/download/{id}
```

Archivos clave:

| Pieza | Ubicación |
|---|---|
| Tool `generate_report` | `llm/tools.py:3563-3778`, schema en `llm/tools.py:4507-4566` |
| Generador Excel/PDF/Word | `reports/generator.py:48-162` (Excel) |
| Almacenamiento y TTL | `reports/storage.py` |
| Descarga autenticada | `reports/router.py` |
| Intención de archivo | `llm/qa_chat.py:47` (`_FILE_INTENT`), `:551`, `:1469`, `:1511` |
| Prompt del sistema | `llm/qa_chat.py:311-430` |
| Permisos por dominio | `auth/module_access.py:60` |
| Tarjeta de descarga | `frontfambus/components/chat/AssistantMessage.tsx:72` |

---

## 2. Hallazgos

Severidad: **Alta** = el usuario recibe algo incorrecto o no recibe el archivo. **Media** = archivo poco útil o frágil. **Baja** = pulido.

### 2.1 Enrutamiento: pedidos de Excel respondidos en texto (Alta, verificado)

El enrutador determinista no mira la intención de archivo. Si la frase coincide con una consulta conocida, ejecuta la tool, responde en texto y devuelve `attachments=[]`. Probé el enrutamiento real con el `.venv` de la API (corte simulado 2026-12-14):

| Frase | ¿Intención de archivo? | Ruta real | Resultado |
|---|---|---|---|
| pasame en excel los 10 productos mas vendidos de noviembre | sí | `get_top_productos_periodo` | texto, sin archivo |
| exportame a excel las compras de noviembre | sí | `get_compras_periodo` | texto, sin archivo |
| dame un excel con el top 10 de compras de octubre | sí | `get_top_compras_periodos` | texto, sin archivo |
| quiero un excel del cierre de caja de hoy | sí | `get_cash_closure` | texto, sin archivo |
| excel con los productos categoria A | sí | `get_productos_catalogo` | texto, sin archivo |
| excel de ventas por proveedor de noviembre | sí | `get_analisis_modulo` | texto, sin archivo |
| excel de los productos que hay que reponer | sí | LLM | no hay plantilla de reposición |
| excel de los productos por vencer | sí | LLM | no hay plantilla de vencimientos |
| pasame el inventario completo en excel | sí | LLM | máximo 100 filas, solo «crítico» |
| hazme un excel con las ventas por vendedor de noviembre | sí | LLM | no hay dimensión vendedor |
| mandame la hoja de calculo de ventas de la semana | **no** | LLM | «hoja de cálculo» no se detecta |
| generame un informe de clientes | **no** | LLM | ni intención ni plantilla |

Detección de intención (`_FILE_INTENT`, búsqueda de subcadenas):
- **Falsos negativos:** «hoja de cálculo», «xlsx», «csv», «bájame», «tabla para descargar».
- **Falsos positivos:** «descarg» también coincide con «¿cuándo se descargó la mercancía?».

### 2.2 Capacidad: plantillas fijas, no dinámicas (Alta)

- **4 tipos de reporte, 2 idénticos:** `ventas_resumen` y `top_productos` entran a la misma rama (`tools.py:3630`). No existe un «resumen de ventas» real (serie diaria o mensual).
- **Sin dimensiones ni filtros:** no se puede pedir por proveedor, vendedor, bodega, línea, grupo, cliente, forma de pago ni producto, aunque esos campos existen en Silver (`nit_vendedor`, `nombre_vendedor`, `nombre_cliente`, `cod_formapago`, `cod_linea`, `nombre_linea`, `cod_bodega`, `nit_proveedor`, `costo_producto`, `iva_valor`, `descuento_valor`…).
- **Tope de 100 filas** (`limit = max(5, min(limit, 100))`, `tools.py:3597`), sin avisar al usuario ni decirle cuántas filas quedaron fuera.
- **No exporta lo que muestran las otras tools:** compras, cierre de caja, reposición, catálogo ABC, Análisis (balance, proveedores, horas pico), auditoría de compras, vencimientos, detalle de producto, clientes, vendedores. `generate_report` no recibe datos; vuelve a consultar con su SQL fijo.
- **No hay seguimiento («pásamelo en Excel»):** solo se guardan los nombres de las tools usadas (`tools_used`), no sus argumentos, y el historial se compacta (`compact_assistant_history_content`). En el turno siguiente el modelo ya no tiene los datos ni la forma de reproducirlos.
- **Una sola hoja, sin gráficos ni tablas cruzadas.**
- **Inventario y dormidos ignoran fechas** (correcto, son fotos al corte), pero el título de hoja y el nombre del archivo no lo dejan claro.

### 2.3 Datos incorrectos dentro del Excel (Alta)

| Problema | Evidencia | Efecto |
|---|---|---|
| **Facturas infladas.** KPI «Total Facturas» = `SUM(num_facturas)` sobre `gold_mart_ventas_diarias_sku` | El mart guarda `COUNT(DISTINCT num_documento)` **por día × SKU × bodega** (`pipeline/gold.py:21`); al sumar entre SKUs, una factura con 5 productos cuenta 5 veces | «Total Facturas» inflado y «Ticket Promedio» subestimado. El chat (`get_kpis_month`) usa Silver primero y da **otro número** para el mismo mes. Mismo patrón en `compare_periods` (`tools.py:1539`) |
| **Cantidades con signo $.** Si el valor es `float`, se aplica `$#,##0` | Probado: «Cantidad Vendida 12 → $12», «Stock Actual», «Demanda Predicha» | El usuario lee unidades como pesos |
| **«Días sin Venta» con signo $.** La heurística busca «venta» en el nombre de la columna | Probado: `(120, '$#,##0')` | «$120» en lugar de «120 días» |
| **TOTAL sin sentido.** Suma todas las columnas numéricas | Probado: suma «Días Quiebre» (3+7=10), «Días sin Venta» (420) y stock de SKUs distintos | Totales engañosos |
| **Mezcla de unidades.** TOTAL de «Cantidad Vendida» suma gramos con unidades | Contradice la regla del propio prompt (`qa_chat.py:397`) | Crítico en MasVital (presentaciones por gramo o libra) |
| **TOTAL sin formato $ en «Total Facturado (COP)»** | El nombre no contiene «valor» ni «venta» | Formato inconsistente entre filas y total |
| **Corte distinto al del chat.** La ventana se calcula con `MAX(business_date)` del mart Gold | El chat ancla «hoy» y «mes» al corte válido de Silver | Período del Excel ≠ período que dice el chat |

### 2.4 Formato y usabilidad del archivo (Media, verificado)

- **Columna A de 95 de ancho:** el autoajuste recorre también el título y el subtítulo (`generator.py:151-158`), así que la columna «Código SKU» queda enorme y la tabla se sale de la pantalla.
- **No es una tabla de Excel:** sin `ListObject`, sin autofiltro y sin inmovilizar encabezados.
- **Totales escritos como números fijos** (no fórmulas `=SUBTOTAL(109;…)`): no se recalculan al filtrar ni al editar.
- **KPIs guardados como texto** («$295.000 COP»): no se puede calcular con ellos.
- **Sin hoja de notas:** no queda escrito el corte por dominio, los filtros, las fuentes, las advertencias, si hubo truncamiento, ni quién generó el archivo.
- **Fechas como texto** en el subtítulo; ninguna columna de fecha tipada.
- **Nombre de hoja recortado** («Reporte de Ventas y Productos »), igual en los 4 tipos.

### 2.5 Robustez (Media, verificado)

- **Caracteres de control del ERP rompen el reporte entero:** `IllegalCharacterError` (por ejemplo `\x0b`). SgHermes ya demostró datos sucios (memoria #623: `codprod` con saltos de línea). El usuario recibe «Tool execution failed» y el modelo improvisa la respuesta.
- **Inyección de fórmulas:** un texto que empieza con `=` se guarda como fórmula (probado con `=HYPERLINK(...)`). Riesgo bajo hoy (nombres de productos), pero alto con exportación dinámica (nombres de clientes, observaciones).
- **Títulos de hoja:** `:` `/` `[` `]` `*` `?` lanzan `ValueError`. Hoy los títulos son fijos; con títulos dinámicos del LLM fallaría.
- **Memoria:** openpyxl en modo normal guarda todo el libro en RAM. El nodo de MasVital vive con unos 4 GB (memoria `masvital-pc-performance`). Con exportaciones grandes hace falta escribir en streaming (`write_only` o `xlsxwriter` con `constant_memory`).

### 2.6 Seguridad y permisos (Alta) — **DIFERIDO por decisión del usuario (2026-12-15)**

> Se dejan pendientes hasta que la estructura de reportes (catálogo y exportación) esté sólida, para que la regla no genere problemas ahora. No forman parte de la Fase 0. Retomar antes de habilitar el constructor dinámico (Fase 2), porque ese constructor amplía la exposición.

- **Exportar ventas sin permiso de ventas.** `generate_report` se habilita si el usuario tiene **cualquiera** de `sales`, `inventory`, `dormant_products` o `alerts` (`module_access.py:60`), pero la tool no revisa qué `report_type` pide. Un usuario con solo inventario puede pedir `ventas_resumen` y descargar ventas.
- **«Margen por rol» no aplica al asistente.** `ve_margen` y `MargenPorRolMiddleware` solo cubren los 4 endpoints de Ventas. `llm/` no los menciona, y tools como `get_producto_detalle` devuelven `costo`, `margen_unitario` y `margen_porcentaje`. Un Vendedor con el margen oculto lo ve preguntándole al asistente. **Cualquier exportación dinámica multiplicaría esta fuga.**

### 2.7 Entrega y almacenamiento (Media)

- **Descarga en 403 después de un reinicio.** Al reconstruir el registro desde el disco, `user_id="unknown"` (`storage.py:131`) y la comprobación de dueño falla (`router.py:77`). Fallar cerrado es intencional (R2 de openspec), pero la tarjeta del chat sigue mostrando «Descargar» y el usuario recibe «No tenés acceso a este reporte». Los nodos se reinician con frecuencia (auto-pull).
- **Disco local del nodo:** si la descarga la atiende otro nodo (Render de respaldo o un proxy entre nodos), da 404.
- **Un reporte vencido no se puede regenerar:** no se guarda la especificación, solo el archivo. La tarjeta dice «Pedilo de nuevo en el chat».
- **La tarjeta no muestra filas exportadas ni truncamiento:** `records_count` va al LLM pero no a la interfaz.

### 2.8 «No sabe qué no puede hacer» (Alta)

- **Sustitución silenciosa:** `report_type` inválido → `top_productos`; formato inválido → `excel`; `period` desconocido → `month`; `limit` → 5..100. Nada se le informa al usuario.
- **El prompt promete de más:** «Reportes: generación de archivos Excel, PDF o Word cuando el usuario lo pida explícitamente» (`qa_chat.py:354`), sin decir qué reportes existen. Ante «excel de ventas por vendedor», lo esperable es que el modelo entregue el top de productos y lo narre como si respondiera (no lo comprobé con el LLM en vivo).
- **Errores genéricos:** cualquier excepción vuelve como `"Tool execution failed"`, así que el modelo no puede explicar ni corregir.
- **No hay manifiesto de capacidades** por empresa y usuario. MasVital no tiene `get_alerts_by_urgency`, `compare_periods`, `get_vendedor_performance`, ABC/XYZ ni cohortes; MotoShop no tiene vencimientos. **MasVital no construye `silver_fact_ventas_devoluciones`.** Nada de esto se le dice al modelo en el contexto de reportes.
- **Límite de 500 caracteres** por mensaje: un pedido como «quiero un Excel con 3 hojas: …» no cabe.

### 2.9 RAG documental (`search_business_knowledge`), de paso (Baja)

- `retrieval.py:105-120` mezcla la similitud coseno de pgvector (0..1) con el `ts_rank` de FTS (otra escala) y ordena por el puntaje crudo. Conviene **Reciprocal Rank Fusion** (RRF, k≈60), que no depende de la escala.
- Si falta la clave de embeddings, la búsqueda cae en silencio a solo FTS; conviene reportarlo en `sources[].status`.
- No afecta los Excel, pero el manifiesto de capacidades (§3.4) **no** debe vivir en el RAG: tiene que ser código, determinista y por empresa.

### 2.10 Pruebas

`tests/test_reports.py` (21 tests) comprueba que el `.xlsx` abre, el almacenamiento y la descarga, pero **no**: formatos por tipo de columna, totales, anchos, enrutamiento de frases con intención de archivo, permisos por `report_type`, datos sucios ni límites. Por eso ninguno de los bugs de §2.3-2.5 hace fallar la suite.

---

## 3. Arquitectura propuesta

Principio: **ADR-0025 sigue vigente.** El LLM no escribe SQL; llena especificaciones tipadas que el servidor valida contra listas blancas y compila a SQL parametrizado. Esto es una «capa semántica» pequeña: tools tipadas, pero componibles.

### 3.1 Capa 1 · Exportar cualquier respuesta (mayor impacto, menor riesgo)

1. **Guardar las tool calls de cada turno** (nombre + argumentos validados) en los metadatos del mensaje del asistente, además de `tools_used`. Incluye las rutas deterministas.
2. **Nueva tool `exportar_respuesta(formato, turno="ultimo", hojas=None)`:** vuelve a ejecutar esas tool calls con los mismos argumentos (con datos frescos, sin depender del texto compactado) y convierte cada resultado en tablas.
3. **Adaptadores resultado → tabla:** uno genérico (detecta listas de diccionarios y tipifica columnas por nombre de campo con un diccionario central: `valor_*`, `total_*`, `costo*` → dinero; `cantidad*`, `stock*`, `unidades` → cantidad con unidad; `dias_*` → entero; `*_pct`, `porcentaje*` → %; `fecha*`, `business_date` → fecha) y adaptadores explícitos para las ~10 tools más usadas (top ventas, compras del período, cierre de caja, reposición, catálogo ABC, Análisis, inventario overview, auditoría de compras, vencimientos, detalle de compra).
4. **Rutas deterministas + archivo:** si `_explicit_file_request(message)` es verdadero y hay ruta determinista, se ejecuta la tool, se exporta su resultado y se responde con texto + adjunto, **sin LLM** (rápido, barato y exacto).

Con esto, **todo lo que el asistente sabe responder en el chat se puede exportar** (35 tools) sin escribir 35 plantillas.

### 3.2 Capa 2 · Constructor de reportes sobre catálogo semántico

Una tool `construir_reporte(spec)` para pedidos que ninguna tool cubre («ventas por vendedor y mes de 2026 con margen», «compras por proveedor y línea del trimestre», «inventario por bodega valorizado»).

**Catálogo (código, no prompt):** cada dataset declara dominio, fuente, **grano**, corte, dimensiones, medidas (con tipo y **aditividad**), filtros permitidos y lo que **no** está disponible por empresa.

```python
DATASETS = {
  "ventas_lineas": Dataset(
    dominio="sales", grano="línea de factura",
    fuente="silver_fact_ventas_detalle ⋈ silver_fact_ventas ⋈ silver_dim_producto",
    corte="silver_fact_ventas",
    dimensiones={
      "dia": Dim("fv.business_date", tipo="fecha"),
      "mes": Dim("date_trunc('month', fv.business_date)", tipo="mes"),
      "producto": Dim("fvd.cod_producto", etiqueta="dp.nombre_producto"),
      "linea": Dim("dp.cod_linea", etiqueta="dp.nombre_linea"),
      "proveedor": Dim(...), "bodega": Dim(...), "vendedor": Dim(...), "cliente": Dim(...),
    },
    medidas={
      "unidades":   Medida("SUM(fvd.cantidad)", tipo="cantidad", aditiva=True, misma_unidad=True),
      "ventas":     Medida("SUM(fvd.total_detalle)", tipo="dinero", aditiva=True),
      "facturas":   Medida("COUNT(DISTINCT fv.num_documento||'-'||fv.cod_clase)", tipo="entero", aditiva=False),
      "ticket":     Medida("ventas / facturas", tipo="dinero", aditiva=False),
      "costo":      Medida(..., tipo="dinero", requiere="ve_margen"),
      "utilidad":   Medida(..., tipo="dinero", requiere="ve_margen"),
      "margen_pct": Medida(..., tipo="pct", aditiva=False, requiere="ve_margen"),
    },
    no_disponible={
      "devoluciones": {"masvital": "MasVital no extrae devoluciones de venta"},
    },
  ),
  "ventas_facturas": ...,      # grano factura: fecha, vendedor, cliente, forma de pago
  "compras_lineas": ...,       # silver_fact_compras_detalle: proveedor, producto, línea
  "inventario_actual": ...,    # producto × bodega: stock, valor, cobertura, ABC
  "alertas_quiebre": ..., "dormidos": ...,
  "gastos": ...,               # Supabase, dominio expenses
  "vencimientos": ...,         # Supabase, solo MasVital
}
```

Declarar el **grano** y la **aditividad** evita por diseño el bug de §2.3: el compilador no deja sumar una medida no aditiva ni mezclar granos, y `misma_unidad=True` obliga a agrupar o separar por unidad de medida.

**Especificación que llena el LLM** (plana, con enums, para que la siga bien un modelo «flash»):

```json
{
  "formato": "excel",
  "titulo": "Ventas por vendedor y mes 2026",
  "hojas": [{
    "nombre": "Ventas x vendedor",
    "dataset": "ventas_lineas",
    "dimensiones": ["vendedor", "mes"],
    "medidas": ["ventas", "unidades", "facturas", "ticket"],
    "filtros": [{"campo": "linea", "op": "en", "valores": ["LUBRICANTES"]}],
    "desde": "2026-01-01", "hasta": "corte",
    "orden": [{"campo": "ventas", "dir": "desc"}],
    "limite": 5000,
    "cruzar": {"filas": "vendedor", "columnas": "mes", "valor": "ventas"},
    "grafico": "barras"
  }]
}
```

**Compilación:** columnas y expresiones salen solo del catálogo; los valores de los filtros van como parámetros. Las tablas cruzadas usan `PIVOT` de DuckDB. La búsqueda difusa de proveedor o producto reutiliza `search_products` y el matcher de proveedores ya existente.

**Validación con errores útiles** (el bucle de 8 iteraciones deja que el modelo se corrija):

```json
{"status": "no_soportado", "codigo": "MEDIDA_NO_DISPONIBLE",
 "pedido": "margen por cliente",
 "motivo": "Tu rol no tiene habilitado ver costo ni margen.",
 "alternativas": ["ventas por cliente", "unidades por cliente"]}
```

**Vista previa para pedidos grandes o ambiguos:** si la estimación supera N filas, hay más de 3 hojas o algún campo se resolvió por aproximación, primero se responde «Voy a generar 2 hojas: …, ~4.300 filas, período …, ¿confirmo?».

### 3.3 Capa 3 · Motor de Excel v2 (`reports/excel_v2.py`)

Entrada: `Workbook(hojas=[Tabla(columnas=[Columna(nombre, tipo, unidad, aditiva)], filas, kpis tipados, notas)])`. **El tipo de cada columna viaja explícito; nada de heurísticas por nombre.**

- Tipos → formatos: dinero `"$" #,##0`; cantidad `#,##0.##` (con unidad en el encabezado si es homogénea); entero `#,##0`; porcentaje `0.0%`; fecha `dd/mm/yyyy` como fecha real; texto.
- **Tabla de Excel** (`openpyxl.worksheet.table.Table`) con estilo, autofiltro, encabezado inmovilizado y bandas.
- **Totales** solo en columnas aditivas (dinero; cantidad solo si la unidad es homogénea). Los promedios se calculan como cociente de totales, no como suma de promedios.
  - *Implementado en la Fase 0 como valores fijos calculados en Python, no como `=SUBTOTAL`.* openpyxl no calcula fórmulas, y los visores del celular muestran vacía una fórmula sin valor guardado. Para tener `SUBTOTAL` con valor guardado haría falta `xlsxwriter`, una dependencia nueva que el auto-pull instalaría en los PCs con poca RAM. Queda como decisión abierta.
- Anchos calculados **solo con las celdas de la tabla**, con tope (~50); el título se combina sobre el ancho de la tabla.
- KPIs como números con formato, no como texto.
- **Hoja «Acerca de este reporte»:** empresa, usuario, fecha de generación, especificación legible, cortes por dominio (`get_data_freshness`), filtros, filas exportadas y truncadas, fuentes y advertencias (stock reconstruido, unidades mixtas, gastos `unavailable`, etc.).
- Gráficos nativos opcionales (`BarChart` y `LineChart` de openpyxl) para series temporales y top N.
- Formato condicional: barras de datos en valores, colores por urgencia.
- Saneamiento central: quitar caracteres ilegales (`openpyxl.cell.cell.ILLEGAL_CHARACTERS_RE`), `strip()` de códigos (lección de `codprod`), forzar tipo texto en celdas que empiezan con `= + - @`, y nombres de hoja válidos, únicos y de ≤31 caracteres.
- **Volumen:** más de ~10.000 filas → modo `write_only` (o `xlsxwriter` con `constant_memory`); tope duro configurable (sugerido 50.000) con aviso explícito; generación fuera del event loop y con su propio presupuesto de tiempo.
- PDF y Word reutilizan la misma estructura tipada (sin heurísticas de nombre).

### 3.4 Capa 4 · Capacidades y rechazos explícitos

- **Manifiesto** generado desde el catálogo + `tenants.yaml` + dominios del usuario + `ve_margen`: qué datasets, dimensiones, medidas y formatos hay, cuántas filas como máximo, y qué **no** está disponible y por qué.
  - Al prompt va un resumen compacto («Puedo exportar: … · No puedo: …»).
  - La tool `capacidades_reportes()` devuelve el detalle para preguntas como «¿qué reportes podés hacer?».
- **Contrato de respuesta:** `ok` | `parcial` (generado con advertencias: truncado, unidades mixtas, dominio faltante) | `no_soportado` (código + motivo + alternativas) | `necesita_aclaracion`.
- Códigos de motivo: `DATO_NO_EXISTE`, `SIN_PERMISO`, `NO_HABILITADO_EMPRESA`, `FUERA_DE_CORTE`, `MEZCLA_DE_UNIDADES`, `DEMASIADAS_FILAS`, `OPERACION_NO_SOPORTADA`, `AMBIGUO`.
- **Prohibido coercionar en silencio:** todo valor inválido vuelve como error con la lista de valores válidos.
- Regla de prompt: «Si una exportación devuelve `no_soportado`, decilo con el motivo y ofrecé las alternativas; no la sustituyas por otro reporte».

### 3.5 Capa 5 · Almacenamiento y entrega

- Guardar en **Supabase Storage privado** (como `pos-comprobantes`) + tabla `assistant_reports` (id, tenant, usuario, spec, filas, tamaño, `created_at`, `expires_at`, `ruta_storage`). Esto sobrevive reinicios y nodos y conserva el dueño.
- **Regenerar:** el reporte vencido se vuelve a construir desde su especificación con datos frescos. La tarjeta pasa de «Pedilo de nuevo» a un botón «Regenerar».
- La tarjeta muestra filas, hojas, período, corte y si hubo truncamiento.
- Si se mantiene el disco local: codificar el hash del usuario en el nombre del archivo para no perder el dueño al reiniciar.

---

## 4. Lo que el asistente NO podrá hacer (y cómo debe decirlo)

| Pedido | Respuesta correcta | Motivo |
|---|---|---|
| Stock histórico exacto a una fecha pasada | «Puedo darte el stock reconstruido desde compras y ventas, con esta advertencia…» | No hay snapshots contables históricos |
| Pronóstico de unidades por SKU | «El pronóstico es de ingresos globales y de demanda por categoría» | Así está modelado `gold_forecast_categoria` |
| Costo, utilidad o margen si el rol no los ve | Rechazo `SIN_PERMISO` + ventas y unidades como alternativa | `ve_margen` |
| Devoluciones de venta en MasVital | `DATO_NO_EXISTE` | El pipeline de MasVital no las extrae |
| Vencimientos en MotoShop / alertas de quiebre, cohortes o ABC-XYZ en MasVital | `NO_HABILITADO_EMPRESA` | `tenants.yaml` |
| Datos posteriores al corte | Generar hasta el corte y decirlo | `FUERA_DE_CORTE`; si el PC está apagado, el respaldo de Render puede estar atrasado |
| Sumar unidades de presentaciones distintas | Separar por unidad o pedir un SKU | `MEZCLA_DE_UNIDADES` |
| Más filas que el tope | Exportar hasta el tope y ofrecer dividir por período o filtro | `DEMASIADAS_FILAS` |
| Tabla dinámica nativa de Excel, macros | Ofrecer tabla cruzada calculada + autofiltro | openpyxl no crea pivot tables nativas ni macros |
| Leer o editar un Excel que sube el usuario | `OPERACION_NO_SOPORTADA` | El chat no recibe archivos |
| Enviar el Excel por correo o programarlo | `OPERACION_NO_SOPORTADA` (posible fase futura sobre el cron del briefing) | No existe hoy |
| Campos que no se extraen del ERP (p. ej., datos de contacto no sincronizados) | `DATO_NO_EXISTE` | No están en Silver |

---

## 5. Plan por fases

| Fase | Contenido | Tamaño | Prioridad |
|---|---|---|---|
| **0 · Correcciones** | (a) Rutas deterministas + intención de archivo → exportar su resultado; (b) facturas desde Silver distintas (`num_documento‖cod_clase`) en `generate_report` y `compare_periods`; (c) tipos explícitos de columna, anchos solo de la tabla, totales solo aditivos y en fórmula, tabla + filtro + inmovilizar encabezado; (d) saneamiento de caracteres, fórmulas y nombres de hoja; ~~(e) permiso por `report_type` y `ve_margen` en las tools del asistente~~ **diferido, ver §2.6**; (f) sin coerción silenciosa y con `total_disponible` / `truncado`; (g) fusionar `ventas_resumen` / `top_productos` o convertir `ventas_resumen` en serie temporal; (h) ampliar `_FILE_INTENT` con regex y límites de palabra | S–M | **P0** |
| **1 · Exportar lo visto** | Persistir tool calls con argumentos; `exportar_respuesta`; adaptador genérico + 10 adaptadores; hoja de notas | M | **P1** |
| **2 · Constructor** | Catálogo semántico (8–10 datasets), compilador SQL con listas blancas y `PIVOT`, `construir_reporte`, manifiesto, contrato de rechazos, vista previa, varias hojas y gráficos | L | **P1–P2** |
| **3 · Entrega** | Supabase Storage + `assistant_reports`, regenerar, tarjeta enriquecida, streaming para archivos grandes, límite de mensaje a ~1.500 caracteres | M | P2 |
| **4 · Evaluaciones** | Conjunto dorado (abajo) en CI para ambas empresas | M | Transversal |

Orden sugerido: Fase 0 completa antes de abrir la Fase 1. La Fase 1 ya cubre la mayoría de los pedidos reales; la Fase 2 cubre el resto.

### Estado de la Fase 0 (2026-12-15, sin commit)

Hecho, sin la parte de seguridad (e):

- **(a) Rutas deterministas con pedido de archivo:** ahora adjuntan su resultado. `reports/tool_export.py` convierte el resultado de cualquier tool de consulta en hojas tipadas. En el camino del LLM, si el usuario pidió archivo y el agente respondió con tools de consulta sin `generate_report`, el sistema adjunta esos mismos datos.
  - Esto adelanta una parte de la Fase 1: el adaptador genérico, solo dentro del mismo turno.
- **(b) Facturas:** se cuentan desde Silver como `num_documento‖cod_clase` distintos, sin anuladas ni S16. Aplica en `generate_report` y `compare_periods`. Si Silver falla, se usa la suma del mart y se muestra una advertencia.
- **(c)(d) Generador nuevo:**
  - Columnas tipadas y KPIs numéricos.
  - Tabla de Excel con filtro y encabezado inmovilizado.
  - Total solo en columnas aditivas, como valor fijo.
  - Anchos calculados con la tabla.
  - Saneamiento de caracteres de control, fórmulas y nombres de hoja.
  - Hoja «Acerca de este reporte».
- **(f) Sin sustitución silenciosa:** un formato, tipo o período inválido devuelve error con la lista de valores válidos. Se informan `total_disponible`, `truncado` y `advertencias`, con tope de 2.000 filas en Excel y 200 en PDF/Word.
- **(g) `ventas_resumen`:** ahora es una serie por día (por mes si el rango pasa de 62 días) con una hoja «Top productos». `top_productos` muestra la unidad, la participación y la cantidad sin total cuando las unidades son mixtas.
- **(h) Intención de archivo:** regex sin tildes y con límites de palabra. Reconoce «hoja de cálculo», «bájamelo», «descargá», «exportame», CSV, etc.; «se descargó la mercancía» o «bajar el precio» no cuentan. El formato pedido (Excel, PDF o Word) se respeta.
- **Pruebas:** `tests/test_reports_excel_v2.py`, 39 casos con una base DuckDB sintética. La suite completa no tiene fallas nuevas.

Pendiente: validar con datos reales de las dos empresas (requiere sesión), (e) permisos, CSV como formato propio (hoy «csv» se entrega como Excel) y el resto de la Fase 1 (exportar respuestas de turnos anteriores).

---

## 6. Evaluaciones (conjunto dorado)

Unas 60 frases reales en español, con fixtures DuckDB de **MasVital y MotoShop**, en el estilo de `tests/test_assistant_custom_query_routing.py`:

1. **Exportación explícita** (15): debe terminar con adjunto, en la ruta correcta y con el período correcto.
2. **Seguimiento** (10): «pásamelo en Excel», «agregale el proveedor», «ahora solo octubre».
3. **Constructor** (15): spec esperada (dataset, dimensiones, medidas, filtros).
4. **Rechazos** (12): deben devolver `no_soportado` con el código correcto y **sin archivo**.
5. **Ambiguos** (8): deben pedir aclaración y no adivinar.

Aserciones sobre el `.xlsx`: tipo y formato por columna, totales en fórmula solo en aditivas, tabla y filtro presentes, hoja de notas con cortes, sin columnas de margen para un rol sin `ve_margen`, y resistencia a caracteres de control y a `=`.

Validar además con datos reales de **ambos negocios** (regla permanente): comparar facturas y ventas del Excel contra `/api/metrics/sales-monthly` del mismo mes.

---

## 7. Decisiones abiertas

1. **Tope de filas por archivo** (sugerido 50.000; el nodo de MasVital tiene poca RAM).
2. **Vista previa y confirmación:** ¿siempre, o solo sobre cierto tamaño o ambigüedad?
3. **Almacenamiento:** ¿pasar a Supabase Storage (recomendado) o mantener disco local con el dueño en el nombre?
4. **Costo en inventario valorizado** para roles sin `ve_margen`: ¿se oculta también el valor a costo?
5. **PDF y Word:** ¿mismo constructor, o solo Excel para los reportes dinámicos y PDF para resúmenes?
