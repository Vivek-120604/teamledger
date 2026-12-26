begin;
select set_config('request.jwt.claims', '{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated"}', true);
do $$
declare
    team uuid := '10000000-0000-4000-8000-000000000001';
    member uuid := '00000000-0000-4000-8000-000000000003';
    first_expense uuid := '20000000-0000-4000-8000-000000000001';
    second_expense uuid := gen_random_uuid();
    first_key jsonb := jsonb_build_object('team_id', team, 'expense_id', first_expense, 'user_id', member);
    second_key jsonb := jsonb_build_object('team_id', team, 'expense_id', second_expense, 'user_id', member);
    old_count bigint;
begin
    -- Use a privileged test transaction; application writes are not enabled yet.
    select count(*) into old_count from public.audit_entries where entity_key = first_key and action = 'UPDATE' and actor_id = member;
    update public.expense_splits set amount_minor = amount_minor
    where expense_id = first_expense and user_id = member;
    if (select count(*) from public.audit_entries
        where entity_type = 'expense_splits' and entity_key = first_key
          and action = 'UPDATE' and actor_id = member) <> old_count + 1 then
        raise exception 'first split update missing audit key';
    end if;
    insert into public.expenses(id, team_id, submitted_by, amount_minor, description, expense_date)
    values (second_expense, team, member, 100, 'Audit test expense', current_date);
    insert into public.expense_splits(team_id, expense_id, user_id, amount_minor)
    values (team, second_expense, member, 100);
    update public.expense_splits set amount_minor = amount_minor
    where expense_id = second_expense and user_id = member;
    delete from public.expense_splits where expense_id = second_expense and user_id = member;
    if (select count(*) from public.audit_entries
        where team_id = team and entity_type = 'expense_splits' and entity_key = second_key
          and actor_id = member and entity_id = member) <> 3
        or (select count(distinct action) from public.audit_entries
        where entity_key = second_key and entity_type = 'expense_splits') <> 3 then
        raise exception 'second split must have distinct insert, update and delete audit entries';
    end if;
    if first_key = second_key then raise exception 'split identities collide'; end if;
    if not exists (select 1 from public.audit_entries where entity_type = 'expenses'
                   and entity_key = jsonb_build_object('id', second_expense)) then
        raise exception 'expense audit key missing';
    end if;
    begin
        update public.audit_entries set entity_key = '{}'::jsonb where entity_key = second_key;
        raise exception 'audit key rewrite unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
    begin
        truncate public.audit_entries;
        raise exception 'audit truncation unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
    select count(*) into old_count from public.audit_entries where entity_key = second_key;
    begin
        insert into public.expense_splits(team_id, expense_id, user_id, amount_minor)
        values (team, second_expense, member, 100);
        raise exception 'intentional rollback' using errcode = 'P0002';
    exception when no_data_found then null; end;
    if (select count(*) from public.audit_entries where entity_key = second_key) <> old_count
        or exists (select 1 from public.expense_splits where expense_id = second_expense) then
        raise exception 'rolled-back split or audit event was retained';
    end if;
end $$;
rollback;
