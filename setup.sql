create table if not exists public.app_data (
  key text primary key,
  value text not null
);

alter table public.app_data enable row level security;

revoke all on public.app_data from public, anon, authenticated;
grant select, insert, update on public.app_data to anon;

drop policy if exists "app_data anon read" on public.app_data;
drop policy if exists "app_data anon insert" on public.app_data;
drop policy if exists "app_data anon update" on public.app_data;

create policy "app_data anon read"
  on public.app_data
  for select
  to anon
  using (key = 'museBridge');

create policy "app_data anon insert"
  on public.app_data
  for insert
  to anon
  with check (
    key = 'museBridge'
    and octet_length(value) <= 16777216
  );

create policy "app_data anon update"
  on public.app_data
  for update
  to anon
  using (key = 'museBridge')
  with check (
    key = 'museBridge'
    and octet_length(value) <= 16777216
  );

create or replace function public.muse_bridge_fingerprint(
  doc_key text default 'museBridge'
)
returns table(seq bigint, doc_hash text, doc_bytes integer)
language sql
security definer
set search_path = public
as $$
  select coalesce((value::jsonb->>'seq')::bigint, 0),
         md5(value),
         octet_length(value)
  from public.app_data
  where key = doc_key;
$$;

revoke all on function public.muse_bridge_fingerprint(text) from public;
grant execute on function public.muse_bridge_fingerprint(text)
  to anon, authenticated;
