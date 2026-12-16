-- Reglas de gastos por tercero (NIT o cédula): ganan sobre la cuenta para
-- todos los egresos de ese tercero. Sirve para mercancía registrada en una
-- cuenta de gasto y para egresos que salen y entran a la misma caja.
alter table public.gastos_reglas drop constraint if exists gastos_reglas_tipo_check;
alter table public.gastos_reglas
  add constraint gastos_reglas_tipo_check check (tipo in ('cuenta', 'tercero', 'categoria'));

comment on column public.gastos_reglas.tipo is
  'cuenta: clave = prefijo PUC; tercero: clave = NIT/cédula; valor = categoría o no_gasto. '
  'categoria: clave = categoría; valor = fuente (sghermes | manual).';
