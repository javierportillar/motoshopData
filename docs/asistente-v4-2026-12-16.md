# Asistente v4 (2026-12-16)

Parte de la v3 (`asistente-v3-2026-12-16.md`) y de la propuesta
(`propuesta-asistente-v4-2026-12-16.md`). El orden salió del margen medido en
el A/B v2 contra v3 con datos reales del mismo día:

1. Respaldo del modelo: 4–7 % de las preguntas quedaban sin respuesta por
   caídas del proveedor.
2. Elección de herramientas: la primera herramienta fallaba en 7–12 %.
3. Verificador de cifras: el contador marcaba 25–52 % de las respuestas, pero
   en una muestra eran cuentas correctas, redondeos o cifras del turno
   anterior; no apareció ninguna inventada.
4. Consistencia entre herramientas.

## 1. Interruptores nuevos

Se agregan a los de v3 (`ASSISTANT_V3` o `agent.v3` en `tenants.yaml`) y
entran con `all`. Versión registrada en la traza: `4.0.0`.

| Interruptor | Qué hace |
|---|---|
| `reintento_modelo` | Si el proveedor corta la conexión, responde 429/5xx o devuelve vacío, reintenta una vez en el mismo proveedor antes del respaldo, solo si quedan 20 s o más. Los timeouts y los 402/403 no se reintentan. |
| `respaldo_datos` | Si el modelo falla después de que las herramientas trajeron datos, muestra esos datos (cifras y primeras filas, sin interpretar) en vez de «el proveedor no está disponible». |
| `familias_tools` | Con `seleccion_tools`: si una de las mejores herramientas es de compras, proveedores, ventas, productos o clientes, ofrece la familia entera (hasta 18 herramientas). |
| `verificar_cifras` | Si quedan cifras que no salen de los datos ni de una cuenta con ellos, el modelo hace una revisión. Se queda la revisada solo si tiene menos cifras sin explicar y conserva al menos el 60 % del texto. |

## 2. Arreglos que aplican aunque todo esté apagado

- **Router:** «¿cómo nos fue en noviembre? cuánto vendimos, cuántas facturas»
  respondía con el listado de **compras** (la palabra «facturas» bastaba). Ahora
  sin una palabra de compra no es un listado de compras.
- **Router:** el resumen del módulo de análisis respondía «todos los productos
  con el proveedor» y «proveedores de este año» con un top de 3 del mes en
  curso. Las listas completas y los períodos que esa regla no lee pasan al
  modelo, que tiene `get_listado_productos` y `get_proveedores_resumen`.
- **Ventas del día y del mes** (`get_kpis_today`, `get_kpis_month`): usan la
  misma base que el tablero (válidas, sin S16, sin duplicadas, devoluciones
  restadas). En MotoShop el chat daba 0,6–4,3 % más que el tablero en
  septiembre a noviembre; ahora coinciden en los dos negocios. El SQL del
  tablero no cambia: la definición pasó a `net_sales_headers_sql`.
- **Traza:** `cifras_sin_respaldo_tras_calculo` además de `cifras_sin_respaldo`
  (que conserva su sentido). Acepta redondeos según la precisión mostrada,
  cifras de la respuesta anterior y cuentas entre números respaldados
  (cociente, participación, variación, diferencia, suma). Tres números
  inventados y coherentes entre sí no se respaldan unos a otros.

## 3. Consistencia entre herramientas

`evals/consistency_eval.py --tenant T --duckdb RUTA` corre, sin modelo, pares
que deben dar la misma cifra y mide los que difieren por definición.

| Comprobación | MotoShop | MasVital |
|---|---|---|
| Ventas y facturas del mes, chat contra tablero (4 meses) | 8/8 iguales (antes +0,6 % a +4,3 %) | 8/8 iguales |
| Ventas del mes, `get_kpis_month` contra `compare_periods` | 2/2 iguales | no habilitada |
| Compras del mes, listado contra resumen de proveedores | iguales | iguales |
| Reparto por vendedor contra ventas del mes | +1,1 % (no resta devoluciones) | — |
| Caja contra ventas del día de corte | −62 % el 16-dic (ver abajo) | iguales |

Hallazgo fuera del asistente: en MotoShop el cierre de caja (la misma función
del tablero) rotula como «total vendido» solo las facturas con pago
registrado: el 16-dic, $425.700 de 3 facturas contra $1.124.400 de las 5
facturas del día. No se tocó porque cambia el tablero.

## 4. Resultados

A/B en vivo con las copias de R2 del 16-dic, 3 repeticiones, conjunto
completo (golden + ciego), mismo modelo. v3 = `seleccion_tools,seguimientos`;
v4 = lo mismo más los cuatro interruptores. Los dos brazos ya tienen los
arreglos de la sección 2 (aplican a todos), así que la diferencia es solo la
de los interruptores. `evals/run_live.py` y el comparador pareado (IC 95 %
por bootstrap sobre las medias por caso).

| Medida | MasVital v3 → v4 | MotoShop v3 → v4 |
|---|---|---|
| Puntaje de checks | 0,96 → 0,98, **mejor** (IC +0,004 a +0,027) | 0,97 → 1,00, **mejor** (IC +0,012 a +0,043) |
| Primera herramienta correcta | 93,5 % → 99,2 % | 90,7 % → 97,7 % |
| Sin respuesta («no disponible») | 17,1 % → 12,2 % | 8,5 % → 0 % |
| Tokens por pregunta | 16.661 → 18.506 (+11 %), peor | 14.398 → 18.514 (+29 %), peor |
| Tokens pagados enteros | 8.365 → 9.089 (+9 %), peor | 7.831 → 9.503 (+21 %), peor |
| Tiempo p50 / p95 | 19,3 / 47,6 s → 18,3 / 55,9 s, sin diferencia demostrable | 17,5 / 52,6 s → 21,3 / 60,0 s, **peor** (+3,8 s, IC +1,4 a +6,2) |
| Respuestas con cifras que no salen de ninguna cuenta | 4,9 % → 4,9 % | 14,0 % → 15,5 % |

En MasVital parte de las «sin respuesta» son preguntas de vencimientos: esos
datos están en Supabase y la PC de prueba no tiene acceso.

Qué hizo cada interruptor (corridas donde se activó):

| | MasVital | MotoShop |
|---|---|---|
| `reintento_modelo` | 10 caídas del proveedor recuperadas | 8 |
| `respaldo_datos` | 4 respuestas con datos en vez de «no disponible» | 3 |
| `verificar_cifras` | 6 revisiones, 1 aceptada; +6.200 tokens y +4 s cada una | 25 revisiones, 7 aceptadas; +9.400 tokens y +10 s cada una |
| Corridas sin ninguno activo | +1.367 tokens, −1,0 s | +3.269 tokens (mediana +623 por caso respondido), +0,8 s |

La revisión de cifras explica casi la mitad del costo extra de MotoShop
(+1.824 de +4.115 tokens por pregunta) y todo el aumento de tiempo, y no
bajó la proporción de respuestas con cifras sin explicar: lo que queda son
sobre todo proyecciones («a este ritmo cerraría en…»), que el modelo mantiene
después de revisar. El resto del costo viene de las familias (más
herramientas ofrecidas por llamada) y de responder preguntas que antes
fallaban: una respuesta completa cuesta más que un «no disponible».

## 5. Decisión

- **Primera ola v4:** `reintento_modelo`, `respaldo_datos` y `familias_tools`
  junto con la primera ola de v3 (`seleccion_tools,seguimientos`). Estimado
  con las corridas de arriba, sin la revisión: la misma mejora de respuesta
  con unos +4–9 % de tokens y sin tiempo extra salvo cuando un reintento
  rescata una respuesta.
- **`verificar_cifras` apagado.** El código queda y la medida
  `cifras_sin_respaldo_tras_calculo` va en la traza de todos los turnos. Si en
  producción las cifras sin explicar resultan ser errores y no proyecciones,
  se prueba de nuevo con una instrucción para proyecciones.
- Los arreglos de la sección 2 entran con el merge, para todos.
- Al activar en los nodos, confirmar en la traza: `reintentado`,
  `respaldo_datos`, tokens y tiempo por turno contra la semana anterior.
