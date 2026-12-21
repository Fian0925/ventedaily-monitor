-- Run after supabase_setup.sql. No promotion is enabled by this migration.
alter table public.subscription_plans
    add column if not exists promo_id text,
    add column if not exists promo_price bigint,
    add column if not exists promo_start timestamptz,
    add column if not exists promo_end timestamptz,
    add column if not exists promo_quota integer,
    add column if not exists promo_new_only boolean not null default false,
    add column if not exists promo_enabled boolean not null default false;

alter table public.payment_requests
    add column if not exists promo_id text,
    add column if not exists normal_price bigint,
    add column if not exists promo_expires_at timestamptz;
create index if not exists payment_requests_promo_idx on public.payment_requests (promo_id)
    where promo_id is not null;
create index if not exists payment_requests_customer_idx on public.payment_requests (chat_id, status);

-- Null caller is the billing admin preview. Pending invoices reserve a slot
-- only until their deadline. Submitted payments keep it while under review.
create or replace function public.monitor_plan_offers(p_chat_id text)
returns jsonb language sql volatile security invoker set search_path = '' as $$
    with instant as materialized (select clock_timestamp() as ts), offers as (
        select s.*, q.used as promo_used, q.paid as promo_paid,
            case
                when s.promo_id is null then 'none'
                when s.promo_end <= instant.ts then 'ended'
                when not s.promo_enabled then 'paused'
                when not s.is_active then 'inactive'
                when s.promo_price is null or s.promo_price <= 0 or s.promo_price >= s.price
                     or s.promo_start is null or s.promo_end is null or s.promo_start >= s.promo_end then 'invalid'
                when s.promo_start > instant.ts then 'scheduled'
                when q.redeemed or (s.promo_new_only and exists (
                    select 1 from public.payment_requests h where h.chat_id = p_chat_id and h.status = 'paid'
                )) then 'ineligible'
                when q.used >= s.promo_quota and not q.reserved then 'full'
                else 'active'
            end as promo_state
        from public.subscription_plans s cross join instant
        cross join lateral (
            select count(*) as used, count(*) filter (where r.status = 'paid') as paid,
                coalesce(bool_or(r.chat_id = p_chat_id and r.status <> 'pending'), false) as redeemed,
                coalesce(bool_or(r.chat_id = p_chat_id and r.status = 'pending'), false) as reserved
            from public.payment_requests r
            where r.promo_id = s.promo_id and (
                r.status in ('waiting_verification','processing','paid')
                or (r.status = 'pending' and r.promo_expires_at > instant.ts)
            )
        ) q
        where s.is_active or p_chat_id is null
    )
    select coalesce(jsonb_agg(to_jsonb(o) order by o.sort_order, o.duration_days, o.code), '[]'::jsonb)
    from offers o;
$$;

-- Serialize checkouts for the same customer, then the same plan. Reprice
-- after acquiring both locks. Never replace an unpaid QR without consent.
create or replace function public.create_monitor_invoice(
    p_chat_id text, p_username text, p_invoice text, p_code text,
    p_amount bigint, p_days integer, p_promo_id text
) returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
    v_plan public.subscription_plans%rowtype;
    v_bill public.payment_requests%rowtype;
    v_state text;
    v_promo text;
    v_price bigint;
begin
    if nullif(p_chat_id, '') is null then raise exception 'Missing customer'; end if;
    perform pg_advisory_xact_lock(hashtextextended('checkout:' || p_chat_id, 0));
    select * into v_plan from public.subscription_plans
        where code = p_code and is_active for update;
    if not found then return '{"error":"changed"}'::jsonb; end if;
    select * into v_bill from public.payment_requests
        where chat_id = p_chat_id and (status in ('waiting_verification','processing')
            or (status = 'pending' and (promo_expires_at is null or promo_expires_at > clock_timestamp())))
        order by (status <> 'pending') desc, created_at desc limit 1 for update;
    if found then
        if v_bill.status <> 'pending' or
            (v_bill.plan_code = p_code and v_bill.amount = p_amount and v_bill.duration_days = p_days
             and v_bill.promo_id is not distinct from p_promo_id) then
            return to_jsonb(v_bill);
        end if;
        return '{"error":"pending"}'::jsonb;
    end if;

    select item->>'promo_state' into v_state
        from jsonb_array_elements(public.monitor_plan_offers(p_chat_id)) item
        where item->>'code' = p_code;
    v_price := v_plan.price;
    if v_state = 'active' then
        v_promo := v_plan.promo_id;
        v_price := v_plan.promo_price;
    end if;
    if p_promo_id is distinct from v_promo or p_amount is distinct from v_price
       or p_days is distinct from v_plan.duration_days
       or (v_promo is not null and v_plan.promo_end <= clock_timestamp()) then
        return '{"error":"changed"}'::jsonb;
    end if;

    insert into public.payment_requests (
        invoice, chat_id, username, plan_code, plan_name, plan_type, duration_days,
        amount, status, normal_price, promo_id, promo_expires_at
    ) values (
        p_invoice, p_chat_id, coalesce(p_username,''), p_code, v_plan.name, v_plan.plan_type,
        v_plan.duration_days, v_price, 'pending', v_plan.price, v_promo,
        case when v_promo is not null then clock_timestamp() + interval '30 minutes' end
    ) returning * into v_bill;
    return to_jsonb(v_bill);
end;
$$;

-- Use the same plan lock as checkout so an expiring reservation cannot
-- move to verification at the same time it is being offered to someone else.
create or replace function public.submit_monitor_promo(p_invoice text, p_chat_id text)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
    v_bill public.payment_requests%rowtype;
begin
    perform 1 from public.subscription_plans s join public.payment_requests r on s.code = r.plan_code
        where r.invoice = p_invoice and r.chat_id = p_chat_id and r.promo_id is not null for update of s;
    if not found then return null; end if;
    update public.payment_requests set status = 'waiting_verification', submitted_at = clock_timestamp()
        where invoice = p_invoice and chat_id = p_chat_id and status = 'pending'
            and promo_expires_at > clock_timestamp()
        returning * into v_bill;
    if not found then return null; end if;
    return to_jsonb(v_bill);
end;
$$;

revoke execute on function public.monitor_plan_offers(text),
    public.create_monitor_invoice(text,text,text,text,bigint,integer,text),
    public.submit_monitor_promo(text,text) from public, anon, authenticated;
grant execute on function public.monitor_plan_offers(text),
    public.create_monitor_invoice(text,text,text,text,bigint,integer,text),
    public.submit_monitor_promo(text,text) to service_role;
notify pgrst, 'reload schema';
