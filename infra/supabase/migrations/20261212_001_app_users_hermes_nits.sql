-- Link each app user to the SgHermes third party (terceros.nitter) that sells
-- in each business. The POS writes it to facventas.nitvend/venfven/codemp, so
-- SgHermes and Movimientos show the real seller instead of the company.
-- Shape: {"motoshop": "1116274616", "masvital": "59312669"}.
alter table public.app_users
    add column if not exists hermes_nits jsonb not null default '{}'::jsonb;

comment on column public.app_users.hermes_nits is
    'Per-tenant SgHermes seller NIT (terceros.nitter) used by POS sales.';

notify pgrst, 'reload schema';
