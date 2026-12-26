-- The exposed entry points are invokers; only this private operation runs
-- with elevated privileges. Authorization is enforced again inside the transaction.
create function teamledger_private.save_expense(
    p_team_id uuid, p_expense_id uuid, p_amount_minor bigint,
    p_description text, p_expense_date date, p_splits jsonb
) returns uuid
language plpgsql security definer set search_path = ''
as $$
declare
    actor uuid := auth.uid();
    actor_role text;
    target public.expenses%rowtype;
    target_id uuid;
    split_count integer;
    distinct_count integer;
    split_total numeric;
begin
    if actor is null or coalesce(auth.jwt() ->> 'is_anonymous', 'false') = 'true' then
        raise exception 'Authentication required' using errcode = '42501';
    end if;
    -- Hold the membership role stable until the mutation commits.
    select m.role into actor_role
    from public.team_memberships m
    where m.team_id = p_team_id and m.user_id = actor
    for share;
    if not found or actor_role not in ('owner', 'approver', 'member') then
        raise exception 'Expense write not permitted' using errcode = '42501';
    end if;

    if p_expense_id is not null then
        select e.* into target
        from public.expenses e where e.team_id = p_team_id and e.id = p_expense_id
        for update;
        if not found or target.submitted_by <> actor then
            raise exception 'Expense not found' using errcode = '42501';
        end if;
        if target.status <> 'pending' then
            raise exception 'Expense is no longer pending' using errcode = 'PT409';
        end if;
    end if;

    if p_amount_minor is null or p_amount_minor <= 0
        or p_description is null or char_length(btrim(p_description)) not between 1 and 500
        or p_expense_date is null then
        raise exception 'Invalid expense' using errcode = '22023';
    end if;
    if jsonb_typeof(p_splits) is distinct from 'array' then
        raise exception 'Splits must be an array' using errcode = '22023';
    end if;
    if jsonb_array_length(p_splits) not between 1 and 100 then
        raise exception 'Select between 1 and 100 participants' using errcode = '22023';
    end if;
    if exists (
        select 1 from jsonb_array_elements(p_splits) as item
        where jsonb_typeof(item) is distinct from 'object'
            or jsonb_typeof(item -> 'user_id') is distinct from 'string'
            or (item ->> 'user_id') !~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
            or jsonb_typeof(item -> 'amount_minor') is distinct from 'number'
            or (item ->> 'amount_minor') !~ '^[1-9][0-9]{0,18}$'
    ) then
        raise exception 'Invalid split allocation' using errcode = '22023';
    end if;
    select count(*), count(distinct s.user_id), sum(s.amount_minor)
    into split_count, distinct_count, split_total
    from jsonb_to_recordset(p_splits) as s(user_id uuid, amount_minor numeric);
    if split_count <> distinct_count or split_total is distinct from p_amount_minor::numeric then
        raise exception 'Splits must be unique and sum to the expense' using errcode = '22023';
    end if;
    if exists (
        select 1 from jsonb_to_recordset(p_splits) as s(user_id uuid)
        left join public.team_memberships m on m.team_id = p_team_id and m.user_id = s.user_id
        where m.user_id is null
    ) then
        raise exception 'Split participant not in team' using errcode = '22023';
    end if;

    if p_expense_id is null then
        insert into public.expenses(team_id, submitted_by, amount_minor, description, expense_date)
        values (p_team_id, actor, p_amount_minor, btrim(p_description), p_expense_date)
        returning id into target_id;
    else
        target_id := p_expense_id;
        update public.expenses
        set amount_minor = p_amount_minor, description = btrim(p_description),
            expense_date = p_expense_date, updated_at = now()
        where team_id = p_team_id and id = target_id;
        delete from public.expense_splits where team_id = p_team_id and expense_id = target_id;
    end if;
    insert into public.expense_splits(team_id, expense_id, user_id, amount_minor)
    select p_team_id, target_id, s.user_id, s.amount_minor::bigint
    from jsonb_to_recordset(p_splits) as s(user_id uuid, amount_minor numeric);
    -- Existing audit triggers run in this same transaction. No budget debit
    -- occurs until approval.
    return target_id;
end;
$$;
revoke all on function teamledger_private.save_expense(uuid, uuid, bigint, text, date, jsonb)
    from public, anon, authenticated;
grant execute on function teamledger_private.save_expense(uuid, uuid, bigint, text, date, jsonb)
    to authenticated;

create function public.submit_expense(
    p_team_id uuid, p_amount_minor bigint, p_description text, p_expense_date date, p_splits jsonb
) returns uuid language sql security invoker set search_path = ''
as $$
    select teamledger_private.save_expense(
        p_team_id, null::uuid, p_amount_minor, p_description, p_expense_date, p_splits
    );
$$;
create function public.edit_pending_expense(
    p_team_id uuid, p_expense_id uuid, p_amount_minor bigint,
    p_description text, p_expense_date date, p_splits jsonb
) returns uuid language plpgsql security invoker set search_path = ''
as $$
begin
    if p_expense_id is null then
        raise exception 'Expense ID required' using errcode = '22023';
    end if;
    return teamledger_private.save_expense(
        p_team_id, p_expense_id, p_amount_minor, p_description, p_expense_date, p_splits
    );
end;
$$;
revoke all on function public.submit_expense(uuid, bigint, text, date, jsonb)
    from public, anon, authenticated;
revoke all on function public.edit_pending_expense(uuid, uuid, bigint, text, date, jsonb)
    from public, anon, authenticated;
grant execute on function public.submit_expense(uuid, bigint, text, date, jsonb)
    to authenticated;
grant execute on function public.edit_pending_expense(uuid, uuid, bigint, text, date, jsonb)
    to authenticated;
