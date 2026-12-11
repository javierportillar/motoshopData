# Fixtures offline del portal de Bancolombia

Estos fixtures sirven para pruebas sin navegador ni conexión al banco. El
fragmento `cuentas.html` reproduce la estructura compartida por el operador el
11 dic 2026: la cuenta se abre desde `div.account-item__account[role="button"]`
y su nombre aparece en un `<p aria-hidden="true">`. Se omitieron los números
de cuenta y los saldos.

| Fixture | Qué representa |
|---|---|
| `cuentas.html` | Dos botones de cuenta con el nombre en un elemento hijo. |
| `movimientos_pagina1.html` | Primera página de "Tus movimientos", con Siguiente habilitado. |
| `movimientos_pagina2.html` | Segunda página de movimientos, con Siguiente deshabilitado. |
| `login_otp.html` | La pantalla de verificación de dos pasos. |

Los fixtures de movimientos y login siguen siendo aproximaciones de las
pantallas observadas. Las pruebas offline cubren el contrato del scraper, pero
una corrida viva sigue siendo necesaria para confirmar el estado actual del
portal.

Los selectores viven en `portal_pages.py` (`PortalContract`). El parser recibe
las celdas de cada fila, así que solo cambia si el portal modifica el número o
el significado de las columnas.
