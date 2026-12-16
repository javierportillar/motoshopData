---
titulo: "Glosario del punto de venta y de SgHermes"
tipo: glosario
negocio: comun
estado: vigente
actualizado: 2026-12-16
fuente: ["docs/hermes/hermes_reverse_engineering_blueprint.md", "docs/hermes/evidence/masvital_live_schema_2026-10.md", "docs/EDA-2026-06.md", "docs/analisis-rag-asistente-v2-2026-12-15.md", "pipeline/silver.py", "pipeline/gold.py", "motoshop-app/api/tenants.yaml", "motoshop-app/api/src/motoshop_api/sales/repo.py", "motoshop-app/api/src/motoshop_api/erp/cash/egresos_lectura.py", "motoshop-app/api/src/motoshop_api/erp/masters/validators.py", "motoshop-app/api/src/motoshop_api/erp/masters/schemas.py", "motoshop-app/api/src/motoshop_api/erp/pos/router.py", "motoshop-app/api/src/motoshop_api/metrics/repo_duckdb.py", "motoshop-app/api/src/motoshop_api/llm/tools.py", "README.md"]
---

## ¿Qué es la clase de documento (S15, S16, S18…)?

En SgHermes cada documento tiene una clase: un código que dice qué tipo de documento es. Cada clase lleva su propio prefijo y su propio consecutivo. Las clases que aparecen en los datos son:

- S15: factura de venta POS, prefijo FVP. Es la factura normal de mostrador.
- S08: factura de venta, prefijo FV.
- S16: devolución POS, prefijo DP. Devuelve productos de una factura de venta.
- S18: compra, prefijo COM. Su número se digita a mano al registrarla.
- S01: recibo de caja, prefijo RC.
- S02: comprobante de egreso, prefijo CE. Es el documento de los gastos y pagos.
- S09: cotización, prefijo COT.
- S27: nota de entrada, prefijo ENT; S28: nota de salida, prefijo SAL.

Una factura se identifica por su clase y su número juntos, porque el mismo número puede existir en dos clases distintas. Las notas de devolución S16 no se cuentan como facturas de venta.

## ¿Qué significa el estado de un documento (A o B)?

Las facturas de venta y de compra tienen un campo de estado de una letra:

- B: documento válido.
- A: documento anulado.

En los documentos, la «A» no significa «activo»: significa anulado. Cuando se anula una factura, sea desde el punto de venta web o directamente en SgHermes, su estado pasa a «A» y queda un registro de la anulación con su motivo y su fecha. Las facturas anuladas no cuentan en las ventas, el número de facturas, el ticket promedio ni el stock.

Los gastos registrados como comprobantes de egreso siguen la misma convención: los anulados se listan, pero no suman en los totales.

En el catálogo de productos, en cambio, la letra «A» sí significa activo. Eso se explica en la pregunta sobre el estado de un producto.

## ¿Qué es el NIT y qué tipos de documento de identidad usa el sistema?

El NIT es el número con el que se identifica a un cliente o a un proveedor en las facturas. En SgHermes cada tercero guarda también su tipo de documento con el código de la DIAN:

- 13: cédula de ciudadanía.
- 31: NIT.
- 22: cédula de extranjería.

Cuando el tipo es NIT (código 31), se guarda además el dígito de verificación, que el sistema calcula y valida; para la cédula no se usa. Cada tercero se marca también como persona natural («N») o persona jurídica («J»).

En los datos de ventas, el cliente queda identificado por el número escrito en la factura. Los NIT 222222222 y 222222222222 son genéricos: corresponden a «consumidor final» y no identifican a nadie. En las compras, el proveedor queda identificado por su NIT y su nombre.

## ¿Qué es un tercero y qué es «consumidor final»?

En SgHermes, un tercero es cualquier persona o empresa registrada en el maestro de terceros: los clientes, los proveedores y demás personas o empresas con las que el negocio hace documentos. Cuando se crea un cliente nuevo desde la caja, queda marcado como cliente, activo y sin bloqueo de cartera.

«Consumidor final» es el cliente genérico que se usa cuando el comprador no da sus datos. Tiene el NIT 222222222; el punto de venta y SgHermes también usan la forma de 12 dígitos, 222222222222. Todas las ventas a consumidor final quedan bajo ese mismo número, así que no se pueden seguir como un cliente real: se reportan como ventas sin cliente identificado.

La ficha completa de terceros, con teléfono, correo y dirección, no se carga en la base de análisis. El asistente solo ve el NIT y el nombre que quedan en cada factura de venta, y el NIT y el nombre del proveedor en cada compra.

## ¿Qué es una bodega?

Una bodega es un lugar donde se guarda inventario dentro de SgHermes. Cada bodega tiene un código y un nombre, y cada negocio define las suyas.

En los datos, la bodega aparece en dos lugares:

- cada línea de una factura de venta indica de qué bodega salió el producto;
- cada producto tiene en el catálogo una bodega por defecto.

Con esa información la aplicación y el asistente pueden mostrar las ventas y el inventario por bodega. Si una línea tiene un código de bodega que no aparece en la lista de bodegas, se muestra como «SIN NOMBRE».

Cuando se pregunta por el inventario de una bodega, hay que recordar que el stock es una foto con fecha y que, en MotoShop, el stock es un cálculo de compras menos ventas.

## ¿Qué son el grupo y la línea de un producto?

Son clasificaciones del catálogo de SgHermes para ordenar los productos por familias. Cada negocio define las suyas.

- Línea: la clasificación principal del producto. SgHermes admite varios niveles de línea; en los datos de análisis se usa el primer nivel.
- Grupo: otra clasificación del producto. En la aplicación, el grupo es la «categoría» con la que se calcula el pronóstico de demanda y las alertas de desviación.

Las alertas de desviación comparan, semana a semana, la venta real de cada categoría con lo esperado según el promedio de los últimos 7 días. Si la diferencia es de 15 % o más, la categoría queda para vigilar; si es de 30 % o más, se marca para revisar el pronóstico.

Si un producto está mal clasificado en SgHermes, aparece en la categoría equivocada en los análisis y en los pronósticos.

## ¿Qué significa el estado de un producto?

Hay dos «estados» distintos:

1. El estado en el catálogo de SgHermes: «A» es activo e «I» es inactivo. Un producto inactivo no se puede facturar desde el punto de venta web. En el análisis de los datos de junio de 2026, todos los productos estaban marcados como activos, así que este campo no sirve para separar productos vivos de productos muertos.

2. El estado comercial que calcula la aplicación con las ventas y el stock:

- agotado: sin stock y con ventas recientes;
- sin stock: sin stock y sin ventas recientes;
- por agotarse: el stock alcanza para 21 días o menos al ritmo de venta reciente;
- dormido: tiene stock, pero no se vende hace más de 90 días o nunca se vendió;
- sobrestock: el stock alcanza para más de 180 días;
- saludable: se vende y su stock no está en los casos anteriores;
- sin movimiento: tiene stock y no tuvo ventas en la ventana analizada, sin llegar a dormido;
- servicio: no es un producto físico.

## ¿Qué es la unidad de medida de un producto?

Cada producto tiene en el catálogo un código de unidad de medida, que dice en qué se cuentan sus cantidades. En MasVital los códigos son:

- 001 UNIDAD
- 002 CAJA
- 003 GRAMO
- 004 LIBRA
- 005 KILOGRAMO
- 006 presentación ARROBA
- 007 presentación BULTO (bolsa a granel)
- 008 GALÓN

En MotoShop casi todos los productos usan 001 UNIDAD.

Las ventas, las compras y el stock de cada producto están en su unidad. Si un producto se vende por gramo, una venta de 136,36 significa 136,36 gramos, no 136 unidades.

El catálogo tiene un campo para el contenido de cada presentación, por ejemplo cuántos gramos trae una bolsa, pero está en cero. Por eso no se puede convertir de una unidad a otra automáticamente ni sumar cantidades de productos con unidades distintas.

## ¿Qué es la forma de pago y qué códigos aparecen?

La forma de pago dice cómo se pagó una factura. Cada negocio tiene en SgHermes su lista de formas de pago, con códigos que empiezan por F. Algunos ejemplos de la lista de MasVital:

- F01: EFECTIVO
- F02: CHEQUE
- F03: TARJETA DÉBITO
- F04: TARJETA CRÉDITO
- F07: TRANSFERENCIA BANCO
- F10: CUENTAS POR COBRAR

En los dos negocios, F01 es efectivo. Los demás códigos pueden cambiar de un negocio a otro. Por ejemplo, el punto de venta web no usa un código fijo para las transferencias: busca la forma de pago activa que se llama «CONSIGNACION BANCO».

La factura también guarda los días de plazo de su forma de pago. El cierre de caja del asistente agrupa las ventas del día por forma de pago.

## ¿Qué diferencia hay entre costo, costo de última compra y precio de venta?

En el catálogo de SgHermes cada producto tiene varios valores:

- Costo del producto: el costo que lleva SgHermes para ese producto.
- Costo de la última compra: lo que costó en la compra más reciente.
- Precio de venta sin IVA y precio de venta con IVA.

Además, cada línea de una factura de venta guarda el costo del producto que quedó registrado con esa venta, y cada línea de compra guarda su valor unitario y su costo.

En los análisis de la aplicación:

- el margen de una venta usa el costo registrado en la línea de venta y, si falta, el costo de la última compra;
- el valor del inventario usa el costo de la última compra;
- el precio que muestra el catálogo de la aplicación es el precio de venta con IVA.

Todos los valores están en pesos colombianos (COP).

## ¿Qué es el código de producto (SKU) y el código de barras?

El código del producto, también llamado SKU, es el identificador de cada producto en SgHermes. Es el dato que conviene usar al preguntarle al asistente por un producto concreto, porque los nombres se repiten o se parecen. El asistente busca por nombre, código o proveedor, y si encuentra varias coincidencias pide el código, el modelo o el vehículo.

El código de barras es otro dato del catálogo, distinto del código del producto.

Algunos códigos de producto quedaron guardados con espacios o saltos de línea ocultos. En la validación del 16 de diciembre de 2026 había 16 así en MasVital y 15 entre los primeros 5.200 productos revisados de MotoShop. Un código así puede hacer que una búsqueda exacta por código no encuentre el producto aunque exista.

En las tablas del asistente, cada producto aparece con su código y su nombre completo, tal como están en el catálogo.

## ¿Qué es la resolución de facturación y el consecutivo?

La resolución de facturación es la autorización de la DIAN que fija el prefijo y el rango de números que un negocio puede usar en sus facturas. Cada factura guarda el código de su resolución.

SgHermes lleva un contador por tipo de documento con el próximo número a usar. En las facturas de venta POS (clase S15) el prefijo es FVP y el número sube solo con cada factura. Si el número llega al final del rango autorizado, SgHermes bloquea la facturación hasta que se amplíe la numeración.

En las compras (clase S18) el número no sube solo: lo digita quien registra la compra, y SgHermes avisa si ese número ya existe.

En la aplicación, una factura se reconoce por su prefijo y su número, por ejemplo FVP seguido del consecutivo.

## ¿Qué es el vendedor de una factura?

Cada factura de venta puede llevar el NIT y el nombre del vendedor que la hizo. Con ese dato se calcula el desempeño por vendedor: número de facturas, total vendido y ticket promedio, contando solo facturas válidas.

En MotoShop el punto de venta exige el vendedor en cada venta, y cada venta lleva el vendedor real, que es el usuario de SgHermes que facturó. En la validación del 16 de diciembre de 2026, ninguna venta de MotoShop estaba sin vendedor asignado.

En MasVital la factura casi nunca trae vendedor: en esa misma validación, el 87,5 % de las ventas no tenía vendedor asignado. Por eso el asistente de MasVital no ofrece análisis por vendedor.
