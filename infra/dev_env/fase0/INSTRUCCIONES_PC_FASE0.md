# Fase 0 del entorno dev: inventario de esta PC

Haz el inventario de esta PC, que es **solo de lectura**, y repórtalo por el bus.

- **Tienes permiso para correr tú mismo los comandos de estos pasos.**
- No cambias nada de prod.
- El operador solo interviene para aceptar la confirmación de Windows al abrir la ventana de administrador y, si hace falta, para escribir la clave de MySQL en esa ventana.

## 0. Dónde está todo

Todo está en el repo `javierportillar/motoshopData`, que es **público**:

| Rama | Qué tiene | Carpeta en esta PC | Uso |
|---|---|---|---|
| `feat/dev-env-deployment` | El script de inventario, en `infra/dev_env/fase0/` | `C:\Fase0Dev\codigo` | Solo lectura |
| `bus/dev-env` (huérfana) | El bus: `bus/<nodo>/inbox` y `bus/<nodo>/outbox` | `C:\Fase0Dev\canal` | Lees el inbox y escribes en el outbox |

El auditor escribe en `bus/<nodo>/inbox/`, y tú respondes en `bus/<nodo>/outbox/`.

**Como el bus es público, por él solo viajan conteos y estados.** El reporte completo se queda en esta PC y el operador se lo lleva al auditor.

## 1. Identifica la PC

| Nodo | PC | Usuario | Repo de prod (no se toca) | Remoto |
|---|---|---|---|---|
| `motoshop` | SERVER | MotoShop | `C:\Users\MotoShop\Documents\javidevmoto\motoshopData` | `github` |
| `masvital` | ProDesk | ProDesk | `C:\Users\ProDesk\Documents\javdevmasv\motoshopData` | `origin` |

Confírmalo con `$env:COMPUTERNAME` y `$env:USERNAME`. Si no coincide con ninguna fila, te detienes y avisas.

## 2. Reglas

1. **El repo de prod no se toca.** Tampoco su `bus-wt`: nada de checkout, pull, merge, commit, stash, reset ni clean.
   - El guardián despliega la rama que esté activa: un checkout de estas ramas en el repo de prod llevaría otro código a prod.
   - Solo lees la rama activa y el tipo de remoto (paso 1).
   - No ejecutes `git remote -v`: la URL puede traer una credencial.
2. **No tocas nada que esté corriendo:** API, MySQL, sgHermes, túnel, tareas programadas ni servicios. No reinicias la PC ni cierras procesos.
3. **Nunca ves ni escribes claves.**
   - No abres `.env`, `users.yaml`, `my.ini` ni archivos de credenciales.
   - La clave de MySQL la escribe el operador en la ventana del script: nunca en el chat ni en el bus.
4. **Ventanas de administrador, solo para correr el script de inventario** (pasos 4, 5 y 9).
5. **Escribes solo en `C:\Fase0Dev`.**
6. **Si otra sesión está trabajando en esta PC** sobre el repo de prod o el bus, te detienes y avisas.
7. **No instalas nada.** No cambias configuración de Windows, Git ni GitHub.
8. **En el bus nunca van:** rutas, nombres de cuentas o usuarios, nombres de archivos de prod, puertos, IPs, *hosts*, nombres de tareas, contenido del reporte ni credenciales. **Solo conteos y estados**, como en §4.

## 3. Pasos

1. **Comprobar (solo lectura).**
   - Anota la PC, el usuario, la hora y la rama activa del repo de prod (`git -C "<repo de prod>" rev-parse --abbrev-ref HEAD`).
   - Anota el tipo de remoto y si esta sesión es de administrador, sin mostrar la URL:
     ```powershell
     $u = git -C "<repo de prod>" config --get remote.<remoto>.url
     if ($u -match '^(git@|ssh://)') { 'ssh' } elseif ($u -match '^https://[^/@]+@') { 'https-con-credencial' } else { 'https' }
     Remove-Variable u
     ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
     ```
   - Si el remoto da `https-con-credencial`, **no sigas con el paso 2**: avisa al operador. Esa credencial no se copia a otra carpeta.
   - Crea `C:\Fase0Dev` y `C:\Fase0Dev\resultados`.
2. **Bajar las dos ramas**, con el mismo tipo de URL que el remoto de prod:
   - ssh: `git@github.com:javierportillar/motoshopData.git`;
   - https: `https://github.com/javierportillar/motoshopData.git`.

   ```powershell
   git clone --depth 1 --single-branch --branch feat/dev-env-deployment <url> C:\Fase0Dev\codigo
   git clone --single-branch --branch bus/dev-env <url> C:\Fase0Dev\canal
   ```
   Si ya existen, `git -C <carpeta> pull --ff-only`. Si algo falla, anota el error exacto, sin URL ni credenciales.
3. **Leer el último mensaje** de `C:\Fase0Dev\canal\bus\<nodo>\inbox\`. Trae el commit esperado del script. Comprueba:
   - `git -C C:\Fase0Dev\codigo rev-parse HEAD` es ese commit;
   - `git -C C:\Fase0Dev\codigo status --porcelain` sale vacío.

   **Si no se cumplen las dos cosas, no corres nada** y envías `TIPO: bloqueo`.
4. **Correr el inventario en su propia ventana.** Así no depende del tiempo máximo de tus comandos:
   ```powershell
   $ps1 = 'C:\Fase0Dev\codigo\infra\dev_env\fase0\inventario_fase0.ps1'
   $argumentos = "-NoProfile -ExecutionPolicy Bypass -File `"$ps1`" -Salida `"C:\Fase0Dev\resultados`""
   Start-Process powershell -Verb RunAs -ArgumentList $argumentos
   ```
   - Windows pide confirmación: dile al operador que la acepte.
   - Si la rechaza o falla, córrelo sin administrador (`Start-Process powershell -ArgumentList $argumentos`) y anota `Admin: no`.
   - Tarda unos minutos. El script escribe el reporte al terminar: revisa cada 30 segundos si apareció `C:\Fase0Dev\resultados\F0_<PC>_<fecha>.txt`.
   - Si a los 20 minutos no aparece, envías `TIPO: bloqueo`.
5. **Segunda pasada con la clave de MySQL, solo si hace falta.**
   - Hace falta si el reporte dice `root SIN clave via localhost: no entra` y también `via 127.0.0.1: no entra`. En ese caso faltan las cuentas, los motores y los tamaños de MySQL.
   - Si no aparece ninguna línea `root SIN clave`, el script no encontró el cliente de MySQL: no hay segunda pasada, y lo anotas en `Raro`.
   - Pídele al operador que escriba la clave en la ventana que abres así:
     ```powershell
     Start-Process powershell -Verb RunAs -ArgumentList ($argumentos + ' -PedirClaveMySQL')
     ```
   - Él la escribe en esa ventana, o pulsa Enter para omitirla. Tú nunca la pides en el chat.
   - Espera el reporte nuevo y usa siempre el más reciente.
6. **Leer el reporte y sacar los conteos.** El reporte **no se copia** al canal.
   ```powershell
   $rep = Get-ChildItem C:\Fase0Dev\resultados\F0_*.txt | Sort-Object LastWriteTime | Select-Object -Last 1
   $txt = Get-Content $rep.FullName
   $i = ($txt | Select-String -SimpleMatch 'RESUMEN PARA DECIDIR' | Select-Object -Last 1).LineNumber
   ($txt[$i..($txt.Count - 1)] | Select-String -SimpleMatch 'RAM total' | Select-Object -First 1).Line.Trim()
   $txt[$i..($txt.Count - 1)] | Select-String '^\s+\[([A-Z0-9-]+)\]' | ForEach-Object { $_.Matches[0].Groups[1].Value } | Group-Object | ForEach-Object { '{0}={1}' -f $_.Name, $_.Count }
   ```
   - La primera línea que imprime es la de RAM; las demás son los conteos por código. Un código que no aparece vale 0.
   - Si ves algo que parezca una clave (`password=`, `pwd=`, `token`, `secret`, `IDENTIFIED BY` o cadenas largas al azar), avísale al operador.
7. **Enviar el mensaje** desde `C:\Fase0Dev\canal`:
   - crea `bus/<nodo>/outbox/NNNN-<nodo>-<AAAAMMDDTHHMMZ>.md`, con el formato de §4 y `TIPO: cierre`;
   - `git add bus`, luego `git commit -m "bus(<nodo>): NNNN fase0"`, luego `git pull --rebase` y `git push`;
   - **anota si el push funcionó o falló**, sin credenciales: ese dato sirve para cuando los repos se vuelvan privados. Si falló, díselo al operador.
8. **Avisar al operador** de que el reporte completo está en `C:\Fase0Dev\resultados` y que se lo lleve al auditor.
9. **Monitor de un día** (opcional; recomendado en MasVital).
   - Ábrelo así: `Start-Process powershell -Verb RunAs -ArgumentList ($argumentos + ' -MonitorMinutos 480')`.
   - Esa ventana queda abierta 8 horas y deja `F0_<PC>_<fecha>_monitor.csv`.
   - Al terminar, mandas un `avance` con la RAM libre mínima y el promedio de CPU del CSV. El CSV también se lo lleva el operador.
10. **Responder al auditor.**
    - Mientras la sesión siga abierta, revisa el inbox cada 10 minutos (`git -C C:\Fase0Dev\canal pull --ff-only`).
    - Responde con conteos, estados y comandos, nunca con detalle del reporte.
    - Si te pide algo que rompa §2, no lo haces y se lo dices.

## 4. Formato del mensaje

Un archivo nuevo por mensaje; nunca se edita uno ya enviado. `NNNN` es correlativo, de 4 dígitos, por nodo. Máximo 25 líneas.

```
FROM: motoshop | masvital
TO: auditor
SEQ: 0001
TIPO: avance | consulta | bloqueo | cierre
REQUIERE_RESPUESTA: si | no
REFS: commit <sha del script> · reporte F0_<PC>_<fecha>

Hice: <pasos y horas>
Admin: si | no · Clave MySQL: no hizo falta | escrita | omitida
Remoto de prod: ssh | https · clon: ok | falla · push al bus: ok | falla
Rama activa del repo de prod: <rama>
Alertas: B3=n B4=n B5=n B8=n H6=n PUERTO=n
Contexto: CTX-B1=n CTX-B2=n CTX-D8=n CTX-PRIV=n INFO=n
RAM total <MB> · minima libre <MB> · comprometida <%>
Raro: <una línea, sin rutas ni nombres; o "nada">
```
