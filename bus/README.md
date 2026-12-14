# Bus del entorno dev (nodos ↔ auditor)

Rama **huérfana** `bus/dev-env`. No se mergea nunca con otra rama.

- El código y las instrucciones viajan por `feat/dev-env-deployment`, en `infra/dev_env/`.
- Por acá solo viaja coordinación.

## Este bus es PÚBLICO

Por el bus solo van **conteos y estados**. Nunca van:
- rutas, nombres de cuentas o usuarios ni nombres de archivos de prod;
- puertos, IPs, *hosts* ni nombres de tareas;
- contenido de los reportes;
- credenciales.

El reporte completo de cada PC se queda en esa PC, y el operador se lo lleva al auditor a mano.

## Formato

Un archivo nuevo por mensaje; nunca se edita uno enviado.

- **Nombre:** `bus/<nodo>/outbox/NNNN-<nodo>-<AAAAMMDDTHHMMZ>.md`. El auditor escribe en `bus/<nodo>/inbox/`.
- **Contenido:** el formato está en `infra/dev_env/fase0/INSTRUCCIONES_PC_FASE0.md` §4 (rama `feat/dev-env-deployment`). Máximo 25 líneas.

## Montaje en una PC

Siempre en una carpeta aparte, **nunca en el repo de prod**: el guardián despliega la rama que esté activa.

```powershell
git clone --single-branch --branch bus/dev-env <url del repo> C:\Fase0Dev\canal
```
