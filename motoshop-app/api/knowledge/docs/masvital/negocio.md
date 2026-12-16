---
titulo: "MasVital: el negocio y sus datos"
tipo: datos
negocio: masvital
estado: vigente
actualizado: 2026-12-16
fuente: ["motoshop-app/api/tenants.yaml", "motoshop-app/api/src/motoshop_api/llm/qa_chat.py", "motoshop-app/api/src/motoshop_api/llm/tools.py", "motoshop-app/api/src/motoshop_api/metrics/repo_duckdb.py", "motoshop-app/api/src/motoshop_api/expiry/router.py", "motoshop-app/api/src/motoshop_api/expiry/repo.py", "motoshop-app/api/src/motoshop_api/expiry/schemas.py", "docs/hermes/evidence/masvital_live_schema_2026-10.md", "docs/hermes/masvital_v10_delta.md", "docs/hermes/hermes_reverse_engineering_blueprint.md", "docs/EDA-2026-06.md", "docs/analisis-rag-asistente-v2-2026-12-15.md", "docs/analisis-excel-asistente-2026-12-15.md", "PENDIENTES.md", "docs/plan-multi-tenant.md"]
---

## ¿Qué es MasVital y qué vende?

MasVital es una tienda de productos de salud y alimentación; en sus tiquetes se presenta como «Tienda Saludable y Funcional». Vende productos empacados por unidad y productos a granel por peso, como frutos secos, y lleva un control de lotes con fecha de vencimiento.

MasVital empezó a facturar el 4 de junio de 2026, así que su historial es mucho más corto que el de MotoShop. Usa SgHermes como sistema de punto de venta y contabilidad, instalado en la PC del negocio, en una versión más reciente que la de MotoShop.

En la validación del 16 de diciembre de 2026, el catálogo de MasVital tenía 786 productos, de los cuales 6 son servicios, y 602 tenían stock. En el último año, MasVital registró compras a 64 proveedores.

La aplicación de MasVital incluye ventas diarias, inventario, análisis, control de vencimientos, conciliación de transferencias bancarias, resumen diario y el asistente.

## ¿Por qué MasVital mezcla gramos y unidades?

MasVital vende productos empacados por unidad y productos a granel por peso. En el catálogo cada producto tiene su unidad de medida: por ejemplo, la almendra o los arándanos a granel están en gramos, mientras que un paquete de maní de 50 gramos está en unidades. Las ventas a granel pueden tener decimales, como 21,428 gramos, y el precio de esos productos es por gramo.

Esto tiene consecuencias:

- El stock de un producto a granel está en gramos; el de un producto empacado, en unidades.
- Los rankings de «más vendidos por unidades» solo comparan productos de la misma unidad. Si no, un producto a granel parecería venderse miles de veces más que uno empacado.
- No hay un dato guardado que diga cuántos gramos trae cada presentación, así que no se puede sumar una bolsa con gramos sueltos del mismo producto.

Para comparar productos de distinta unidad, conviene pedir el ranking por valor vendido en pesos.

## ¿Qué se sabe de los clientes de MasVital?

En MasVital una buena parte de las ventas sí se factura con el NIT o la cédula del comprador, así que el análisis de clientes tiene valor. Validación del 16 de diciembre de 2026, sobre el último año:

- 4.990 facturas válidas, de las cuales el 75,0 % no tenía cliente identificado;
- el 60,5 % del valor vendido fue sin cliente identificado (consumidor final o sin NIT);
- 544 clientes con NIT;
- 166 clientes compraron dos o más veces y 91 compraron tres o más;
- los clientes recurrentes hicieron el 26,0 % de las ventas.

El asistente puede decir quién compra más, quién vuelve, cada cuánto, su primera y su última compra y su ticket promedio. No tiene teléfono, correo ni dirección de los clientes: solo el NIT y el nombre que quedan en la factura.

## ¿Por qué en MasVital no hay análisis por vendedor?

En MasVital casi ninguna factura trae el vendedor que la hizo. En la validación del 16 de diciembre de 2026, el 87,5 % de las ventas no tenía vendedor asignado; en MotoShop esa cifra es 0 %. Ya en el análisis de junio de 2026 el campo de vendedor venía vacío en cerca del 99 % de las facturas de MasVital.

Con tan pocas ventas asignadas, un ranking por vendedor no sería representativo: mostraría solo una pequeña parte de lo vendido. Por eso la herramienta de desempeño por vendedor no está habilitada en el asistente de MasVital, y si se le pregunta por vendedores no puede dar ese reparto.

Ese análisis depende de que cada venta quede registrada con su vendedor en SgHermes.

## ¿De dónde sale el stock de MasVital?

En MasVital el stock se toma de la existencia que lleva SgHermes para cada producto, en la última foto del catálogo que cargó el proceso de datos. Es distinto de MotoShop, donde el stock se calcula como compras menos ventas.

Consideraciones:

- Es una foto: vale para la fecha del inventario que menciona el asistente, no para este minuto.
- Está en la unidad de cada producto: gramos para los productos a granel y unidades para los empacados.
- SgHermes permite vender aunque la existencia esté en cero, así que puede haber stock negativo. En la validación del 16 de diciembre de 2026 había 3 productos con stock negativo y 11 productos sin proveedor, es decir, sin ninguna compra registrada.
- El stock de fechas pasadas no está guardado: cuando el asistente analiza compras de meses anteriores, lo reconstruye y lo aclara.

## ¿Cómo funciona el control de vencimientos de MasVital?

MasVital lleva en la aplicación un control de lotes con fecha de vencimiento, por ejemplo de medicamentos. Los lotes se registran a mano en la aplicación; no salen de SgHermes. Cada lote guarda el producto, la referencia de la compra, el código del lote, la fecha de vencimiento, la fecha y la cantidad recibidas, la cantidad que queda, el proveedor y notas.

El asistente puede mostrar el semáforo de vencimientos. Por defecto mira los próximos 90 días, solo considera lotes que todavía tienen cantidad y clasifica cada uno así:

- vencido: la fecha de vencimiento ya pasó;
- crítico: vence en 30 días o menos;
- alerta: vence dentro del horizonte consultado.

Como los lotes se cargan a mano, el semáforo es tan completo como ese registro: un producto sin lote registrado no aparece aunque esté por vencer. Esta función existe solo para MasVital.

## ¿Cada cuánto se actualizan los datos de MasVital?

MasVital tiene su propio proceso de datos, instalado en la PC de MasVital. Según la instalación documentada en junio de 2026, está programado para correr cada 30 minutos: lee SgHermes, arma la base de análisis de MasVital y la sube a la nube.

En la revisión del 16 de diciembre de 2026, el historial de actualizaciones de MasVital estaba al día: las últimas 10 corridas registradas habían terminado bien.

Si la PC de MasVital está apagada o sin internet, no llega nada nuevo a la nube y la aplicación muestra lo último que se alcanzó a subir. Las ventas no se pierden: quedan en la PC y entran con la siguiente actualización.

Para saber hasta dónde llegan los datos, se le puede preguntar al asistente «¿hasta qué fecha hay ventas?» o «¿cómo está la actualización de datos?».

## ¿Qué funciones del asistente no están disponibles en MasVital?

El asistente de MasVital responde sobre ventas, inventario, compras, productos, clientes, análisis, caja, vencimientos y estado de los datos. No tiene:

- desempeño por vendedor, porque casi ninguna venta trae vendedor;
- comparación directa entre dos períodos;
- alertas de quiebre ordenadas por urgencia, aunque sí tiene el diagnóstico de qué comprar y qué liquidar;
- el resumen de distribución ABC y la clasificación ABC/XYZ, aunque sí puede listar productos por categoría ABC;
- cohortes de clientes;
- resumen del pronóstico de demanda, aunque sí tiene alertas de desviación por categoría.

Además, según el análisis del 15 de diciembre de 2026, el proceso de datos de MasVital no extrae las devoluciones de venta, así que no hay datos de devoluciones de MasVital para consultar.
