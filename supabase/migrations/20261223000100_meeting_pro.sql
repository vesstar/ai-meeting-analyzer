-- Run in the SQL Editor of the dedicated meeting analyzer project.
begin;

create table if not exists public.meetings (
    id uuid primary key default gen_random_uuid(),
    digest text not null unique check (digest ~ '^[0-9a-f]{64}$'),
    filename text not null,
    source text not null check (source in ('manual', 'yandex')),
    created_at timestamptz not null default now()
);

create table if not exists public.meeting_results (
    meeting_id uuid not null references public.meetings on delete cascade,
    engine text not null check (engine in ('local', 'openai')),
    model text not null check (model in ('gpt-6-luna', 'gpt-6-sol')),
    status text not null check (status in ('processing', 'ready', 'error')),
    transcript jsonb,
    transcription_cost jsonb,
    summary jsonb,
    error text,
    primary key (meeting_id, engine),
    check (status <> 'ready' or (transcript is not null and summary is not null))
);

-- Keep source references only until download/cleanup. Never store signed URLs.
create table if not exists public.meeting_jobs (
    id uuid primary key default gen_random_uuid(),
    created_at timestamptz not null default now(),
    started_at timestamptz,
    meeting_id uuid references public.meetings on delete cascade,
    source text not null check (source in ('manual', 'yandex')),
    filename text,
    yandex_url text,
    storage_path text unique,
    engine text not null check (engine in ('local', 'openai')),
    model text not null check (model in ('gpt-6-luna', 'gpt-6-sol')),
    status text not null default 'queued' check (status in
        ('queued','downloading','transcribing','summarizing','ready','duplicate','error')),
    error text,
    check (source = 'manual' and yandex_url is null or source = 'yandex' and storage_path is null),
    check (status <> 'queued' or coalesce(storage_path, yandex_url) is not null),
    check (status not in ('ready','duplicate') or meeting_id is not null)
);

create index if not exists meeting_jobs_pending on public.meeting_jobs (created_at, id)
    where status = 'queued';
create index if not exists meeting_jobs_meeting on public.meeting_jobs (meeting_id);
create unique index if not exists meeting_jobs_active_url on public.meeting_jobs (yandex_url, engine)
    where status in ('queued','downloading','transcribing','summarizing');

create table if not exists public.meeting_worker (
    id boolean primary key default true check (id),
    last_seen_at timestamptz not null default now()
);

alter table public.meetings enable row level security;
alter table public.meeting_results enable row level security;
alter table public.meeting_jobs enable row level security;
alter table public.meeting_worker enable row level security;
revoke all on public.meetings, public.meeting_results, public.meeting_jobs, public.meeting_worker
    from public, anon, authenticated;
grant select, insert, update, delete on public.meetings, public.meeting_results,
    public.meeting_jobs, public.meeting_worker to service_role;

-- Atomic FIFO claim. The worker calls this only when idle.
create or replace function public.claim_meeting_job()
returns setof public.meeting_jobs
language sql security invoker set search_path = ''
as $$
    update public.meeting_jobs as j
    set status = 'downloading', started_at = now()
    where j.id = (
        select q.id from public.meeting_jobs as q where q.status = 'queued'
        order by q.created_at, q.id limit 1 for update skip locked
    )
    returning j.*;
$$;
revoke all on function public.claim_meeting_job() from public, anon, authenticated;
grant execute on function public.claim_meeting_job() to service_role;

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('meeting-uploads', 'meeting-uploads', false, 50000000, array['video/mp4','video/webm'])
on conflict (id) do nothing;

do $$
begin
    if not exists (
        select 1 from storage.buckets where id = 'meeting-uploads' and not public
        and file_size_limit = 50000000 and allowed_mime_types = array['video/mp4','video/webm']
    ) then
        raise exception 'Check existing meeting-uploads bucket permissions and limits';
    end if;
end $$;
notify pgrst, 'reload schema';
commit;

select 'OK' as setup, id as bucket, public as is_public, file_size_limit as max_bytes
from storage.buckets where id = 'meeting-uploads';
