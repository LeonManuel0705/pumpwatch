create table if not exists public.cap_sources (
    url      text primary key,
    active   boolean not null default true,
    note     text not null default '',
    added_at timestamptz not null default now()
);

create table if not exists public.cap_pending (
    request_id bigint primary key,
    url        text not null,
    sent_at    timestamptz not null default now()
);

create table if not exists public.cap_snapshots (
    id           bigserial primary key,
    url          text not null,
    requested_at timestamptz not null,
    status_code  integer,
    content_hash text,
    content      text,
    error        text
);

create index if not exists idx_cap_snapshots_url_time on public.cap_snapshots (url, requested_at desc);

alter table public.cap_sources   enable row level security;
alter table public.cap_pending   enable row level security;
alter table public.cap_snapshots enable row level security;

revoke all on public.cap_sources, public.cap_pending, public.cap_snapshots from anon, authenticated;
revoke all on sequence public.cap_snapshots_id_seq from anon, authenticated;

-- A body is stored only when it differs from the last stored one, so polling an unchanged page costs a hash
create or replace function public.ingest_cap_snapshots(p_grace interval default '5 minutes')
returns integer language plpgsql security definer set search_path = public, net as $$
declare
    v_pending  record;
    v_response record;
    v_hash     text;
    v_done     integer := 0;
begin
    for v_pending in
        select request_id, url, sent_at from cap_pending order by sent_at for update
    loop
        select status_code, content, timed_out, error_msg, created into v_response
        from net._http_response where id = v_pending.request_id;

        if not found then
            continue when v_pending.sent_at > now() - p_grace;
            insert into cap_snapshots (url, requested_at, error)
            values (v_pending.url, v_pending.sent_at, 'no response arrived');
        elsif v_response.error_msg is not null or v_response.timed_out then
            insert into cap_snapshots (url, requested_at, status_code, error)
            values (v_pending.url, v_response.created, v_response.status_code,
                    coalesce(v_response.error_msg, 'request timed out'));
        else
            v_hash := encode(sha256(convert_to(coalesce(v_response.content, ''), 'UTF8')), 'hex');
            insert into cap_snapshots (url, requested_at, status_code, content_hash, content, error)
            values (
                v_pending.url, v_response.created, v_response.status_code, v_hash,
                case when v_response.status_code = 200 and v_hash is distinct from (
                    select content_hash from cap_snapshots
                    where url = v_pending.url and content is not null
                    order by id desc limit 1)
                then v_response.content end,
                case when v_response.status_code <> 200 then format('HTTP %s', v_response.status_code) end);
        end if;

        delete from net._http_response where id = v_pending.request_id;
        delete from cap_pending where request_id = v_pending.request_id;
        v_done := v_done + 1;
    end loop;
    return v_done;
end;
$$;

create or replace function public.fetch_cap_sources()
returns integer language plpgsql security definer set search_path = public, net as $$
declare
    v_url        text;
    v_request_id bigint;
    v_sent       integer := 0;
begin
    perform ingest_cap_snapshots();

    for v_url in select url from cap_sources where active order by url loop
        continue when exists (select 1 from cap_pending where url = v_url);
        select net.http_get(
            url := v_url,
            headers := jsonb_build_object('User-Agent', 'pumpwatch/1.0 (research project; non-commercial)'),
            timeout_milliseconds := 25000
        ) into v_request_id;
        insert into cap_pending (request_id, url) values (v_request_id, v_url);
        v_sent := v_sent + 1;
    end loop;
    return v_sent;
end;
$$;

revoke execute on function public.ingest_cap_snapshots(interval) from public, anon, authenticated;
revoke execute on function public.fetch_cap_sources() from public, anon, authenticated;

create or replace view public.cap_health as
select
    (select count(*) from public.cap_sources where active)                     as active_sources,
    (select max(requested_at) from public.cap_snapshots where status_code = 200) as last_success,
    (select error from public.cap_snapshots order by id desc limit 1)          as last_error,
    (select count(distinct content_hash) from public.cap_snapshots
      where status_code = 200)                                                 as versions;

revoke all on public.cap_health from anon, authenticated;
grant select on public.cap_health to anon, authenticated;
