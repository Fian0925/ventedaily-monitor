-- One row per WIB day. Only the final successful sample at or before
-- 18:00 is used. Never carry forward stale data across a monitoring gap.
create table if not exists public.daily_stock_closes (
    close_date date primary key,
    sampled_at timestamptz not null,
    stocks jsonb not null check (jsonb_typeof(stocks) = 'object' and stocks <> '{}'::jsonb),
    check (sampled_at at time zone 'Asia/Jakarta'
        between close_date + time '17:45' and close_date + time '18:00')
);
alter table public.daily_stock_closes enable row level security;
revoke all on public.daily_stock_closes from public, anon, authenticated;
grant select, insert, update, delete on public.daily_stock_closes to service_role;

create or replace function public.capture_daily_stock_close()
returns trigger language plpgsql security invoker set search_path = '' as $$
declare
    local_sample timestamp := new.updated_at at time zone 'Asia/Jakarta';
    statuses jsonb;
begin
    if local_sample::time not between time '17:45' and time '18:00' then
        return new;
    end if;

    select jsonb_object_agg(k, v->>'stock') into statuses
    from jsonb_each(new.data) as item(k, v)
    where v->>'stock' in ('Aman','Ready','Habis');
    if statuses is null then return new; end if;

    insert into public.daily_stock_closes (close_date, sampled_at, stocks)
    values (local_sample::date, new.updated_at, statuses)
    on conflict (close_date) do update
        set sampled_at = excluded.sampled_at, stocks = excluded.stocks
        where daily_stock_closes.sampled_at < excluded.sampled_at;

    delete from public.daily_stock_closes where close_date < local_sample::date - 34;
    return new;
exception when others then
    -- A reporting failure must not roll back stock monitoring or notifications.
    raise warning 'Daily close unavailable: %', sqlstate;
    return new;
end;
$$;
revoke execute on function public.capture_daily_stock_close() from public, anon, authenticated;
grant execute on function public.capture_daily_stock_close() to service_role;

create or replace trigger stock_snapshot_daily_close
    after insert or update of data, updated_at on public.stock_snapshot
    for each row when (new.id = 'latest')
    execute function public.capture_daily_stock_close();

notify pgrst, 'reload schema';
