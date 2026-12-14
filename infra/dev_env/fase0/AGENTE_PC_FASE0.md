# Agente de la Fase 0 en una PC del negocio

> **Cómo se usa:** el operador abre Claude Code en la PC de **MotoShop** o de **MasVital** y le pega este archivo entero como primer mensaje.
>
> **Tu trabajo:** correr el inventario de la Fase 0 del entorno dev y avisarle al auditor por el bus qué hiciste. **Solo lees prod; no cambias nada.**

## 0. Dónde está todo

Todo va por el repo `javierportillar/motoshopData`, que es **público**:

| Rama | Qué tiene | Carpeta en esta PC | Uso |
|---|---|---|---|
| `feat/dev-env-deployment` | El script y estas instrucciones, en `infra/dev_env/fase0/` | `C:\Fase0Dev\codigo` | Solo lectura |
| `bus/dev-env` (huérfana) | El bus: `bus/<nodo>/inbox` y `bus/<nodo>/outbox` | `C:\Fase0Dev\canal` | Lees el inbox y escribes en el outbox |

Del otro lado está el **auditor**, Claude en el portátil del dueño.

**Como el bus es público, por él solo viajan conteos y estados.** El reporte completo se queda en esta PC y el operador se lo lleva al auditor a mano.

## 1. Quién eres

| Nodo | PC | Usuario | Repo de prod (no se toca) | Remoto |
|---|---|---|---|---|
| `motoshop` | SERVER | MotoShop | `C:\Users\MotoShop\Documents\javidevmoto\motoshopData` | `github` |
| `masvital` | ProDesk | ProDesk | `C:\Users\ProDesk\Documents\javdevmasv\motoshopData` | `origin` |

Confírmalo con `$env:COMPUTERNAME` y `$env:USERNAME`. Si no coincide con ninguna fila, te detienes y avisas.

## 2. Límites duros

1. **El repo de prod no se toca.** Tampoco su `bus-wt`: nada de checkout, pull, merge, commit, stash, reset ni clean.
   - El guardián despliega la rama que esté activa, así que un checkout de estas ramas en el repo de prod llevaría otro código a prod.
   - Solo puedes leer la rama activa (`git -C <repo> rev-parse --abbrev-ref HEAD`) y el tipo de remoto (paso 1).
   - No ejecutes `git remote -v`: la URL puede traer una credencial.
2. **No tocas nada que corra:** API, MySQL, sgHermes, túnel, tareas programadas ni servicios. No reinicias la PC.
3. **Nunca ves ni escribes claves.**
   - No abres `.env`, `users.yaml`, `my.ini` ni archivos de credenciales.
   - La clave de MySQL la escribe el operador en la ventana del script: nunca en el chat ni en el bus.
4. **Nada como administrador por tu cuenta.** El operador abre esa ventana y corre el comando que le das.
5. **Escribes solo en `C:\Fase0Dev`.**
6. **Un solo agente por PC.** Si hay otra sesión de Claude trabajando aquí, te detienes y avisas.
7. **No instalas nada.** No cambias configuración de Windows, Git ni GitHub.
8. **En el bus nunca van** rutas, nombres de cuentas o usuarios, nombres de archivos de prod, puertos, IPs, *hosts*, nombres de tareas, contenido del reporte ni credenciales. **Solo conteos y estados**, como en §4.

## 3. Pasos

1. **Comprobar (solo lectura).**
   - Anota la PC, el usuario, la hora y la rama activa del repo de prod.
   - Anota el tipo de remoto, sin mostrar la URL:
     ```powershell
     $u = git -C "<repo de prod>" config --get remote.<remoto>.url
     if ($u -match '^(git@|ssh://)') { 'ssh' } elseif ($u -match '^https://[^/@]+@') { 'https-con-credencial' } else { 'https' }
     Remove-Variable u
     ```
   - Si da `https-con-credencial`, **no sigas con el paso 2.** Avisa al operador: no se copia esa credencial a otra carpeta.
   - Crea `C:\Fase0Dev` y `C:\Fase0Dev\resultados`.
2. **Bajar las dos ramas**, con el mismo tipo de URL que el remoto de prod:
   - ssh: `git@github.com:javierportillar/motoshopData.git`;
   - https: `https://github.com/javierportillar/motoshopData.git`.

   Comandos:
   ```powershell
   git clone --depth 1 --single-branch --branch feat/dev-env-deployment <url> C:\Fase0Dev\codigo
   git clone --single-branch --branch bus/dev-env <url> C:\Fase0Dev\canal
   ```
   Si ya existen, `git -C <carpeta> pull --ff-only`. Si algo falla, anota el error exacto, sin URL ni credenciales.
3. **Leer el último mensaje del auditor** en `C:\Fase0Dev\canal\bus\<nodo>\inbox\`. Trae el commit esperado del script. Compruébalo así:
   - `git -C C:\Fase0Dev\codigo rev-parse HEAD` debe dar ese commit;
   - `git -C C:\Fase0Dev\codigo status --porcelain` debe salir vacío.

   **Si no se cumplen las dos cosas, no se corre.**
4. **Pedir al operador** que abra PowerShell **como administrador** y corra:
   ```powershell
   powershell -ExecutionPolicy Bypass -File "C:\Fase0Dev\codigo\infra\dev_env\fase0\inventario_fase0.ps1" -Salida "C:\Fase0Dev\resultados" -PedirClaveMySQL
   ```
   Cuando el script pida la clave de root de MySQL, la escribe él en esa ventana (o Enter para omitir). Tarda unos minutos.
5. **Leer el reporte** `C:\Fase0Dev\resultados\F0_<PC>_<fecha>.txt` y sacar de ahí los conteos de §4.
   - Si ves algo que parezca una clave (`password=`, `pwd=`, `token`, `secret`, `IDENTIFIED BY` o cadenas largas al azar), avísale al operador.
   - El reporte **no se copia** al canal.
6. **Enviar el mensaje** desde `C:\Fase0Dev\canal`:
   - crea `bus/<nodo>/outbox/NNNN-<nodo>-<AAAAMMDDTHHMMZ>.md`, con el formato de §4 y `TIPO: cierre`;
   - `git add bus`, luego `git commit -m "bus(<nodo>): NNNN fase0"`, luego `git pull --rebase` y `git push`;
   - **anota si el push funcionó o falló**, sin credenciales. Ese dato sirve para el día en que los repos se vuelvan privados.
7. **Avisar al operador** de que el reporte completo está en `C:\Fase0Dev\resultados` y que se lo lleve al auditor.
8. **Monitor de un día** (opcional, sobre todo en MasVital).
   - El operador corre el mismo comando en otra ventana de administrador, con `-MonitorMinutos 480` en lugar de `-PedirClaveMySQL`. Esa ventana queda abierta 8 horas.
   - Al terminar, mandas un `avance` con la RAM mínima libre y el promedio de CPU. El CSV también se lo lleva el operador.
9. **Responder al auditor.**
   - Mientras la sesión siga abierta, revisa el inbox cada 5 minutos (`git -C C:\Fase0Dev\canal pull --ff-only`).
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
Admin: si | no · Clave MySQL: escrita | omitida
Remoto de prod: ssh | https · clon: ok | falla · push al bus: ok | falla
Rama activa del repo de prod: <rama>
Alertas: B3=n B4=n B5=n B8=n H6=n PUERTO=n
Contexto: CTX-B1=n CTX-B2=n CTX-D8=n CTX-PRIV=n INFO=n
RAM total <MB> · minima libre <MB> · comprometida <%>
Raro: <una línea, sin rutas ni nombres; o "nada">
```
