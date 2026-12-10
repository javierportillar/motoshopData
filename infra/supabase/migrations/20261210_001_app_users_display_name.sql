-- Separate the name shown on receipts from the username used to sign in.
alter table public.app_users
    add column if not exists display_name text not null default '';

comment on column public.app_users.display_name is
    'Optional human-readable name shown as the cashier on POS receipts.';

notify pgrst, 'reload schema';
