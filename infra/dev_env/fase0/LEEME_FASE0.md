# Fase 0 del entorno dev: inventario (solo lectura)

La Fase 0 **no cambia nada**. Mide lo necesario para decidir si cada PC puede tener un nodo dev y qué hay que cerrar antes (B3–B8 del plan).

En el reporte, las alertas con `CTX` son **contexto en pausa** (claves y exposición, §3.2 del plan): se anotan, pero no bloquean nada.

## 1. En cada PC del negocio (MotoShop y MasVital)

1. **Copia el script.** Pasa `inventario_fase0.ps1` a la PC con Radmin, por ejemplo al Escritorio.
2. **Abre PowerShell como administrador.** Clic derecho en el menú Inicio → *Windows PowerShell (administrador)*.
3. **Córrelo con el negocio abierto, a una hora normal de trabajo:**

   ```powershell
   powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\Desktop\inventario_fase0.ps1" -PedirClaveMySQL
   ```

   - Si root entra sin clave, no te pregunta nada. Queda anotado como contexto (`CTX-B1`).
   - Si te pide la clave de root de MySQL, escríbela tú. No se muestra en pantalla, no se guarda en disco ni en el reporte, y se borra al terminar. Si no la tienes a mano, presiona Enter: el inventario sale igual, solo sin contar cuentas.
   - Tarda 1–2 minutos y deja `F0_<PC>_<fecha>.txt` en el Escritorio.
4. **Mide la RAM durante el día (opcional, recomendado en MasVital).** En otra ventana de administrador:

   ```powershell
   powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\Desktop\inventario_fase0.ps1" -MonitorMinutos 480
   ```

   La ventana debe quedar abierta; puedes minimizarla. Deja además `F0_<PC>_<fecha>_monitor.csv`, con RAM libre, CPU y los 3 programas que más memoria usan en cada minuto.
5. **Mándame los archivos.** Pásalos a tu laptop y déjalos en `C:\Users\javie\PROG\dat_empre\fase0_dev\resultados\`.

**Qué no hace el script:**
- No crea usuarios, tareas ni servicios, y no cambia permisos.
- En MySQL solo hace `SELECT` y `SHOW`.
- No copia datos de clientes.
- No muestra claves ni tokens: las líneas de comandos se enmascaran. De los archivos de configuración solo dice qué usuario de base de datos usan y si guardan una clave (sí/no).

**Qué mide:**

| Tema | Detalle |
|---|---|
| Equipo | RAM, CPU, disco y horario real de encendido |
| Tareas programadas | Con qué usuario y nivel corren. Si el guardián o el AutoPull corren elevados, es B4. |
| Procesos y puertos | Si 3307 y 8100 están libres para dev |
| MySQL | Qué usuario usa sgHermes (por las conexiones abiertas y las conexiones ODBC), motores y tamaño de las bases. De paso, cuentas sin clave (contexto). |
| Permisos | Qué carpetas de prod dejan entrar a cualquier usuario: el repo, los datos de MySQL, sgHermes, los respaldos. Ahí se le niega el acceso al usuario `dev` (B3). |
| Archivos de prod | Si existen y a qué hora se generan el snapshot DuckDB y los respaldos |
| Git | Rama actual (B8) y cómo baja cada PC el código hoy: tipo de remoto y si hay credencial guardada, sin mostrarla. Sirve para cuando vuelvas privados los repos. |

## 2. Paneles (los reviso contigo o los revisas tú)

| # | Dónde | Qué mirar (sin cambiar nada) |
|---|---|---|
| B6 | **Vercel** → proyecto de prod → *Settings* | - *Git*: rama de producción y *Ignored Build Step*. <br>- *Environment Variables*: qué variables aplican a *Preview*. <br>- *Deployments*: si ya hay deploys de *Preview* de otras ramas. |
| B7 | **Render** → *Workspace* | - Plan de cada servicio de prod (*Free* o pago). <br>- Rama y *Auto-Deploy*. <br>- *PR Previews*. <br>- En *Billing*, horas gratis usadas en el mes. <br>- Cómo está conectado el repo: por la app de GitHub o por URL pública. Si es por URL pública, al volver privado el repo hay que reconectarlo. |
| — | **Cloudflare** → *Zero Trust* | Túneles existentes y sus *hostnames* |
| — | **Supabase** | ✅ Ya revisado: hay 1 proyecto activo y 3 pausados. El plan gratis permite 2 activos. |

## 3. Contexto: al volver privados los repos

Claves y exposición quedan en pausa (§3.2 del plan). Esto es solo para que el auto-deploy de prod no se corte el día que vuelvas privados los repos:

1. **Mira la sección 12 del reporte de cada PC.** Dice cómo baja el código (`tipo de remoto`). Si aparece `CTX-PRIV`, esa PC baja por HTTPS sin credencial en la URL: puede que tenga una guardada en Windows, o puede que no.
2. **ANTES de cambiar la visibilidad, deja lista la credencial de cada PC.**
   - Los guardianes también **suben** a la rama del bus, así que la credencial debe permitir escribir: una *deploy key* de solo lectura no sirve.
   - En el repo de prod de cada PC, con el usuario de prod, corre `git ls-remote origin` y `git push --dry-run origin HEAD:refs/heads/<rama del bus>`. Los dos deben pasar sin pedir nada.
   - Sin credencial, el guardián de MasVital puede quedarse esperando la ventana de credenciales. En F2 se le agrega lo que ya tiene el de MotoShop para evitarlo.
   - Después del cambio, repite los dos comandos. Si algo falla, vuelve a público, que tarda segundos. Mientras tanto, prod sigue corriendo con la última versión; solo deja de actualizarse.
3. **Render y Vercel** siguen funcionando si están conectados por la app de GitHub. Si alguno usa una URL pública, hay que reconectarlo.
4. **Con GitHub Free y repos privados no hay reglas de rama.** `main` se protege con el *hook* local, las reglas de Claude Code y la alarma (§5 del plan).
