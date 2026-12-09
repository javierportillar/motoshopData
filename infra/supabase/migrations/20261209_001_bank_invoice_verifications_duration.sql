-- Guarda en Supabase cuánto tardó la verificación bancaria de una factura,
-- para que el tiempo sea visible desde cualquier dispositivo y tras recargar.

alter table public.bank_invoice_verifications
  add column if not exists duracion_segundos integer
    check (duracion_segundos is null or duracion_segundos >= 0);
