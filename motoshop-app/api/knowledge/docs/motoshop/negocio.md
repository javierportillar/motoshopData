---
titulo: "MotoShop: el negocio y sus datos"
tipo: datos
negocio: motoshop
estado: vigente
actualizado: 2026-12-16
fuente: ["motoshop-app/api/tenants.yaml", "motoshop-app/api/src/motoshop_api/llm/qa_chat.py", "motoshop-app/api/src/motoshop_api/llm/tools.py", "motoshop-app/api/src/motoshop_api/metrics/repo_duckdb.py", "pipeline/gold.py", "pipeline/silver.py", "scripts/capture_new_sales.py", "infra/asegurar_captura_dia.ps1", "infra/AUTO_PULL_SETUP.md", "docs/contexto-proyecto.md", "docs/EDA-2026-06.md", "docs/analisis-rag-asistente-v2-2026-12-15.md"]
---

## ¿Qué es MotoShop y qué vende?

MotoShop es un almacén de repuestos y accesorios para moto en Colombia. Usa SgHermes como sistema de punto de venta y contabilidad, instalado en la PC del negocio; ahí quedan las facturas de venta, las compras a proveedores, el catálogo de productos, los pagos y los gastos.

En la validación del 16 de diciembre de 2026, el catálogo de MotoShop tenía 6.659 productos. Además de repuestos físicos incluye servicios, como el servicio técnico, que pueden aparecer en los rankings de ventas; el asistente los distingue de los productos físicos que se guardan en inventario. En el último año, MotoShop registró compras a 29 proveedores.

La aplicación de MotoShop incluye ventas diarias y mensuales, inventario, análisis, clasificación ABC, productos dormidos, cohortes de clientes, pronóstico de demanda, plan de compras, vendedores, alertas, conciliación de transferencias bancarias, resumen diario y el asistente.

## ¿Desde cuándo hay datos de MotoShop y qué datos hay?

Según el análisis de los datos hecho en junio de 2026, el historial de ventas de MotoShop empieza el 11 de enero de 2024.

La base de análisis de MotoShop tiene:

- facturas de venta con sus líneas, cantidades, valores, descuentos, IVA y costo;
- formas de pago de cada factura;
- devoluciones POS (clase S16), que se restan de las ventas por día y por producto;
- facturas de compra con sus líneas y el proveedor;
- el catálogo de productos con precios, costos, unidad de medida, grupo, línea y bodega;
- los gastos registrados como comprobantes de egreso.

No tiene los datos de contacto de los clientes ni el arqueo de caja. Las facturas anuladas están en los datos, pero se excluyen de los cálculos de ventas, compras y stock.

## ¿Por qué MotoShop casi no tiene clientes identificados?

En MotoShop casi todas las ventas se facturan a consumidor final, sin el NIT o la cédula del comprador. En la validación del 16 de diciembre de 2026, para el último año:

- el 97,2 % del valor vendido no tenía cliente identificado;
- el 95,4 % de las facturas válidas tampoco;
- solo 11 clientes tenían NIT, y 8 de ellos compraron dos o más veces;
- los clientes recurrentes hicieron apenas el 2,3 % de las ventas.

Por eso, en MotoShop los rankings de clientes, los clientes recurrentes y las cohortes muestran a muy pocas personas y no representan a la clientela. El asistente lo advierte en sus respuestas cuando más del 90 % de las ventas no tiene cliente identificado.

Solo las ventas facturadas con el NIT o la cédula del comprador permiten seguir a un cliente a lo largo del tiempo.

## ¿Cómo se registra el vendedor en MotoShop?

En MotoShop el punto de venta exige el vendedor: cada venta lleva el vendedor real, que es el usuario de SgHermes que facturó. En la validación del 16 de diciembre de 2026, el 0 % de las ventas estaba sin vendedor asignado.

Por eso en MotoShop sí se puede analizar el desempeño por vendedor. El asistente entrega, para cada vendedor, el número de facturas, el total vendido y el ticket promedio, para el último día con datos, la última semana, el mes o todo el histórico. Usa solo facturas válidas, sin anuladas ni duplicadas, y por defecto muestra hasta 50 vendedores.

La aplicación de MotoShop también tiene una sección de vendedores. En MasVital, en cambio, casi ninguna factura trae vendedor y ese análisis no está disponible en el asistente.

## ¿Cómo se calcula el stock de MotoShop?

En MotoShop el stock no se toma de la existencia que muestra SgHermes. Se calcula así: todo lo comprado según las facturas de compra válidas, menos todo lo vendido según las facturas de venta válidas.

Consecuencias:

- Es una estimación. Lo que no pase por una factura de compra o de venta, como un ajuste de inventario, no se refleja.
- Puede quedar negativo si se vendió más de lo que se registró como comprado. En la validación del 16 de diciembre de 2026 había 60 productos con stock negativo entre los primeros 5.200 revisados.
- Las ventas descuentan stock pocos minutos después de capturadas, pero las compras nuevas solo suman cuando corre la reconstrucción completa, de madrugada o al encender la PC.

El asistente lo aclara en sus respuestas con una frase como «stock estimado con compras hasta [fecha] menos ventas hasta [fecha]».

## ¿Cada cuánto llegan las ventas de MotoShop a la aplicación?

Las ventas de MotoShop llegan a la nube por una captura automática que corre en la PC del almacén:

- cada 5 minutos entre las 7:00 a. m. y las 5:45 p. m.;
- cada 2 minutos entre las 5:50 p. m. y las 11:50 p. m.

La captura de día funciona desde el 15 de diciembre de 2026. Antes solo corría en la franja de la noche, y si la PC se apagaba antes de las 5:50 p. m., las ventas del día no aparecían en la nube; por ejemplo, el 15 de diciembre la nube solo tenía una factura de ese día.

Además, cada madrugada a las 2:00 a. m. y cada vez que se enciende la PC corre una reconstrucción completa, que vuelve a leer ventas, compras y catálogo. Si la PC está apagada, no llega nada nuevo hasta que se vuelva a encender.

## ¿Qué funciones del asistente tiene MotoShop que MasVital no tiene?

Además de lo que comparten los dos negocios (ventas, inventario, compras, productos, clientes, análisis, caja y estado de los datos), el asistente de MotoShop tiene:

- desempeño por vendedor;
- comparación directa entre dos períodos;
- alertas de quiebre de stock ordenadas por urgencia;
- distribución ABC y clasificación ABC/XYZ;
- cohortes de clientes, que aportan poco por los pocos clientes identificados;
- resumen del pronóstico de demanda, además de las alertas de desviación por categoría.

MotoShop no tiene control de lotes y vencimientos: esa función existe solo para MasVital.

Las devoluciones POS (clase S16) sí están en los datos de MotoShop: se restan de las ventas por día y por producto, y las notas de devolución no se cuentan como facturas de venta.
