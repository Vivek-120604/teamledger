begin;
set local role authenticated;
select set_config('request.jwt.claims',
    '{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated"}', true);
do $$
declare
    team_a uuid := '10000000-0000-4000-8000-000000000001';
    team_b uuid := '10000000-0000-4000-8000-000000000002';
    member_a uuid := '00000000-0000-4000-8000-000000000003';
    approver_a uuid := '00000000-0000-4000-8000-000000000002';
    owner_a uuid := '00000000-0000-4000-8000-000000000001';
    accepted uuid;
    declined uuid;
    too_large uuid;
    own_expense uuid;
    exact_budget uuid;
    reimbursement uuid;
    balance_before bigint;
    audit_before bigint;
    decision_time timestamptz;
begin
    select available_minor into balance_before from public.team_budgets where team_id = team_a;
    accepted := public.submit_expense(team_a, 500, 'Approval test', current_date,
        jsonb_build_array(jsonb_build_object('user_id', member_a, 'amount_minor', 500)));
    declined := public.submit_expense(team_a, 100, 'Rejection test', current_date,
        jsonb_build_array(jsonb_build_object('user_id', member_a, 'amount_minor', 100)));
    too_large := public.submit_expense(team_a, balance_before + 1, 'Insufficient budget', current_date,
        jsonb_build_array(jsonb_build_object('user_id', member_a, 'amount_minor', balance_before + 1)));
    begin
        perform public.decide_expense(team_a, accepted, 'approve');
        raise exception 'Member approved an expense';
    exception when insufficient_privilege then null; end;
    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000004","role":"authenticated"}', true);
    begin
        perform public.decide_expense(team_a, accepted, 'reject');
        raise exception 'Viewer rejected an expense';
    exception when insufficient_privilege then null; end;
    begin
        perform public.adjust_team_budget(team_a, 1);
        raise exception 'Viewer adjusted budget';
    exception when insufficient_privilege then null; end;

    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000001","role":"authenticated"}', true);
    own_expense := public.submit_expense(team_a, 100, 'Owner own expense', current_date,
        jsonb_build_array(jsonb_build_object('user_id', owner_a, 'amount_minor', 100)));
    begin
        perform public.decide_expense(team_a, own_expense, 'approve');
        raise exception 'Owner approved own expense';
    exception when insufficient_privilege then null; end;
    begin
        perform public.decide_expense(team_a, own_expense, 'reject');
        raise exception 'Owner rejected own expense';
    exception when insufficient_privilege then null; end;
    begin
        perform public.decide_expense(team_b, accepted, 'approve');
        raise exception 'Cross-team approval succeeded';
    exception when insufficient_privilege then null; end;

    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000002","role":"authenticated"}', true);
    begin
        perform public.reimburse_expense(team_a, accepted);
        raise exception 'Pending expense reimbursed';
    exception when sqlstate 'PT409' then null; end;
    begin
        perform public.adjust_team_budget(team_a, 1);
        raise exception 'Approver adjusted budget';
    exception when insufficient_privilege then null; end;
    select count(*) into audit_before from public.audit_entries;
    begin
        perform public.decide_expense(team_a, too_large, 'approve');
        raise exception 'Over-budget approval succeeded';
    exception when sqlstate 'PT422' then null; end;
    if (select count(*) from public.audit_entries) <> audit_before
       or (select status from public.expenses where id = too_large) <> 'pending'
       or (select available_minor from public.team_budgets where team_id = team_a) <> balance_before then
        raise exception 'Failed approval changed database state';
    end if;

    perform public.decide_expense(team_a, accepted, 'approve');
    select decided_at into decision_time from public.expenses where id = accepted;
    if not exists(select 1 from public.expenses where id = accepted and status = 'approved'
        and decided_by = approver_a and decided_at is not null and amount_minor = 500)
        or (select available_minor from public.team_budgets where team_id = team_a) <> balance_before - 500 then
        raise exception 'Approval did not atomically debit budget and set decision';
    end if;
    if (select count(*) from public.audit_entries where actor_id = approver_a and action = 'UPDATE'
        and ((entity_type = 'expenses' and entity_key ->> 'id' = accepted::text)
          or (entity_type = 'team_budgets' and entity_key ->> 'team_id' = team_a::text))) <> 2 then
        raise exception 'Approval audit entries missing';
    end if;
    perform public.decide_expense(team_a, declined, 'reject');
    if (select status from public.expenses where id = declined) <> 'rejected'
       or (select available_minor from public.team_budgets where team_id = team_a) <> balance_before - 500 then
        raise exception 'Rejection incorrectly affected budget or state';
    end if;
    select count(*) into audit_before from public.audit_entries;
    begin
        perform public.decide_expense(team_a, accepted, 'approve');
        raise exception 'Repeated approval succeeded';
    exception when sqlstate 'PT409' then null; end;
    begin
        perform public.decide_expense(team_a, declined, 'approve');
        raise exception 'Rejected expense reopened';
    exception when sqlstate 'PT409' then null; end;
    begin
        perform public.reimburse_expense(team_a, declined);
        raise exception 'Rejected expense reimbursed';
    exception when sqlstate 'PT409' then null; end;
    if (select count(*) from public.audit_entries) <> audit_before then
        raise exception 'Failed transition created audit entries';
    end if;

    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated"}', true);
    begin
        perform public.reimburse_expense(team_a, accepted);
        raise exception 'Member reimbursed expense';
    exception when insufficient_privilege then null; end;
    begin
        perform public.edit_pending_expense(team_a, accepted, 500, 'Edited approved', current_date,
            jsonb_build_array(jsonb_build_object('user_id', member_a, 'amount_minor', 500)));
        raise exception 'Approved expense edited';
    exception when sqlstate 'PT409' then null; end;
    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000001","role":"authenticated"}', true);
    perform public.reimburse_expense(team_a, accepted);
    select id into reimbursement from public.reimbursements where expense_id = accepted;
    if not exists(select 1 from public.reimbursements where id = reimbursement
            and reimbursed_by = owner_a and amount_minor = 500 and team_id = team_a)
       or not exists(select 1 from public.expenses where id = accepted and status = 'reimbursed'
            and decided_by = approver_a and decided_at = decision_time and amount_minor = 500)
       or (select available_minor from public.team_budgets where team_id = team_a) <> balance_before - 500 then
        raise exception 'Reimbursement did not preserve decision and budget';
    end if;
    if (select count(*) from public.audit_entries where actor_id = owner_a
        and ((entity_type = 'expenses' and entity_key ->> 'id' = accepted::text and action = 'UPDATE')
          or (entity_type = 'reimbursements' and entity_key ->> 'id' = reimbursement::text and action = 'INSERT')))
        <> 2 then raise exception 'Reimbursement audit missing'; end if;
    select count(*) into audit_before from public.audit_entries;
    begin
        perform public.reimburse_expense(team_a, accepted);
        raise exception 'Duplicate reimbursement succeeded';
    exception when sqlstate 'PT409' then null; end;
    begin
        perform public.adjust_team_budget(team_a, -balance_before);
        raise exception 'Negative budget adjustment succeeded';
    exception when sqlstate 'PT422' then null; end;
    begin
        perform public.adjust_team_budget(team_a, 9223372036854775807);
        raise exception 'Overflowing budget adjustment succeeded';
    exception when sqlstate 'PT422' then null; end;
    begin
        perform public.adjust_team_budget(team_b, 100);
        raise exception 'Cross-team budget adjustment succeeded';
    exception when insufficient_privilege then null; end;
    if (select count(*) from public.audit_entries) <> audit_before then
        raise exception 'Failed reimbursement or adjustment wrote an audit';
    end if;
    if public.adjust_team_budget(team_a, 200) <> balance_before - 300 then
        raise exception 'Owner positive budget adjustment incorrect';
    end if;
    if public.adjust_team_budget(team_a, -200) <> balance_before - 500 then
        raise exception 'Owner negative budget adjustment incorrect';
    end if;
    if (select count(*) from public.reimbursements where expense_id = accepted) <> 1 then
        raise exception 'Reimbursement count not exactly one';
    end if;
    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated"}', true);
    exact_budget := public.submit_expense(team_a, balance_before - 500, 'Exact remaining funds',
        current_date, jsonb_build_array(jsonb_build_object(
            'user_id', member_a, 'amount_minor', balance_before - 500)));
    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000001","role":"authenticated"}', true);
    perform public.decide_expense(team_a, exact_budget, 'approve');
    if (select available_minor from public.team_budgets where team_id = team_a) <> 0
        or (select status from public.expenses where id = exact_budget) <> 'approved' then
        raise exception 'Approval for exact budget did not reach zero';
    end if;
    perform set_config('request.jwt.claims',
        '{"sub":"00000000-0000-4000-8000-000000000001","role":"authenticated","is_anonymous":true}', true);
    begin
        perform public.adjust_team_budget(team_a, 1);
        raise exception 'Anonymous auth user adjusted budget';
    exception when insufficient_privilege then null; end;
end $$;
reset role;
set local role anon;
do $$
begin
    begin
        perform public.decide_expense(gen_random_uuid(), gen_random_uuid(), 'approve');
        raise exception 'Signed-out caller decided an expense';
    exception when insufficient_privilege then null; end;
    begin
        perform public.reimburse_expense(gen_random_uuid(), gen_random_uuid());
        raise exception 'Signed-out caller reimbursed an expense';
    exception when insufficient_privilege then null; end;
    begin
        perform public.adjust_team_budget(gen_random_uuid(), 1);
        raise exception 'Signed-out caller adjusted budget';
    exception when insufficient_privilege then null; end;
end $$;
rollback;
