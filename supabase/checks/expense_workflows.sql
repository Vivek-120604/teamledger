begin;
set local role authenticated;
select set_config('request.jwt.claims',
    '{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated"}', true);
do $$
declare
    team_a uuid := '10000000-0000-4000-8000-000000000001';
    team_b uuid := '10000000-0000-4000-8000-000000000002';
    member_a uuid := '00000000-0000-4000-8000-000000000003';
    owner_a uuid := '00000000-0000-4000-8000-000000000001';
    owner_b uuid := '00000000-0000-4000-8000-000000000005';
    terminal uuid := '20000000-0000-4000-8000-000000000002';
    expense uuid;
    splits jsonb := jsonb_build_array(
        jsonb_build_object('user_id', member_a, 'amount_minor', 51),
        jsonb_build_object('user_id', owner_a, 'amount_minor', 50)
    );
    replacement jsonb := jsonb_build_array(
        jsonb_build_object('user_id', member_a, 'amount_minor', 101)
    );
    cross_team jsonb := jsonb_build_array(
        jsonb_build_object('user_id', owner_b, 'amount_minor', 101)
    );
    audit_before bigint;
    budget_before bigint;
begin
    select available_minor into budget_before from public.team_budgets where team_id = team_a;
    expense := public.submit_expense(team_a, 101, 'New supplies', current_date, splits);
    if not exists(select 1 from public.expenses where id = expense and team_id = team_a
        and submitted_by = member_a and status = 'pending' and amount_minor = 101) then
        raise exception 'Submission row incorrect';
    end if;
    if (select count(*) from public.expense_splits where expense_id = expense) <> 2 or
        (select sum(amount_minor) from public.expense_splits where expense_id = expense) <> 101 then
        raise exception 'Submission splits incorrect';
    end if;
    if (select count(*) from public.audit_entries where actor_id = member_a
        and action = 'INSERT' and (
            entity_key ->> 'id' = expense::text or entity_key ->> 'expense_id' = expense::text
        )) <> 3 then raise exception 'Submission audit missing'; end if;

    perform public.edit_pending_expense(team_a, expense, 101, 'Edited supplies',
        current_date, replacement);
    if (select description from public.expenses where id = expense) <> 'Edited supplies' or
        (select count(*) from public.expense_splits where expense_id = expense) <> 1 or
        (select sum(amount_minor) from public.expense_splits where expense_id = expense) <> 101 then
        raise exception 'Edit did not replace splits atomically';
    end if;
    if (select count(*) from public.audit_entries where actor_id = member_a
        and entity_key ->> 'id' = expense::text and action = 'UPDATE') <> 1 then
        raise exception 'Edit audit missing';
    end if;
    select count(*) into audit_before from public.audit_entries;
    begin
        perform public.edit_pending_expense(team_a, expense, 102, 'Invalid', current_date, replacement);
        raise exception 'Invalid sum edit succeeded';
    exception when invalid_parameter_value then null; end;
    begin
        perform public.submit_expense(team_a, 101, 'Invalid', current_date, cross_team);
        raise exception 'Cross-team allocation succeeded';
    exception when invalid_parameter_value then null; end;
    begin
        perform public.submit_expense(team_a, 202, 'Invalid', current_date, replacement || replacement);
        raise exception 'Duplicate split succeeded';
    exception when invalid_parameter_value then null; end;
    begin
        perform public.submit_expense(team_a, 101, 'Invalid', current_date,
            jsonb_build_array(jsonb_build_object('user_id', member_a, 'amount_minor', 101.5)));
        raise exception 'Fractional minor unit succeeded';
    exception when invalid_parameter_value then null; end;
    begin
        perform public.submit_expense(team_a, 101, 'Invalid', current_date, '[]'::jsonb);
        raise exception 'Empty splits succeeded';
    exception when invalid_parameter_value then null; end;
    begin
        perform public.submit_expense(team_b, 101, 'Other team', current_date, cross_team);
        raise exception 'Cross-team submission succeeded';
    exception when insufficient_privilege then null; end;
    begin
        perform public.edit_pending_expense(team_a, terminal, 101, 'Terminal', current_date, replacement);
        raise exception 'Terminal edit succeeded';
    exception when sqlstate 'PT409' then null; end;
    if (select description from public.expenses where id = expense) <> 'Edited supplies'
        or (select count(*) from public.audit_entries) <> audit_before
        or (select available_minor from public.team_budgets where team_id = team_a) <> budget_before then
        raise exception 'Failed mutation changed persisted state or budget';
    end if;

    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000004","role":"authenticated"}', true);
    begin
        perform public.submit_expense(team_a, 101, 'Viewer', current_date, replacement);
        raise exception 'Viewer submitted expense';
    exception when insufficient_privilege then null; end;
    begin
        perform public.edit_pending_expense(team_a, expense, 101, 'Viewer', current_date, replacement);
        raise exception 'Viewer edited expense';
    exception when insufficient_privilege then null; end;
    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000001","role":"authenticated"}', true);
    begin
        perform public.edit_pending_expense(team_a, expense, 101, 'Other author', current_date, replacement);
        raise exception 'Owner edited another submitter expense';
    exception when insufficient_privilege then null; end;
    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated","is_anonymous":true}', true);
    begin
        perform public.submit_expense(team_a, 101, 'Anonymous', current_date, replacement);
        raise exception 'Anonymous submit succeeded';
    exception when insufficient_privilege then null; end;
end $$;
reset role;
set local role anon;
do $$
begin
    begin
        perform public.submit_expense(gen_random_uuid(), 1, 'Anon', current_date, '[]');
        raise exception 'Unauthenticated execution succeeded';
    exception when insufficient_privilege then null; end;
end $$;
rollback;
