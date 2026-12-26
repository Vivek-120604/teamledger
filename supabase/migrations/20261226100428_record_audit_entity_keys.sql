-- Preserve existing append-only entries; new events identify the complete row key.
alter table public.audit_entries add column entity_key jsonb;

create or replace function teamledger_private.audit_domain_change()
returns trigger language plpgsql security definer set search_path = ''
as $$
declare
    row_data jsonb;
    target_team uuid;
    target_entity uuid;
    target_key jsonb;
begin
    if tg_op = 'DELETE' then
        row_data := to_jsonb(old);
    else
        row_data := to_jsonb(new);
    end if;
    target_team := coalesce((row_data ->> 'team_id')::uuid, (row_data ->> 'id')::uuid);
    target_entity := coalesce((row_data ->> 'id')::uuid, (row_data ->> 'user_id')::uuid,
                              (row_data ->> 'team_id')::uuid);
    target_key := case tg_table_name
        when 'expense_splits' then jsonb_build_object(
            'team_id', target_team, 'expense_id', row_data -> 'expense_id',
            'user_id', row_data -> 'user_id')
        when 'team_memberships' then jsonb_build_object(
            'team_id', target_team, 'user_id', row_data -> 'user_id')
        when 'team_budgets' then jsonb_build_object('team_id', target_team)
        else jsonb_build_object('id', target_entity)
    end;
    insert into public.audit_entries(team_id, actor_id, entity_type, entity_id, action, entity_key)
    values (target_team, auth.uid(), tg_table_name, target_entity, tg_op, target_key);
    return null;
end;
$$;
revoke all on function teamledger_private.audit_domain_change() from public, anon, authenticated;
