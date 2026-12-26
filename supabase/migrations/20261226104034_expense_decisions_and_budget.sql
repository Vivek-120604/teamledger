-- Lock ordering: membership, expense (when applicable), then budget.
-- Public RPCs are security invokers; elevated operations stay private.
create function teamledger_private.transition_expense(
    p_team_id uuid, p_expense_id uuid, p_action text
) returns uuid
language plpgsql security definer set search_path = ''
as $$
declare
    actor uuid := auth.uid();
    actor_role text;
    target public.expenses%rowtype;
begin
    if actor is null or coalesce(auth.jwt() ->> 'is_anonymous', 'false') = 'true' then
        raise exception 'Authentication required' using errcode = '42501';
    end if;
    if p_action is null or p_action not in ('approve', 'reject', 'reimburse') then
        raise exception 'Invalid expense action' using errcode = '22023';
    end if;
    select m.role into actor_role from public.team_memberships m
    where m.team_id = p_team_id and m.user_id = actor for share;
    if not found or actor_role not in ('owner', 'approver') then
        raise exception 'Expense action not permitted' using errcode = '42501';
    end if;

    -- The lock protects state and amount from concurrent decisions and edits.
    select e.* into target from public.expenses e
    where e.team_id = p_team_id and e.id = p_expense_id for update;
    if not found then
        raise exception 'Expense not found' using errcode = '42501';
    end if;

    if p_action in ('approve', 'reject') then
        if target.submitted_by = actor then
            raise exception 'Cannot decide own expense' using errcode = '42501';
        end if;
        if target.status <> 'pending' then
            raise exception 'Expense is no longer pending' using errcode = 'PT409';
        end if;
        if p_action = 'approve' then
            if (select coalesce(sum(s.amount_minor), 0) from public.expense_splits s
                where s.team_id = p_team_id and s.expense_id = p_expense_id)
                <> target.amount_minor then
                raise exception 'Expense splits do not total the amount' using errcode = '22023';
            end if;
            -- UPDATE acquires the budget row lock and rechecks the balance
            -- predicate against the latest row after any conflicting update.
            update public.team_budgets b
            set available_minor = b.available_minor - target.amount_minor, updated_at = now()
            where b.team_id = p_team_id and b.available_minor >= target.amount_minor;
            if not found then
                raise exception 'Insufficient available budget' using errcode = 'PT422';
            end if;
        end if;
        update public.expenses
        set status = case p_action when 'approve' then 'approved' else 'rejected' end,
            decided_by = actor, decided_at = now(), updated_at = now()
        where team_id = p_team_id and id = p_expense_id;
    else
        if target.status <> 'approved' then
            raise exception 'Only approved expenses can be reimbursed' using errcode = 'PT409';
        end if;
        -- The expense row lock serializes competing reimbursements; the
        -- existing unique expense_id constraint is a second database guard.
        insert into public.reimbursements(expense_id, team_id, reimbursed_by, amount_minor)
        values (target.id, p_team_id, actor, target.amount_minor);
        update public.expenses set status = 'reimbursed', updated_at = now()
        where team_id = p_team_id and id = p_expense_id;
        -- Do not change decision metadata or debit the already reserved budget.
    end if;
    return p_expense_id;
end;
$$;
revoke all on function teamledger_private.transition_expense(uuid, uuid, text)
    from public, anon, authenticated;
grant execute on function teamledger_private.transition_expense(uuid, uuid, text) to authenticated;

create function teamledger_private.adjust_budget(p_team_id uuid, p_delta_minor bigint)
returns bigint
language plpgsql security definer set search_path = ''
as $$
declare
    actor uuid := auth.uid();
    actor_role text;
    current_balance bigint;
    new_balance numeric;
begin
    if actor is null or coalesce(auth.jwt() ->> 'is_anonymous', 'false') = 'true' then
        raise exception 'Authentication required' using errcode = '42501';
    end if;
    select m.role into actor_role from public.team_memberships m
    where m.team_id = p_team_id and m.user_id = actor for share;
    if not found or actor_role <> 'owner' then
        raise exception 'Budget adjustment not permitted' using errcode = '42501';
    end if;
    if p_delta_minor is null or p_delta_minor = 0 then
        raise exception 'Nonzero budget adjustment required' using errcode = '22023';
    end if;
    select b.available_minor into current_balance from public.team_budgets b
    where b.team_id = p_team_id for update;
    if not found then
        raise exception 'Team budget not found' using errcode = 'PT404';
    end if;
    -- Calculate in numeric to reject overflow before casting to bigint.
    new_balance := current_balance::numeric + p_delta_minor::numeric;
    if new_balance < 0 or new_balance > 9223372036854775807::numeric then
        raise exception 'Budget adjustment outside permitted range' using errcode = 'PT422';
    end if;
    update public.team_budgets set available_minor = new_balance::bigint, updated_at = now()
    where team_id = p_team_id;
    return new_balance::bigint;
end;
$$;
revoke all on function teamledger_private.adjust_budget(uuid, bigint)
    from public, anon, authenticated;
grant execute on function teamledger_private.adjust_budget(uuid, bigint) to authenticated;

create function public.decide_expense(p_team_id uuid, p_expense_id uuid, p_decision text)
returns uuid language plpgsql security invoker set search_path = ''
as $$
begin
    if p_decision is null or p_decision not in ('approve', 'reject') then
        raise exception 'Invalid expense decision' using errcode = '22023';
    end if;
    return teamledger_private.transition_expense(p_team_id, p_expense_id, p_decision);
end;
$$;
create function public.reimburse_expense(p_team_id uuid, p_expense_id uuid)
returns uuid language sql security invoker set search_path = ''
as $$
    select teamledger_private.transition_expense(p_team_id, p_expense_id, 'reimburse');
$$;
create function public.adjust_team_budget(p_team_id uuid, p_delta_minor bigint)
returns bigint language sql security invoker set search_path = ''
as $$
    select teamledger_private.adjust_budget(p_team_id, p_delta_minor);
$$;
revoke all on function public.decide_expense(uuid, uuid, text) from public, anon, authenticated;
revoke all on function public.reimburse_expense(uuid, uuid) from public, anon, authenticated;
revoke all on function public.adjust_team_budget(uuid, bigint) from public, anon, authenticated;
grant execute on function public.decide_expense(uuid, uuid, text) to authenticated;
grant execute on function public.reimburse_expense(uuid, uuid) to authenticated;
grant execute on function public.adjust_team_budget(uuid, bigint) to authenticated;
