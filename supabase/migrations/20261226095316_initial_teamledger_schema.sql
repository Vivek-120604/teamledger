-- Initial tenant-scoped schema; client writes are closed until the application
-- implements authorized transactional workflows.
create schema teamledger_private;
revoke all on schema teamledger_private from public, anon, authenticated;
grant usage on schema teamledger_private to authenticated;

create table public.teams (
    id uuid primary key default gen_random_uuid(),
    name text not null check (char_length(trim(name)) between 1 and 120),
    currency text not null check (currency ~ '^[A-Z]{3}$'),
    created_at timestamptz not null default now()
);
create table public.team_memberships (
    team_id uuid not null references public.teams(id),
    user_id uuid not null references auth.users(id),
    role text not null check (role in ('owner', 'approver', 'member', 'viewer')),
    primary key (team_id, user_id)
);
create index team_memberships_user_idx on public.team_memberships(user_id, team_id);
create table public.team_budgets (
    team_id uuid primary key references public.teams(id),
    available_minor bigint not null check (available_minor >= 0),
    updated_at timestamptz not null default now()
);
create table public.expenses (
    id uuid primary key default gen_random_uuid(),
    team_id uuid not null references public.teams(id),
    submitted_by uuid not null references auth.users(id),
    amount_minor bigint not null check (amount_minor > 0),
    description text not null check (char_length(trim(description)) between 1 and 500),
    expense_date date not null,
    status text not null default 'pending'
        check (status in ('pending', 'approved', 'rejected', 'reimbursed')),
    decided_by uuid references auth.users(id),
    decided_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (team_id, id),
    unique (team_id, id, amount_minor),
    check (
        (status = 'pending' and decided_by is null and decided_at is null)
        or (status <> 'pending' and decided_by is not null and decided_at is not null
            and decided_by <> submitted_by)
    )
);
create index expenses_team_status_date_idx on public.expenses(team_id, status, expense_date desc);
create index expenses_submitter_idx on public.expenses(submitted_by);
create index expenses_decider_idx on public.expenses(decided_by);
create table public.expense_splits (
    team_id uuid not null,
    expense_id uuid not null,
    user_id uuid not null,
    amount_minor bigint not null check (amount_minor > 0),
    primary key (expense_id, user_id),
    foreign key (team_id, expense_id) references public.expenses(team_id, id),
    foreign key (team_id, user_id) references public.team_memberships(team_id, user_id)
);
create index expense_splits_team_member_idx on public.expense_splits(team_id, user_id);
create index expense_splits_team_expense_idx on public.expense_splits(team_id, expense_id);
create table public.reimbursements (
    id uuid primary key default gen_random_uuid(),
    expense_id uuid not null unique,
    team_id uuid not null,
    reimbursed_by uuid not null references auth.users(id),
    amount_minor bigint not null check (amount_minor > 0),
    reimbursed_at timestamptz not null default now(),
    foreign key (team_id, expense_id, amount_minor)
        references public.expenses(team_id, id, amount_minor)
);
create index reimbursements_team_expense_idx on public.reimbursements(team_id, expense_id, amount_minor);
create index reimbursements_actor_idx on public.reimbursements(reimbursed_by);
create table public.audit_entries (
    id uuid primary key default gen_random_uuid(),
    team_id uuid not null references public.teams(id),
    actor_id uuid references auth.users(id),
    entity_type text not null check (entity_type in (
        'teams', 'team_memberships', 'team_budgets', 'expenses', 'expense_splits', 'reimbursements'
    )),
    entity_id uuid not null,
    action text not null check (action in ('INSERT', 'UPDATE', 'DELETE')),
    occurred_at timestamptz not null default now()
);
create index audit_entries_team_time_idx on public.audit_entries(team_id, occurred_at desc);
create index audit_entries_actor_idx on public.audit_entries(actor_id);

-- A narrowly scoped private helper avoids recursive membership RLS. It returns
-- only whether the current authenticated, non-anonymous user belongs to a team.
create function teamledger_private.is_team_member(target_team uuid)
returns boolean language sql stable security definer set search_path = ''
as $$
    select (select auth.uid()) is not null
       and coalesce((select auth.jwt() ->> 'is_anonymous'), 'false') <> 'true'
       and exists (
           select 1 from public.team_memberships m
           where m.team_id = target_team and m.user_id = (select auth.uid())
       );
$$;
revoke all on function teamledger_private.is_team_member(uuid) from public, anon, authenticated;
grant execute on function teamledger_private.is_team_member(uuid) to authenticated;

alter table public.teams enable row level security;
alter table public.team_memberships enable row level security;
alter table public.team_budgets enable row level security;
alter table public.expenses enable row level security;
alter table public.expense_splits enable row level security;
alter table public.reimbursements enable row level security;
alter table public.audit_entries enable row level security;

revoke all on table public.teams, public.team_memberships, public.team_budgets,
    public.expenses, public.expense_splits, public.reimbursements, public.audit_entries
    from public, anon, authenticated;
grant select on table public.teams, public.team_memberships, public.team_budgets,
    public.expenses, public.expense_splits, public.reimbursements, public.audit_entries
    to authenticated;
create policy team_read on public.teams for select to authenticated
    using (teamledger_private.is_team_member(id));
create policy membership_read on public.team_memberships for select to authenticated
    using (teamledger_private.is_team_member(team_id));
create policy budget_read on public.team_budgets for select to authenticated
    using (teamledger_private.is_team_member(team_id));
create policy expense_read on public.expenses for select to authenticated
    using (teamledger_private.is_team_member(team_id));
create policy split_read on public.expense_splits for select to authenticated
    using (teamledger_private.is_team_member(team_id));
create policy reimbursement_read on public.reimbursements for select to authenticated
    using (teamledger_private.is_team_member(team_id));
create policy audit_read on public.audit_entries for select to authenticated
    using (teamledger_private.is_team_member(team_id));

-- Audit inserts are part of domain transactions. A null actor is reserved for
-- privileged setup (e.g. synthetic fixtures); users cannot directly write audit.
create function teamledger_private.audit_domain_change()
returns trigger language plpgsql security definer set search_path = ''
as $$
declare
    row_data jsonb;
    target_team uuid;
    target_entity uuid;
begin
    if tg_op = 'DELETE' then
        row_data := to_jsonb(old);
    else
        row_data := to_jsonb(new);
    end if;
    target_team := coalesce((row_data ->> 'team_id')::uuid, (row_data ->> 'id')::uuid);
    target_entity := coalesce((row_data ->> 'id')::uuid, (row_data ->> 'user_id')::uuid,
                              (row_data ->> 'team_id')::uuid);
    insert into public.audit_entries(team_id, actor_id, entity_type, entity_id, action)
    values (target_team, auth.uid(), tg_table_name, target_entity, tg_op);
    return null;
end;
$$;
revoke all on function teamledger_private.audit_domain_change() from public, anon, authenticated;
create trigger audit_team after insert or update or delete on public.teams
    for each row execute function teamledger_private.audit_domain_change();
create trigger audit_membership after insert or update or delete on public.team_memberships
    for each row execute function teamledger_private.audit_domain_change();
create trigger audit_budget after insert or update or delete on public.team_budgets
    for each row execute function teamledger_private.audit_domain_change();
create trigger audit_expense after insert or update or delete on public.expenses
    for each row execute function teamledger_private.audit_domain_change();
create trigger audit_split after insert or update or delete on public.expense_splits
    for each row execute function teamledger_private.audit_domain_change();
create trigger audit_reimbursement after insert or update or delete on public.reimbursements
    for each row execute function teamledger_private.audit_domain_change();

create function teamledger_private.reject_audit_mutation()
returns trigger language plpgsql set search_path = ''
as $$
begin
    raise exception 'Audit entries are append-only' using errcode = '42501';
end;
$$;
revoke all on function teamledger_private.reject_audit_mutation() from public, anon, authenticated;
create trigger audit_no_changes before update or delete on public.audit_entries
    for each row execute function teamledger_private.reject_audit_mutation();
create trigger audit_no_truncate before truncate on public.audit_entries
    for each statement execute function teamledger_private.reject_audit_mutation();
