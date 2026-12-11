# Evidencia — Fix anulación POS: preflight 1064 + F8-006 (masvital, 2026-12-11)

## Resumen

Dos defectos distintos bloqueaban la anulación POS:

1. **Código (1064)**: el dry-run del INSERT de auditoría generaba
   `INSERT INTO motanudoc (...) SELECT ... WHERE 1 = 0`. MySQL 5.0.45 rechaza un
   `SELECT` sin `FROM` cuando hay `WHERE` (ERROR 1064). Afectaba a **todas** las
   anulaciones, en efectivo y financiadas.
2. **Permiso (1143/1142)**: `app_writer` tenía solo `UPDATE` sobre
   `financiacion`; el `WHERE numfin/codclas` exige `SELECT` en esas columnas.
   Afectaba solo a facturas financiadas.

El pago EFECTIVO no era la causa: explicaba la ruta (sin filas de financiación,
el preflight llegaba al INSERT de `motanudoc` y fallaba con 1064).

## Cambios desplegados

| Commit | Descripción |
|---|---|
| `698696b` | `fix(erp): harden annulment preflight for MySQL 5.0` — `FROM DUAL` en el dry-run del INSERT; `MOTANU_MAX_LEN=300` (columna real `varchar(300)`, evita 1406 en el apply MyISAM); tests herméticos. |
| `c2ecd11` | `fix(db): grant app writer SELECT on financiacion for annulment preflight` — migración `F8-006` + test de migraciones. |
| `f3f328c` | `test(erp): integration regression for MySQL 5.0 annulment preflight` — prueba real: forma con `FROM DUAL` ejecuta 0 filas; forma vieja lanza 1064. |

## Migración F8-006

Aplicada en `masvital` con el runner (`--database masvital --user root`):

```
applied F8-004-grant_app_writer_erp.sql
applied F8-005-grant_app_writer_annulment.sql
applied F8-006-grant_app_writer_financiacion_select.sql
```

- `app_migration_state` quedó alineado: `F8-001` … `F8-006`.
- `SHOW GRANTS FOR 'app_writer'@'localhost'`:
  - `GRANT SELECT, UPDATE ON masvital.financiacion`
  - `GRANT INSERT ON masvital.motanudoc`
- `F8-004`/`F8-005` estaban aplicadas manualmente pero sin registro; el runner
  las registró (GRANT idempotente).

## Validación

- `pytest` herméticos (preflight + guards + migraciones): **40 passed**.
- Integración real MySQL 5.0.45 (schema temporal `motoshop_erp_annul_test`):
  **2 passed**.
- Dry-run real como `app_writer` en `masvital`:
  - `INSERT ... FROM DUAL WHERE 1=0` sobre `motanudoc` → **0 filas**, sin 1064.
  - `UPDATE financiacion ... AND 1=0` → **0 filas**, sin 1143/1142.
- Deploy Guardian: `infra/logs/deployed_sha.txt` = `f3f328c`, `/health` 200.

## Sobre REA (aclaración)

**REA no es una pantalla ni el endpoint del POS.** REA es el *Reverse Engineering
Agent* (`rea-agents@6.7.0`, repo `morluto/rea`), documentado en
`docs/hermes/evidence/rea_commands.md`, usado para inspeccionar `SgHermes.exe`.

- En esta sesión **no se ejecutó REA**.
- El endpoint consultado fue `GET /api/erp/pos/sales` (`list_pos_sales`), que es
  el read del POS y **no** equivale a REA.
- Para validar la lógica de anulación con REA haría falta descompilar
  `SgHermes.exe` (hoy: `inspect-managed-members` falla por el presupuesto de
  64 MB y `ilspycmd` no está instalado).

## Pendiente (decisión humana)

- **FVP4846/FVP4847**: estados parciales previos (stock no restaurado, journal
  `PENDING`). Decidir **completar** la anulación o **revertir** a estado `B` +
  journal `FAILED`. No se tocaron.
- **MotoShop (`motoshop2024`)**: aplicar la serie F8 cuando la PC esté accesible.
- **FVP4850**: anulada manualmente en Hermes; no se reintentó ni se modificó.
