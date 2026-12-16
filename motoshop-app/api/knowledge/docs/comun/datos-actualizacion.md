---
titulo: "De dónde vienen los datos y cada cuánto se actualizan"
tipo: operacion
negocio: comun
estado: vigente
actualizado: 2026-12-16
fuente: ["README.md", "scripts/capture_new_sales.py", "infra/asegurar_captura_dia.ps1", "infra/AUTO_PULL_SETUP.md", "infra/refresh_v15.ps1", "pipeline/silver.py", "motoshop-app/api/src/motoshop_api/llm/tools.py", "motoshop-app/api/src/motoshop_api/llm/qa_chat.py", "motoshop-app/api/src/motoshop_api/erp/pos/respaldo.py", "motoshop-app/api/src/motoshop_api/erp/cash/egresos_lectura.py", "PENDIENTES.md", "docs/plan-multi-tenant.md", "docs/analisis-rag-asistente-v2-2026-12-15.md"]
---

## ¿De dónde salen los datos que veo en la aplicación y en el asistente?

Todos los datos nacen en SgHermes, el sistema de punto de venta y contabilidad de cada almacén. SgHermes guarda las facturas de venta, las compras, el catálogo de productos, los pagos y los gastos en una base de datos que está dentro de la PC del negocio.

Un proceso automático copia esa información, la limpia y la organiza en una base de análisis aparte, que después se sube a la nube. La aplicación y el asistente consultan esa base de análisis, no el sistema del almacén directamente.

El proceso de datos solo lee: se conecta a SgHermes con un usuario de solo lectura, así que nunca cambia ventas, precios ni inventario. Las ventas hechas en el punto de venta web se graban por un camino aparte, directo en la base de la PC del negocio.

Cada negocio tiene su propia PC, su propia base y su propia copia en la nube. Por eso MotoShop y MasVital pueden mostrar fechas de actualización distintas al mismo tiempo.

## ¿Cada cuánto se actualizan los datos?

Cada negocio tiene su propio horario, programado en la PC del almacén.

MotoShop:

- Captura rápida de ventas: trae las facturas nuevas y sus formas de pago cada 5 minutos entre las 7:00 a. m. y las 5:45 p. m., y cada 2 minutos entre las 5:50 p. m. y las 11:50 p. m. La captura de día funciona desde el 15 de diciembre de 2026; antes solo existía la de la noche. Dentro de esa captura, los gastos (comprobantes de egreso) se vuelven a leer cada 30 minutos.
- Reconstrucción completa: vuelve a leer ventas, compras y catálogo de productos a las 2:00 a. m. y también al encender la PC. Si falla, se conserva la versión anterior; nunca se publica una a medias.

MasVital:

- Según la instalación documentada en junio de 2026, su proceso de datos está programado para correr cada 30 minutos. En la revisión del 16 de diciembre de 2026, sus últimas 10 corridas registradas habían terminado bien.

En los dos negocios, nada nuevo llega a la nube si la PC está apagada o sin internet. En MotoShop las ventas aparecen con pocos minutos de retraso, pero las compras nuevas y los cambios del catálogo esperan a la reconstrucción completa. Para saber hasta dónde llegan los datos, se le puede preguntar al asistente «¿hasta qué fecha hay ventas?».

## ¿Qué significa la fecha de corte de ventas y de compras?

La fecha de corte es el último día que tiene datos válidos en la base de análisis. Hay un corte por cada tipo de dato:

- Corte de ventas: el último día con al menos una factura de venta válida, es decir, no anulada y bien identificada por su clase y su número.
- Corte de compras: el último día con al menos una factura de compra válida.
- Fecha del inventario: el día en que se tomó la última foto del catálogo y del stock.

Los cortes no tienen por qué coincidir. Las ventas pueden llegar hasta hoy y las compras solo hasta el último día en que se registró una compra en SgHermes. Cada compra queda con la fecha de su documento de compra.

El asistente usa el corte que corresponde a cada pregunta y lo menciona en la respuesta. Si se le pide un período que pasa del corte, dice hasta qué fecha hay datos y no afirma que el resto del período no tuvo ventas. Si se nombra un mes sin año, deduce el año con el corte del tipo de dato consultado; si no puede, pregunta el año.

## ¿Por qué no aparecen todavía las ventas de hoy?

Hay varias razones posibles:

1. Retraso normal de la actualización. En MotoShop las ventas nuevas se capturan cada 5 minutos de día y cada 2 minutos en la noche, así que una factura recién hecha puede tardar unos minutos; las que se hacen después de las 11:50 p. m. o antes de las 7:00 a. m. llegan con la siguiente captura o con la reconstrucción de madrugada. En MasVital el proceso está programado cada 30 minutos.
2. La PC del almacén está apagada o sin internet. Mientras tanto no sube nada a la nube.
3. Todavía no hay ventas válidas de hoy en los datos. Cuando se pregunta por «hoy», el asistente toma como referencia el corte de ventas, que es el último día con ventas en los datos, y dice qué fecha usó. Si esa fecha es la de ayer, las ventas de hoy aún no han llegado.
4. La factura fue anulada. Las facturas anuladas no se cuentan como ventas.

Para revisar, pregúntele al asistente «¿hasta qué fecha hay ventas?». Si el corte de ventas no avanza durante el horario de trabajo, conviene revisar que la PC del almacén esté encendida y con internet.

## ¿Qué pasa con los datos cuando la PC del almacén está apagada?

SgHermes y su base de datos están en la PC del negocio. Si esa PC está apagada o sin internet:

- No llegan datos nuevos a la nube y la fecha de corte de ventas se queda quieta.
- La aplicación y el asistente siguen funcionando con la última información que la PC alcanzó a subir, que se llama el respaldo de la nube.
- La lista de facturas del día sale de ese respaldo: muestra las facturas que la PC alcanzó a subir, pero no distingue si se hicieron en el punto de venta web o en SgHermes, y no trae el detalle de los pagos ni la fecha de anulación.
- Los gastos de los últimos días también salen del respaldo y pueden faltar los de los últimos minutos.

Las ventas no se pierden: quedan guardadas en la PC del negocio. Cuando la PC vuelve a encenderse, la siguiente actualización trae lo que falte. En MotoShop, la captura retoma desde la última factura que había subido y, además, corre la reconstrucción completa al encender.

## ¿Cómo sé si la última actualización de datos funcionó?

Se le puede preguntar al asistente, por ejemplo, «¿cómo está la actualización de datos?». El asistente revisa el historial de corridas del proceso de datos y responde con:

- cuándo empezó y terminó la última corrida y si terminó bien;
- cuántas de las últimas corridas fallaron y el último error registrado;
- el corte de ventas y el corte de compras.

Si el historial de corridas está más atrasado que la fecha de los datos, el asistente lo dice: los datos están al día, pero no puede confirmar si la última corrida falló. En ese caso, la fecha de corte de ventas es la referencia confiable.

El asistente no puede volver a lanzar una actualización ni revisar la PC. Si el corte de ventas no avanza durante el horario de trabajo, conviene revisar que la PC del almacén esté encendida y con internet.
