begin;
set local role authenticated;
select set_config('request.jwt.claims','{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated"}',true);
do $$
begin
    if (select count(*) from public.teams) <> 1 then raise exception 'member team scope failed'; end if;
    if (select count(*) from public.team_memberships) <> 4 then raise exception 'membership scope failed'; end if;
    if (select count(*) from public.team_budgets) <> 1 then raise exception 'budget scope failed'; end if;
    if (select count(*) from public.expenses) <> 2 then raise exception 'expense scope failed'; end if;
    if (select count(*) from public.expense_splits) <> 2 then raise exception 'split scope failed'; end if;
    if (select count(*) from public.reimbursements) <> 1 then raise exception 'reimbursement scope failed'; end if;
    if exists (select 1 from public.audit_entries where team_id <> '10000000-0000-4000-8000-000000000001') then
        raise exception 'audit scope failed';
    end if;
    if exists (select 1 from public.teams where id='10000000-0000-4000-8000-000000000002') then
        raise exception 'cross-tenant direct lookup failed';
    end if;
    begin
        update public.team_budgets set available_minor=1;
        raise exception 'direct budget update unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
    begin
        update public.team_memberships set role='owner';
        raise exception 'role escalation unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
end $$;
select set_config('request.jwt.claims','{"sub":"00000000-0000-4000-8000-000000000004","role":"authenticated"}',true);
do $$
begin
    if (select count(*) from public.expenses) <> 2 then raise exception 'viewer read failed'; end if;
    if not exists (select 1 from public.audit_entries) or exists (
        select 1 from public.audit_entries where team_id <> '10000000-0000-4000-8000-000000000001'
    ) then raise exception 'viewer audit read scope failed'; end if;
    begin
        insert into public.expenses(team_id,submitted_by,amount_minor,description,expense_date)
        values ('10000000-0000-4000-8000-000000000001','00000000-0000-4000-8000-000000000004',1,'test',current_date);
        raise exception 'viewer insert unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
    begin
        update public.expenses set amount_minor=1;
        raise exception 'viewer update unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
    begin
        delete from public.audit_entries;
        raise exception 'viewer audit deletion unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
end $$;
select set_config('request.jwt.claims','{"sub":"00000000-0000-4000-8000-000000000005","role":"authenticated"}',true);
do $$
begin
    if (select count(*) from public.expenses) <> 1 then raise exception 'other team expense scope failed'; end if;
    if (select count(*) from public.reimbursements) <> 0 then raise exception 'other team reimbursement scope failed'; end if;
end $$;
select set_config('request.jwt.claims','{"sub":"00000000-0000-4000-8000-000000000003","role":"authenticated","is_anonymous":true}',true);
do $$
begin
    if exists(select 1 from public.teams) then raise exception 'anonymous auth user leaked team'; end if;
end $$;
reset role;
set local role anon;
do $$
begin
    begin
        perform 1 from public.teams;
        raise exception 'signed-out read unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
end $$;
reset role;
select set_config('request.jwt.claims','{}',true);
do $$
begin
    begin
        update public.audit_entries set action='UPDATE';
        raise exception 'audit rewrite unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
    begin
        delete from public.audit_entries;
        raise exception 'audit deletion unexpectedly succeeded';
    exception when insufficient_privilege then null; end;
    begin
        update public.team_budgets set available_minor=-1 where team_id='10000000-0000-4000-8000-000000000001';
        raise exception 'negative budget unexpectedly succeeded';
    exception when check_violation then null; end;
    begin
        insert into public.reimbursements(expense_id,team_id,reimbursed_by,amount_minor)
        values ('20000000-0000-4000-8000-000000000002','10000000-0000-4000-8000-000000000001',
                '00000000-0000-4000-8000-000000000002',10000);
        raise exception 'duplicate reimbursement unexpectedly succeeded';
    exception when unique_violation then null; end;
    begin
        insert into public.expense_splits(team_id,expense_id,user_id,amount_minor)
        values ('10000000-0000-4000-8000-000000000002','20000000-0000-4000-8000-000000000001',
                '00000000-0000-4000-8000-000000000005',1);
        raise exception 'cross-team split unexpectedly succeeded';
    exception when foreign_key_violation then null; end;
end $$;
rollback;
