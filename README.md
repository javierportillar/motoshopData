# MotoShop + MasVital

Plataforma multi-tenant para dashboards y operación del POS web sobre `sgHermes`. Las transacciones se escriben en el MySQL local de cada negocio; la analítica se sirve desde DuckDB en R2.

## Mapa del sistema

![Mapa de arquitectura de MotoShop y MasVital](docs/diagrams/system-map.svg)

| Repositorio | Responsabilidad |
|---|---|
| `motoshopData` (este repo) | API compartida de analítica y ERP, ETL e infraestructura Windows de MotoShop. |
| [`frontfambus`](https://github.com/javierportillar/frontfambus) | PWA multi-tenant: dashboards, navegación, POS, facturas y administración. |
| [`masvitalData`](https://github.com/javierportillar/masvitalData) | ETL y operación Windows del tenant MasVital. |

## Flujos principales

### Venta, transferencia y anulación

![Flujo de venta, verificación de transferencia y anulación](docs/diagrams/sales-flow.svg)

La transferencia usa la forma de pago activa etiquetada `CONSIGNACION BANCO`; no se fija un código de `sgHermes`. Verificar una transferencia con `erp-cash` no da permiso para escribir movimientos de caja. Movimientos también muestra anulaciones hechas manualmente en `sgHermes`.

### Actualización de analítica

![Flujo de actualización y publicación de analítica](docs/diagrams/analytics-flow.svg)

El usuario `api_read` del pipeline es solo de lectura. El POS escribe por una ruta ERP separada. Render usa el artefacto `metrics` para las consultas habituales cuando está habilitado y conserva `gold` como respaldo.

### Asistente y RAG v4

![Flujo del asistente v4 y fuentes de información](docs/diagrams/assistant-flow.svg)

El asistente consulta cifras y listados en DuckDB por empresa. La primera ola de v4 está habilitada para MotoShop y MasVital. Selecciona herramientas relevantes, entiende preguntas de seguimiento, amplía la búsqueda a herramientas relacionadas y reintenta fallos recuperables del modelo. Si el modelo falla después de consultar datos, muestra los resultados disponibles.

La revisión automática de cifras con el modelo permanece apagada. La traza registra cifras sin respaldo después de cálculos. La búsqueda documental híbrida de texto y vectores está implementada y deshabilitada en ambos negocios. Consulta las [decisiones y mediciones de v4](docs/asistente-v4-2026-12-16.md) y la [configuración de herramientas](motoshop-app/api/tenants.yaml).

## Qué está disponible

| Área | Estado |
|---|---|
| Multi-tenant | Selector, branding y navegación adaptan el frontend al tenant autorizado. |
| Ventas y caja | Vistas mensual y diaria, detalle de facturas, comparativas y cierre de caja. |
| Verificación bancaria | Job asíncrono en el nodo del negocio; resultado visible y vinculado a la factura. |
| Comprobantes | Foto opcional comprimida en el navegador y guardada en `pos-comprobantes`, un bucket privado. |
| Anulaciones | Implementadas con motivo, idempotencia y reversión de saldos e inventario. Requieren el grant MySQL indicado abajo. |
| MasVital | Tenant habilitado con ETL propio; algunas funciones analíticas siguen desactivadas hasta que se decida habilitarlas. |

## Despliegue y datos

| Componente | Fuente / destino |
|---|---|
| Frontend | Vercel despliega desde `frontfambus/main`. |
| API compartida | Render despliega desde `motoshopData/main`. |
| ERP y ETL | Corren en el nodo Windows de cada negocio. Los cambios de ETL se actualizan por auto-pull. |
| Artefactos R2 | `{tenant}_gold.duckdb`, `{tenant}_metrics.duckdb`, `{tenant}_pipeline_runs.duckdb`. |

**Anulaciones:** aplicar [`F8-005-grant_app_writer_annulment.sql`](infra/migrations/F8-005-grant_app_writer_annulment.sql) con un usuario MySQL administrador en cada base local. El auto-pull no ejecuta migraciones SQL. Después, falta validar una factura y una anulación reales en cada negocio.

## Referencias

| Necesitas… | Consulta… |
|---|---|
| Guía del frontend, navegación y POS | [`frontfambus/README.md`](https://github.com/javierportillar/frontfambus/blob/main/README.md) |
| Pipeline y operación de MasVital | [`masvitalData/README.md`](https://github.com/javierportillar/masvitalData/blob/main/README.md) |
| Estado y tareas pendientes | [`PENDIENTES.md`](PENDIENTES.md) · [`SEGUIMIENTO.md`](SEGUIMIENTO.md) |
| Planes y decisiones | [`docs/MASTER.md`](docs/MASTER.md) · [`docs/plan-multi-tenant.md`](docs/plan-multi-tenant.md) |
| Contratos HTTP | Swagger de la API en `/docs`. |

## Desarrollo local

- API: guía en [`INICIAR_AGENTE.md`](INICIAR_AGENTE.md) y variables en [`motoshop-app/api/.env.example`](motoshop-app/api/.env.example).
- Frontend: sigue las instrucciones del [README de `frontfambus`](https://github.com/javierportillar/frontfambus/blob/main/README.md).
- Pipeline: se ejecuta desde cada repo de datos; consulta sus README antes de operar un PC de negocio.

El proyecto mantiene una infraestructura de costo recurrente bajo usando planes gratuitos. Los límites y condiciones de cada servicio pueden cambiar.
