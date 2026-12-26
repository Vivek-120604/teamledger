begin;
set local role authenticated;
select set_config('request.jwt.claims',
    '{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated"}', true);
do $$
declare
    team_a uuid := '10000000-0000-4000-8000-000000000001';
    member_a uuid := '00000000-0000-4000-8000-000000000003';
    expense uuid;
    splits jsonb := jsonb_build_array(jsonb_build_object('user_id', member_a, 'amount_minor', 101));
    bad_date date;
    failed_constraint text;
    audit_before bigint;
    expense_count bigint;
    split_count bigint;
    budget_before bigint;
begin
    expense := public.submit_expense(team_a, 101, 'Supported date', date '0001-01-01', splits);
    if (select expense_date from public.expenses where id = expense) is distinct from date '0001-01-01' then
        raise exception 'Minimum supported date was not stored';
    end if;
    perform public.edit_pending_expense(team_a, expense, 101, 'Supported date',
        date '9999-12-31', splits);
    if (select expense_date from public.expenses where id = expense) is distinct from date '9999-12-31' then
        raise exception 'Maximum supported date was not stored';
    end if;
    select count(*) into audit_before from public.audit_entries;
    select count(*) into expense_count from public.expenses;
    select count(*) into split_count from public.expense_splits;
    select available_minor into budget_before from public.team_budgets where team_id = team_a;

    foreach bad_date in array array[date '0001-12-31 BC', date '10000-01-01',
                                    date '-infinity', date 'infinity'] loop
        begin
            perform public.submit_expense(team_a, 101, 'Unsupported date', bad_date, splits);
            raise exception 'Unsupported date was submitted';
        exception when check_violation then
            get stacked diagnostics failed_constraint = constraint_name;
            if failed_constraint is distinct from 'expenses_supported_date' then raise; end if;
        end;
        begin
            perform public.edit_pending_expense(team_a, expense, 101, 'Unsupported date', bad_date, splits);
            raise exception 'Unsupported date was written by edit';
        exception when check_violation then
            get stacked diagnostics failed_constraint = constraint_name;
            if failed_constraint is distinct from 'expenses_supported_date' then raise; end if;
        end;
    end loop;
    if (select expense_date from public.expenses where id = expense) is distinct from date '9999-12-31'
        or (select description from public.expenses where id = expense) is distinct from 'Supported date'
        or (select count(*) from public.expenses) <> expense_count
        or (select count(*) from public.expense_splits) <> split_count
        or not exists (select 1 from public.expense_splits where expense_id = expense
                       and user_id = member_a and amount_minor = 101)
        or (select count(*) from public.audit_entries) <> audit_before
        or (select available_minor from public.team_budgets where team_id = team_a) <> budget_before then
        raise exception 'Rejected date changed expense, split, audit or budget state';
    end if;
end $$;
rollback;
