-- Reglas de cada negocio para los gastos del balance que salen de SgHermes.
--   tipo = 'cuenta':    clave = cuenta o prefijo del PUC; valor = categoría o 'no_gasto'.
--   tipo = 'categoria': clave = categoría; valor = 'sghermes' o 'manual'
--                       (sin fila = 'auto': SgHermes si ese mes tiene egresos, si no lo manual).
-- Sólo la API (service_role) la lee y escribe; ver motoshop_api/gastos/fuentes.py.
create table if not exists public.gastos_reglas (
  id bigint generated always as identity primary key,
  tenant varchar(50) not null,
  tipo text not null check (tipo in ('cuenta', 'categoria')),
  clave text not null check (length(trim(clave)) > 0),
  valor text not null check (length(trim(valor)) > 0),
  updated_by varchar(100),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint gastos_reglas_tenant_tipo_clave_key unique (tenant, tipo, clave)
);

alter table public.gastos_reglas enable row level security;
revoke all on table public.gastos_reglas from public, anon, authenticated;
grant select, insert, update, delete on table public.gastos_reglas to service_role;

comment on table public.gastos_reglas is
  'Server-only: cómo cuenta el balance cada cuenta de egresos de SgHermes y de qué fuente sale cada categoría de gasto.';
