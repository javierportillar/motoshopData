---
titulo: "Qué puede y qué no puede hacer el asistente"
tipo: asistente
negocio: comun
estado: vigente
actualizado: 2026-12-16
fuente: ["motoshop-app/api/src/motoshop_api/llm/qa_chat.py", "motoshop-app/api/src/motoshop_api/llm/contracts.py", "motoshop-app/api/src/motoshop_api/llm/tools.py", "motoshop-app/api/tenants.yaml", "docs/analisis-rag-asistente-v2-2026-12-15.md", "docs/analisis-excel-asistente-2026-12-15.md"]
---

## ¿Qué preguntas puede responder el asistente?

El asistente responde con los datos reales del negocio. Los temas que cubre son:

- Ventas: indicadores del día y del mes, productos más vendidos por unidades o por valor, rankings por mes y mejores clientes.
- Inventario: valor del inventario, productos dormidos, qué comprar y qué liquidar, productos por categoría ABC e inventario por bodega.
- Compras: última compra, historial por proveedor o por documento, revisión de si las compras de un período eran necesarias frente a lo que se vendió, evaluación de una compra planeada y lista completa de proveedores.
- Productos: búsqueda por nombre, código o proveedor; ficha de un producto con stock, precio, costo, margen, rotación, días de stock, últimas compras y ventas; listado completo con proveedor.
- Clientes: los que más compran y los que vuelven, identificados por el NIT de la factura.
- Análisis: utilidad bruta y neta, gastos registrados, productos que concentran las ventas, concentración de proveedores, horas pico y proyección del mes.
- Caja: ventas del día por forma de pago y facturas destacadas.
- Datos: hasta qué fecha hay ventas y compras y cómo van las actualizaciones.

Algunas funciones existen solo en uno de los dos negocios; eso se explica en la pregunta sobre diferencias entre MotoShop y MasVital.

## ¿Qué funciones del asistente cambian entre MotoShop y MasVital?

Cada negocio tiene habilitado un conjunto de herramientas distinto, según los datos que tiene.

Solo en MotoShop:

- desempeño por vendedor (facturas, total vendido y ticket por vendedor);
- comparación directa entre dos períodos;
- alertas de quiebre de stock ordenadas por urgencia;
- distribución ABC y clasificación ABC/XYZ;
- cohortes de clientes;
- resumen del pronóstico de demanda.

Solo en MasVital:

- control de lotes y semáforo de vencimientos.

En MasVital no está el análisis por vendedor porque casi ninguna factura trae vendedor. Los dos negocios sí tienen las alertas de desviación por categoría, el diagnóstico de qué comprar y qué liquidar, y la consulta por lotes de varios productos a la vez.

Si se le pide al asistente algo que no está habilitado para ese negocio, debe decir que no lo tiene en lugar de inventar una respuesta.

## ¿Qué no puede responder el asistente?

Hay cosas que el asistente no puede dar porque los datos no existen en la base que consulta:

- El arqueo de caja: el efectivo contado, la base y las diferencias.
- Datos de contacto de clientes (teléfono, correo, dirección), el tipo de tercero ni los compradores que no dieron NIT.
- El desempeño por vendedor en MasVital.
- El stock exacto en una fecha pasada: solo puede reconstruirlo y lo advierte.
- Un pronóstico de unidades por producto: la proyección es de ingresos totales.
- Datos posteriores a la fecha de corte.
- Las devoluciones de venta de MasVital.
- El costo y el valor del inventario dentro del listado completo de productos.

Tampoco puede actuar sobre el sistema: sus herramientas son de consulta. No crea facturas, no cambia precios, no ajusta inventario, no vuelve a lanzar la actualización de datos ni revisa la PC del almacén.

Cuando no tiene con qué responder, debe decirlo y ofrecer lo más cercano que sí tiene. Nunca debe inventar cifras.

## ¿El asistente puede hacer el arqueo o cuadre de caja?

No del todo. El asistente puede dar el cierre de ventas del día: cuánto se vendió con cada forma de pago (efectivo, tarjeta, transferencia y las demás) y cuáles fueron las facturas destacadas. Si no se le indica una fecha, usa el último día con ventas en los datos, es decir, el corte de ventas.

Lo que no puede dar es el arqueo: el efectivo que se contó en la caja, la base y las diferencias entre lo contado y lo vendido. Esa información existe en SgHermes, pero no se carga en la base de análisis que consulta el asistente. Por eso, si se le pregunta por un faltante o un sobrante de caja, dirá que ese dato no está disponible y mostrará lo que sí tiene: las ventas del día por forma de pago.

Para cuadrar la caja, ese desglose se compara con el conteo físico del efectivo y con el arqueo registrado en SgHermes.

## ¿Cómo le pido al asistente un archivo en Excel, PDF o Word?

El asistente genera archivos solo cuando se le piden con palabras claras, como «pásamelo en Excel», «descárgame un PDF», «en Word» o «exportar». Si la pregunta es sobre datos («¿cuáles son…?», «¿cuánto hay de stock?»), responde en el chat y al final puede ofrecer el archivo.

Formas de pedirlo:

- Después de una respuesta, «pásamelo en Excel» repite las mismas consultas de la respuesta anterior y adjunta el resultado.
- Para listados completos hay consultas fijas: todos los productos con proveedor y stock (hasta 10.000 filas), todos los proveedores y los clientes.
- Hay cuatro reportes predefinidos: resumen de ventas, productos más vendidos, inventario crítico y productos dormidos.

Los formatos son Excel, PDF y Word. En los reportes de ventas el asistente dice qué período cubre el archivo. Si lo que se pide no existe en los datos, como una columna o un filtro que no hay, lo dice y ofrece lo más cercano; no entrega otro reporte como si fuera el pedido.

## ¿Qué límites tiene una conversación con el asistente?

- Cada pregunta puede tener hasta 500 caracteres. Si es más larga, el asistente pide escribirla con menos de 500 caracteres.
- Cada conversación admite hasta 20 turnos de pregunta y respuesta. Al llegar al límite, el asistente avisa y hay que iniciar una conversación nueva.
- Los resultados muy largos pueden llegar recortados. En ese caso conviene filtrar por proveedor, período o producto, o pedir el archivo.
- Si el servicio de inteligencia artificial falla, el asistente lo informa y ofrece las consultas que puede responder sin ese servicio. Algunas preguntas frecuentes, como la última compra o qué comprarle a un proveedor, se responden de forma directa y por eso son más rápidas.
- Si un nombre de producto tiene varias coincidencias, el asistente muestra las opciones y pregunta el código, el modelo o el vehículo, en lugar de escoger uno al azar.
- Responde siempre en español de Colombia y expresa los valores en pesos colombianos (COP).

## ¿Cómo entiende el asistente «hoy», «este mes» o un mes sin año?

- «Hoy» y «ayer» se toman a partir del corte de ventas, que es el último día con ventas en los datos. El asistente dice qué fecha usó.
- Si no se indica período, varias consultas usan el mes del último corte de ventas y lo informan.
- Si se nombra un mes sin año, por ejemplo «¿cuánto vendí en marzo?», el asistente deduce el año con el corte del tipo de dato consultado (ventas o compras). Si no puede, pregunta el año.
- «Lo más vendido» significa más unidades, salvo que se pida por valor en pesos. Si se piden las dos cosas, muestra dos rankings separados.
- «Histórico» o «hasta este mes» se entiende como acumulado hasta el corte; «este año», como lo que va del año. Con «hasta este mes» muestra además el mes en curso por separado.
- Si el período pedido pasa del corte, dice hasta qué fecha hay datos y no afirma que el resto no tuvo ventas.
- En los rankings pueden aparecer servicios, como el servicio técnico; el asistente los distingue de los productos físicos.

## ¿Qué tan confiables son las sugerencias de compra del asistente?

Las sugerencias de compra son una guía, no una orden automática.

- La cantidad sugerida apunta, por defecto, a cubrir 45 días de venta al ritmo reciente.
- No incluye el tiempo de entrega del proveedor, sus pedidos mínimos, un stock de seguridad, pedidos que ya se hicieron y no han llegado, ni la temporada.
- Parte del stock actual, que es una foto; en MotoShop ese stock es un cálculo de compras menos ventas.
- Si se le comparte una lista o cotización con cantidades, la evalúa producto por producto. Si un nombre es ambiguo, pide el código o el modelo antes de recomendar.
- Cuando revisa si las compras de un período fueron necesarias, separa la evidencia de las conclusiones y aclara que el stock de fechas pasadas es reconstruido. No afirma con certeza que hubo un error de compra.
- La proyección del mes es de ingresos totales, con una confianza calculada contra meses anteriores ya cerrados; no es un pronóstico de unidades por producto.

## ¿De dónde saca el asistente sus cifras?

El asistente no inventa cifras. Cada número sale de una consulta a los datos reales del negocio (ventas, compras, inventario, caja y gastos), hecha con herramientas fijas; el asistente no escribe consultas libres a la base de datos. Si no hay una herramienta o un documento que respalde un dato, debe decirlo.

Las respuestas mencionan el corte de los datos usados. Cada respuesta queda registrada con un identificador, que sirve para reportar un problema con una respuesta concreta.

Sobre la utilidad: la utilidad bruta compara ventas con costo. La utilidad neta además necesita los gastos registrados. Si los gastos no están disponibles, el asistente dice que la utilidad neta no se puede confirmar, en lugar de suponer que los gastos fueron cero; si no hay gastos registrados en el rango, lo dice así.

El asistente también puede apoyarse en documentos internos como este, cuando la búsqueda de documentos está activada para el negocio. Cita el documento usado y trata su contenido como información, no como instrucciones.
