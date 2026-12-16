-- Calificación de las respuestas del asistente (👍/👎 y qué falló).
-- Una fila por respuesta y usuario: volver a calificar la reemplaza.
-- answer_id = agent_messages.request_id de la respuesta calificada.
-- Sólo la API (service_role) la lee y escribe; ver motoshop_api/llm/feedback.py.
create table if not exists public.agent_feedback (
  id bigint generated always as identity primary key,
  tenant_id text not null,
  user_id text not null,
  answer_id text not null check (length(trim(answer_id)) > 0),
  conversation_id uuid references public.agent_conversations(id) on delete set null,
  rating text not null check (rating in ('up', 'down')),
  reason text check (reason in ('dato_incorrecto', 'no_entendio', 'incompleta', 'lenta', 'otro')),
  comment text check (comment is null or length(comment) <= 500),
  -- Copia de la traza al calificar (versión de prompt/tools/modelo, ruta, tools):
  -- permite comparar versiones aunque el mensaje se borre.
  trace jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint agent_feedback_owner_answer_key unique (tenant_id, user_id, answer_id)
);
create index if not exists agent_feedback_tenant_created_idx
  on public.agent_feedback (tenant_id, created_at desc);

alter table public.agent_feedback enable row level security;
revoke all on table public.agent_feedback from public, anon, authenticated;
grant select, insert, update, delete on table public.agent_feedback to service_role;

comment on table public.agent_feedback is
  'Server-only: calificación 👍/👎 de cada respuesta del asistente, con motivo y la traza versionada.';
