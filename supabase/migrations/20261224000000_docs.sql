-- 백엔드 문서 저장소(app/doc_store.py). 서비스 키로만 접근한다: RLS 를 켜고 정책을 두지 않는다.
create table if not exists public.docs (
  path       text primary key,
  parent     text not null,
  data       jsonb not null,
  updated_at timestamptz not null default now()
);
create index if not exists docs_parent_path on public.docs (parent, path);
alter table public.docs enable row level security;
revoke all on public.docs from anon, authenticated;
grant select, insert, update, delete on public.docs to service_role;
