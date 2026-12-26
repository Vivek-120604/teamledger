"""Deterministic concurrent transaction checks against disposable local Postgres."""

import json
import os
import select
import subprocess
import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import uuid4

OWNER = "00000000-0000-4000-8000-000000000001"
APPROVER = "00000000-0000-4000-8000-000000000002"
MEMBER = "00000000-0000-4000-8000-000000000003"
PSQL = ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
        "-h", "127.0.0.1", "-p", "54322", "-U", "postgres", "-d", "postgres"]


def local_only() -> None:
    status = json.loads(subprocess.run(
        ["supabase", "status", "-o", "json"], capture_output=True, text=True, check=True,
    ).stdout)
    url = urlsplit(status["DB_URL"])
    if url.hostname not in {"localhost", "127.0.0.1", "::1"} or url.port != 54322:
        raise RuntimeError("Concurrency tests require disposable local Supabase Postgres")


def environment(name: str) -> dict[str, str]:
    return {
        **os.environ, "PGPASSWORD": "postgres", "PGAPPNAME": name, "PGCONNECT_TIMEOUT": "5",
    }


def sql(query: str) -> str:
    result = subprocess.run(
        PSQL, input=query, capture_output=True, text=True, timeout=15,
        env=environment("teamledger_race_monitor"),
    )
    if result.returncode:
        raise AssertionError(f"Local fixture/query failed: {result.stderr}")
    return result.stdout.strip()


@dataclass(frozen=True)
class RaceTeam:
    team: str
    first: str
    second: str


def race_team() -> RaceTeam:
    local_only()
    fixture = RaceTeam(str(uuid4()), str(uuid4()), str(uuid4()))
    # All IDs are generated or synthetic constants, never external input.
    # Keep audit history in the disposable stack until the next local reset.
    sql(f"""
    begin;
    insert into public.teams(id, name, currency) values ('{fixture.team}', 'Race test', 'USD');
    insert into public.team_memberships(team_id,user_id,role) values
      ('{fixture.team}', '{OWNER}', 'owner'),
      ('{fixture.team}', '{APPROVER}', 'approver'),
      ('{fixture.team}', '{MEMBER}', 'member');
    insert into public.team_budgets(team_id,available_minor) values ('{fixture.team}', 100);
    insert into public.expenses(
        id,team_id,submitted_by,amount_minor,description,expense_date
    ) values
      ('{fixture.first}', '{fixture.team}', '{MEMBER}', 70, 'First test expense', current_date),
      ('{fixture.second}', '{fixture.team}', '{MEMBER}', 70, 'Second test expense', current_date);
    insert into public.expense_splits(team_id,expense_id,user_id,amount_minor) values
      ('{fixture.team}', '{fixture.first}', '{MEMBER}', 70),
      ('{fixture.team}', '{fixture.second}', '{MEMBER}', 70);
    commit;
    """)
    return fixture


def transaction(actor: str, operation: str) -> str:
    claims = json.dumps({"sub": actor, "role": "authenticated"})
    return f"""
\\set VERBOSITY verbose
begin;
set local statement_timeout = '30s';
set local idle_in_transaction_session_timeout = '30s';
set local role authenticated;
select set_config('request.jwt.claims', '{claims}', true);
{operation};
"""


def send(process: subprocess.Popen[bytes], command: str) -> None:
    assert process.stdin is not None
    process.stdin.write(command.encode())
    process.stdin.flush()


def await_marker(process: subprocess.Popen[bytes], marker: bytes) -> None:
    assert process.stdout is not None
    deadline = time.monotonic() + 15
    output = b""
    while time.monotonic() < deadline:
        remaining = max(0, deadline - time.monotonic())
        ready, _, _ = select.select([process.stdout], [], [], remaining)
        if not ready:
            break
        chunk = os.read(process.stdout.fileno(), 4096)
        if not chunk:
            break
        output += chunk
        if marker in output:
            return
    raise AssertionError("First transaction did not reach its lock-holding checkpoint")


def assert_waiting(holder: str, waiter: str) -> None:
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        observed = sql(f"""
        select exists (
            select 1 from pg_stat_activity waiting
            join pg_stat_activity holding on holding.application_name = '{holder}'
            where waiting.application_name = '{waiter}' and waiting.wait_event_type = 'Lock'
              and holding.pid = any(pg_blocking_pids(waiting.pid))
        );
        """)
        if observed == "t":
            return
        # Poll an observed database condition; no sleep is used to infer overlap.
        time.sleep(0.05)
    raise AssertionError("Second transaction never demonstrably waited on the first transaction")


def conflict(
    first_actor: str, first_operation: str, second_actor: str,
    second_operation: str, expected_sqlstate: str,
) -> None:
    holder = "race_holder_" + uuid4().hex
    waiter = "race_waiter_" + uuid4().hex
    with (
        subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=environment(holder)) as first,
        subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=environment(waiter)) as second,
    ):
        try:
            send(first, transaction(first_actor, first_operation) + "select 'LOCK_HELD';\n")
            await_marker(first, b"LOCK_HELD")
            send(second, transaction(second_actor, second_operation) + "commit;\n\\q\n")
            # The first transaction is explicitly held open until Postgres
            # reports the second waiting on its lock.
            assert_waiting(holder, waiter)
            send(first, "commit;\n\\q\n")
            _, first_error = first.communicate(timeout=15)
            assert first.returncode == 0, first_error.decode()
            _, second_error = second.communicate(timeout=15)
            assert second.returncode != 0
            assert expected_sqlstate.encode() in second_error, second_error.decode()
        finally:
            for process in (first, second):
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


def snapshot(fixture: RaceTeam) -> dict[str, object]:
    result: dict[str, object] = json.loads(sql(f"""
    select json_build_object(
        'balance', (select available_minor from public.team_budgets where team_id='{fixture.team}'),
        'first_state', (select status from public.expenses where id='{fixture.first}'),
        'second_state', (select status from public.expenses where id='{fixture.second}'),
        'budget_updates', (select count(*) from public.audit_entries where team_id='{fixture.team}'
            and entity_type='team_budgets' and action='UPDATE'),
        'expense_updates', (select count(*) from public.audit_entries where team_id='{fixture.team}'
            and entity_type='expenses' and action='UPDATE'),
        'reimbursements', (select count(*) from public.reimbursements
            where team_id='{fixture.team}'),
        'reimbursement_audits', (select count(*) from public.audit_entries
            where team_id='{fixture.team}' and entity_type='reimbursements' and action='INSERT')
    );
    """))
    return result


def test_competing_approvals_cannot_overdraw_budget() -> None:
    fixture = race_team()
    conflict(
        OWNER, f"select public.decide_expense('{fixture.team}','{fixture.first}','approve')",
        APPROVER, f"select public.decide_expense('{fixture.team}','{fixture.second}','approve')",
        "PT422",
    )
    assert snapshot(fixture) == {
        "balance": 30, "first_state": "approved", "second_state": "pending",
        "budget_updates": 1, "expense_updates": 1, "reimbursements": 0, "reimbursement_audits": 0,
    }


def test_competing_reimbursements_create_exactly_one_record() -> None:
    fixture = race_team()
    sql(transaction(APPROVER,
        f"select public.decide_expense('{fixture.team}','{fixture.first}','approve')") + "commit;")
    conflict(
        OWNER, f"select public.reimburse_expense('{fixture.team}','{fixture.first}')",
        APPROVER, f"select public.reimburse_expense('{fixture.team}','{fixture.first}')",
        "PT409",
    )
    assert snapshot(fixture) == {
        "balance": 30, "first_state": "reimbursed", "second_state": "pending",
        "budget_updates": 1, "expense_updates": 2, "reimbursements": 1, "reimbursement_audits": 1,
    }
    assert sql(
        f"select decided_by from public.expenses where id='{fixture.first}'"
    ) == APPROVER


def test_budget_reduction_racing_approval_shares_same_lock() -> None:
    fixture = race_team()
    conflict(
        OWNER, f"select public.adjust_team_budget('{fixture.team}', -60)",
        APPROVER, f"select public.decide_expense('{fixture.team}','{fixture.first}','approve')",
        "PT422",
    )
    assert snapshot(fixture) == {
        "balance": 40, "first_state": "pending", "second_state": "pending",
        "budget_updates": 1, "expense_updates": 0, "reimbursements": 0, "reimbursement_audits": 0,
    }


def test_approval_racing_pending_edit_freezes_original_amount() -> None:
    fixture = race_team()
    edit = (
        f"select public.edit_pending_expense('{fixture.team}','{fixture.first}', 80, "
        f"'Late edit', current_date, jsonb_build_array(jsonb_build_object("
        f"'user_id','{MEMBER}','amount_minor',80)))"
    )
    conflict(
        APPROVER, f"select public.decide_expense('{fixture.team}','{fixture.first}','approve')",
        MEMBER, edit, "PT409",
    )
    assert snapshot(fixture) == {
        "balance": 30, "first_state": "approved", "second_state": "pending",
        "budget_updates": 1, "expense_updates": 1, "reimbursements": 0, "reimbursement_audits": 0,
    }
    assert sql(f"""
        select e.amount_minor || ':' || sum(s.amount_minor)
        from public.expenses e join public.expense_splits s on s.expense_id=e.id
        where e.id='{fixture.first}' group by e.amount_minor;
    """) == "70:70"
