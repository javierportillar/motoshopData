---
titulo: "Calidad y límites de los datos"
tipo: datos
negocio: comun
estado: vigente
actualizado: 2026-12-16
fuente: ["motoshop-app/api/src/motoshop_api/metrics/repo_duckdb.py", "motoshop-app/api/src/motoshop_api/llm/tools.py", "motoshop-app/api/src/motoshop_api/llm/qa_chat.py", "motoshop-app/api/src/motoshop_api/sales/repo.py", "motoshop-app/api/src/motoshop_api/erp/pos/router.py", "motoshop-app/api/src/motoshop_api/erp/repo.py", "motoshop-app/api/tenants.yaml", "pipeline/gold.py", "pipeline/silver.py", "scripts/capture_new_sales.py", "docs/analisis-rag-asistente-v2-2026-12-15.md", "docs/analisis-excel-asistente-2026-12-15.md", "docs/hermes/hermes_reverse_engineering_blueprint.md", "docs/hermes/evidence/masvital_live_schema_2026-10.md", "docs/EDA-2026-06.md"]
---

## ¿Por qué tantas ventas aparecen sin cliente identificado (consumidor final)?

Cuando una venta se factura sin pedir los datos del comprador, queda a nombre de «consumidor final», con el NIT genérico 222222222. El punto de venta y SgHermes también usan la forma de 12 dígitos, 222222222222. Ese NIT no identifica a nadie: agrupa a todos los compradores anónimos. Las ventas sin NIT también cuentan como no identificadas.

Por eso esas ventas se reportan aparte y quedan fuera de los rankings de clientes, de los clientes recurrentes y de las cohortes.

Validación en producción del 16 de diciembre de 2026, sobre el último año:

- MasVital: el 60,5 % del valor vendido fue sin cliente identificado.
- MotoShop: el 97,2 % del valor vendido fue sin cliente identificado.

En MotoShop casi nadie factura con NIT, así que los clientes identificados son muy pocos y no representan a la clientela. El asistente lo advierte cuando más del 90 % de las ventas de un período no tiene cliente identificado.

## ¿Qué datos de los clientes tiene el sistema?

Los clientes se identifican solo por el NIT y el nombre que quedan escritos en cada factura. La ficha completa de terceros de SgHermes no se carga en la base de análisis, así que no hay teléfono, correo, ciudad ni tipo de tercero.

Con lo que sí hay se puede saber quién compra más, quién vuelve a comprar, cada cuánto, su primera y su última compra y su ticket promedio. No se puede seguir a los compradores que no dieron su NIT o cédula.

Si un mismo cliente aparece escrito de varias formas, el sistema lo agrupa por su número de identificación para no contarlo dos veces.

Cifras de la validación del 16 de diciembre de 2026, último año:

- MasVital: 544 clientes con NIT; 166 compraron dos o más veces; los clientes recurrentes hicieron el 26,0 % de las ventas.
- MotoShop: 11 clientes con NIT; 8 compraron dos o más veces; los clientes recurrentes hicieron el 2,3 % de las ventas.

## ¿Se cuentan las facturas anuladas en las ventas?

No. En SgHermes cada factura tiene un estado de una letra: «B» es una factura válida y «A» es una factura anulada. Las anuladas se excluyen de las ventas, del número de facturas, del ticket promedio, del desempeño por vendedor, de los rankings de clientes y del cálculo del stock. La fecha de corte de ventas también cuenta solo facturas válidas.

Da igual dónde se anule: tanto la anulación desde el punto de venta web como la que se hace directamente en SgHermes dejan la factura en estado «A».

Las compras siguen la misma regla: las consultas de compras excluyen los documentos anulados. Si al pedir el detalle de una compra esta aparece con estado «A», el asistente avisa que posiblemente está anulada y recomienda verificarlo con contabilidad.

En MotoShop, la captura rápida de ventas solo agrega facturas nuevas. Si una factura que ya se había capturado se anula después, el cambio se refleja con la siguiente reconstrucción completa, que corre de madrugada o al encender la PC.

## ¿Cómo se tratan las devoluciones de venta?

En SgHermes, una devolución en el punto de venta se registra como un documento aparte: la clase S16, «Devolución POS», con prefijo DP. Ese documento queda ligado a la factura de venta original.

En MotoShop las devoluciones se restan de las ventas: el valor y las unidades devueltas se descuentan del día y del producto correspondientes. Las notas de devolución no se cuentan como facturas de venta, así que no inflan el número de facturas.

En MasVital, según el análisis del 15 de diciembre de 2026, el proceso de datos no extrae las devoluciones de venta. Por eso no hay datos de devoluciones de MasVital para consultar, y el asistente no puede responder preguntas sobre ellas con estos datos.

Cuando se compara un total de la aplicación con un informe de SgHermes, conviene tener en cuenta estas reglas, junto con la exclusión de las facturas anuladas y la fecha de corte de ventas.

## ¿El stock que muestra el sistema es exacto?

El stock es una foto tomada en un momento, no un conteo físico. La fecha de esa foto aparece como fecha o corte del inventario, y el asistente la menciona en sus respuestas.

La foto se arma distinto en cada negocio:

- MasVital: se toma de la existencia que lleva SgHermes para cada producto, en la última foto del catálogo.
- MotoShop: es un cálculo. Se suma todo lo comprado según las facturas de compra válidas y se resta todo lo vendido según las facturas de venta válidas. No es la existencia que muestra SgHermes. Lo que no pase por una factura de compra o de venta, como un ajuste de inventario, no se refleja.

Por eso el stock puede no coincidir con lo que hay en la estantería.

El stock de fechas pasadas no está guardado. Cuando el asistente analiza compras de meses anteriores, reconstruye el stock de esa época a partir de la foto actual y de las compras y ventas registradas, y lo aclara. Las cantidades sugeridas para comprar son una referencia, no una orden.

## ¿Por qué hay productos con stock negativo?

Un stock negativo significa que el sistema registra más salidas que entradas para ese producto. Hay dos causas conocidas:

1. SgHermes permite vender un producto aunque su existencia esté en cero o en negativo; no bloquea la venta.
2. En MotoShop el stock es un cálculo de compras menos ventas: si se vendió mercancía cuya compra no quedó registrada con ese mismo código, el resultado queda negativo.

En la validación del 16 de diciembre de 2026 había 3 productos con stock negativo en MasVital y 60 entre los primeros 5.200 productos revisados de MotoShop. La lectura de MotoShop quedó incompleta, así que su total puede ser mayor.

Para calcular el valor del inventario, el stock negativo cuenta como cero. Cuando el asistente entrega el listado completo de productos, avisa cuántos tienen stock negativo para que se revisen en el inventario.

## ¿Por qué no se pueden sumar gramos con unidades?

Cada producto tiene en el catálogo una unidad de medida: unidad, gramo, libra, kilogramo o caja, entre otras. Las cantidades vendidas, compradas y en stock de cada producto están en esa unidad. Un producto a granel que se vende por gramo puede registrar ventas como 21,428 o 136,36, que son gramos, mientras otro producto se vende por unidades enteras.

Sumar esas cantidades daría un número sin sentido: 500 gramos de un producto más 3 bolsas de otro no son 503 de nada. Además, el catálogo tiene un campo para el contenido de cada presentación, por ejemplo cuántos gramos trae una bolsa, pero está en cero, así que no se puede convertir de una unidad a otra automáticamente.

Por eso el asistente:

- compara los «más vendidos» por unidades solo entre productos de la misma unidad de medida;
- muestra aparte los productos que no tienen unidad de medida;
- no suma cantidades de presentaciones distintas como si fueran una sola medida.

Esto afecta sobre todo a MasVital, que vende productos a granel por gramo. En MotoShop casi todo se vende por unidad.

## ¿Por qué hay ventas sin vendedor asignado?

Cada factura puede llevar el vendedor que la hizo. Que lo lleve o no depende de cómo se factura en cada negocio:

- MotoShop: el punto de venta exige el vendedor en cada venta. En la validación del 16 de diciembre de 2026, el 0 % de las ventas estaba sin vendedor asignado, así que el análisis por vendedor es confiable.
- MasVital: casi ninguna factura trae vendedor. En la misma validación, el 87,5 % de las ventas estaba sin vendedor asignado. Por eso el asistente de MasVital no responde preguntas de desempeño por vendedor: el reparto no sería representativo.

Cuando el asistente sí entrega el desempeño por vendedor, como en MotoShop, usa solo facturas válidas, sin anuladas ni duplicadas, y avisa si más de la mitad de las ventas del período no tiene vendedor.

## ¿Por qué un producto aparece sin proveedor o con un proveedor distinto?

En el catálogo de SgHermes el campo de proveedor del producto está vacío. Por eso el sistema le asigna a cada producto el proveedor de su última compra registrada. Si un producto se le compró a varios proveedores, aparece el más reciente; si nunca se le registró una compra, aparece como «Sin compras registradas».

Esto tiene dos efectos:

- un producto puede cambiar de proveedor en los reportes apenas se registra una compra a otro proveedor;
- las ventas de un producto se le atribuyen al último proveedor, aunque esas unidades se hayan comprado antes a otro.

En la validación del 16 de diciembre de 2026 había 11 productos sin proveedor en MasVital y 85 entre los primeros 5.200 productos revisados de MotoShop.

El costo también depende de las compras: el valor del inventario usa el costo de la última compra, y el margen usa el costo registrado en cada venta o, si falta, el de la última compra.
