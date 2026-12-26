"""Explicit integration test against a disposable local Supabase stack.

Run via pytest tests/integration_auth.py after supabase start. Never point
this test at a hosted project; the admin key is used only for synthetic
fixtures on the disposable instance. Expense audit history is kept until reset.
"""

import csv
import json
import secrets
import subprocess
from io import StringIO
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr

from teamledger.auth import AuthSettings
from teamledger.main import create_app


def local_api() -> tuple[str, str, dict[str, str]]:
    status: dict[str, str] = json.loads(subprocess.run(
        ["supabase", "status", "-o", "json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    origin = status["API_URL"].rstrip("/")
    parsed = urlsplit(origin)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("Integration tests require a local disposable Supabase instance")
    if parsed.port != 54321:
        raise RuntimeError("Unexpected local Supabase API port")
    public = status.get("PUBLISHABLE_KEY") or status["ANON_KEY"]
    admin = status.get("SERVICE_ROLE_KEY") or status["SECRET_KEY"]
    admin_headers = {"apikey": admin}
    if not admin.startswith("sb_secret_"):
        admin_headers["Authorization"] = f"Bearer {admin}"

    return origin, public, admin_headers


def test_real_supabase_password_auth_and_tenant_isolation() -> None:
    origin, public, admin_headers = local_api()
    email = f"auth-{uuid4().hex}@example.com"
    password = secrets.token_urlsafe(32) + "Aa1!"
    with httpx.Client(base_url=origin, timeout=15, trust_env=False) as api:
        created = api.post("/auth/v1/admin/users", headers=admin_headers, json={
            "email": email, "password": password, "email_confirm": True,
        })
        assert created.status_code in {200, 201}
        user_id = created.json()["id"]
        try:
            settings = AuthSettings(origin, SecretStr(public))
            with TestClient(
                create_app(settings), base_url="https://teamledger.example.invalid",
                follow_redirects=False,
            ) as browser:
                assert browser.get("/workspace").status_code == 303
                assert browser.get("/").status_code == 200
                csrf = browser.cookies["__Host-teamledger-csrf"]
                wrong = browser.post("/signin", data={
                    "csrf": csrf, "email": email, "password": "incorrect-password",
                })
                assert wrong.status_code == 401
                reply = browser.post("/signin", data={
                    "csrf": csrf, "email": email, "password": password,
                })
                assert reply.status_code == 303
                token = browser.cookies["__Host-teamledger-session"]
                assert browser.get("/workspace").status_code == 200
                page = browser.get("/workspace")
                assert email in page.text
                if token in page.text:
                    raise AssertionError("Access token was exposed in rendered HTML")
                # A real signed-in user without memberships cannot read any team.
                teams = api.get("/rest/v1/teams", headers={
                    "apikey": public, "Authorization": f"Bearer {token}",
                })
                assert teams.status_code == 200
                assert teams.json() == []
                logout = browser.post("/signout", data={
                    "csrf": browser.cookies["__Host-teamledger-csrf"],
                })
                assert logout.status_code == 303
                assert "__Host-teamledger-session" not in browser.cookies
                assert browser.get("/workspace").status_code == 303
        finally:
            removed = api.delete(f"/auth/v1/admin/users/{user_id}", headers=admin_headers)
            assert removed.status_code in {200, 204}


def test_real_expense_submission_search_edit_and_cross_team_denial() -> None:
    origin, public, admin_headers = local_api()
    team = "10000000-0000-4000-8000-000000000001"
    other_team = "10000000-0000-4000-8000-000000000002"
    other_member = "00000000-0000-4000-8000-000000000001"
    root = f"/teams/{team}/expenses"
    email = f"expense-{uuid4().hex}@example.com"
    password = secrets.token_urlsafe(32) + "Aa1!"
    # This account and its append-only audit history stay only in the
    # disposable local stack; a database reset removes the whole fixture.
    with httpx.Client(base_url=origin, timeout=15, trust_env=False) as api:
        created = api.post("/auth/v1/admin/users", headers=admin_headers, json={
            "email": email, "password": password, "email_confirm": True,
        })
        assert created.status_code in {200, 201}
        user_id = created.json()["id"]
        membership = api.post("/rest/v1/team_memberships", headers=admin_headers, json={
            "team_id": team, "user_id": user_id, "role": "member",
        })
        assert membership.status_code in {200, 201, 204}
        settings = AuthSettings(origin, SecretStr(public))
        with TestClient(
            create_app(settings), base_url="https://teamledger.example.invalid",
            follow_redirects=False,
        ) as browser:
            assert browser.get("/").status_code == 200
            login = browser.post("/signin", data={
                "csrf": browser.cookies["__Host-teamledger-csrf"],
                "email": email, "password": password,
            })
            assert login.status_code == 303
            teams = browser.get("/teams")
            assert teams.status_code == 200
            assert "Northwind Studio" in teams.text and "Cedar Workshop" not in teams.text
            assert browser.get(f"/teams/{other_team}/expenses").status_code == 404
            assert browser.get(f"{root}/new").status_code == 200
            form = {
                "csrf": browser.cookies["__Host-teamledger-csrf"],
                "description": "New supplies (A+B)*", "amount_minor": "101",
                "expense_date": "2026-01-15", "split_mode": "equal",
                f"include_{user_id}": "1", f"include_{other_member}": "1",
            }
            submitted = browser.post(f"{root}/new", data=form)
            assert submitted.status_code == 303
            detail_url = submitted.headers["location"]
            expense_id = detail_url.rsplit("/", 1)[1]
            assert browser.get(detail_url).status_code == 200
            search = browser.get(root, params={"q": "(A+B)*"})
            assert search.status_code == 200
            assert detail_url in search.text
            assert browser.get(root, params={"q": "not-a-real-description"}).status_code == 200
            assert detail_url not in browser.get(root, params={"q": "nomatch"}).text
            token = browser.cookies["__Host-teamledger-session"]
            headers = {"apikey": public, "Authorization": f"Bearer {token}"}
            splits = api.get("/rest/v1/expense_splits", headers=headers, params={
                "expense_id": f"eq.{expense_id}", "select": "amount_minor",
            })
            assert splits.status_code == 200
            assert sorted(row["amount_minor"] for row in splits.json()) == [50, 51]
            assert browser.get(f"{detail_url}/edit").status_code == 200
            form.update({
                "description": "Updated supplies", "split_mode": "custom",
                f"split_{user_id}": "77", f"split_{other_member}": "24",
            })
            assert browser.post(f"{detail_url}/edit", data=form).status_code == 303
            assert "Updated supplies" in browser.get(detail_url).text
            audit = browser.get(f"/teams/{team}/audit")
            assert audit.status_code == 200
            assert expense_id in audit.text and user_id in audit.text
            assert "Insert" in audit.text and "Update" in audit.text
            exported = browser.get(f"{root}/export.csv", params={"q": "Updated supplies"})
            assert exported.status_code == 200
            rows = list(csv.DictReader(StringIO(exported.text)))
            assert len(rows) == 1
            assert rows[0]["expense_id"] == expense_id
            assert rows[0]["description"] == "Updated supplies"
            assert rows[0]["amount_minor"] == "101"
            # A signed-in caller can use the RPC directly without Python form
            # validation. The database must reject dates outside the app range.
            for unsupported_date in ("infinity", "10000-01-01"):
                payload = {
                    "p_team_id": team, "p_amount_minor": 101,
                    "p_description": "Unsupported date", "p_expense_date": unsupported_date,
                    "p_splits": [{"user_id": user_id, "amount_minor": 101}],
                }
                rejected = api.post("/rest/v1/rpc/submit_expense", headers=headers, json=payload)
                assert rejected.status_code == 400 and rejected.json()["code"] == "23514"
                rejected = api.post("/rest/v1/rpc/edit_pending_expense", headers=headers,
                                    json={**payload, "p_expense_id": expense_id})
                assert rejected.status_code == 400 and rejected.json()["code"] == "23514"
            assert "Updated supplies" in browser.get(detail_url).text
            assert browser.get(root).status_code == 200
            for supported_date in ("0001-01-01", "9999-12-31"):
                form["expense_date"] = supported_date
                assert browser.post(f"{detail_url}/edit", data=form).status_code == 303
                detail = browser.get(detail_url)
                assert detail.status_code == 200 and supported_date in detail.text
                exported = browser.get(f"{root}/export.csv", params={"q": "Updated supplies"})
                assert exported.status_code == 200
                rows = list(csv.DictReader(StringIO(exported.text)))
                assert len(rows) == 1 and rows[0]["expense_date"] == supported_date
            # No direct table write permissions were opened.
            direct = api.patch("/rest/v1/expenses", params={"id": f"eq.{expense_id}"},
                               headers=headers, json={"description": "bypass"})
            assert direct.status_code == 403
            assert browser.get(f"/teams/{other_team}/expenses/{expense_id}").status_code == 404
            logout = browser.post("/signout", data={
                "csrf": browser.cookies["__Host-teamledger-csrf"],
            })
            assert logout.status_code == 303


def test_real_approval_budget_adjustment_and_reimbursement() -> None:
    origin, public, admin_headers = local_api()
    team = "10000000-0000-4000-8000-000000000001"
    expense = "20000000-0000-4000-8000-000000000001"
    root = f"/teams/{team}/expenses/{expense}"
    budget_url = f"/teams/{team}/budget"
    email = f"owner-{uuid4().hex}@example.com"
    password = secrets.token_urlsafe(32) + "Aa1!"
    with httpx.Client(base_url=origin, timeout=15, trust_env=False) as api:
        created = api.post("/auth/v1/admin/users", headers=admin_headers, json={
            "email": email, "password": password, "email_confirm": True,
        })
        assert created.status_code in {200, 201}
        user_id = created.json()["id"]
        membership = api.post("/rest/v1/team_memberships", headers=admin_headers, json={
            "team_id": team, "user_id": user_id, "role": "owner",
        })
        assert membership.status_code in {200, 201, 204}
        with TestClient(
            create_app(AuthSettings(origin, SecretStr(public))),
            base_url="https://teamledger.example.invalid", follow_redirects=False,
        ) as browser:
            browser.get("/")
            login = browser.post("/signin", data={
                "csrf": browser.cookies["__Host-teamledger-csrf"],
                "email": email, "password": password,
            })
            assert login.status_code == 303
            token = browser.cookies["__Host-teamledger-session"]
            headers = {"apikey": public, "Authorization": f"Bearer {token}"}

            def current_budget() -> int:
                result = api.get("/rest/v1/team_budgets", headers=headers, params={
                    "team_id": f"eq.{team}", "select": "available_minor",
                })
                assert result.status_code == 200
                balance: int = result.json()[0]["available_minor"]
                return balance

            original = current_budget()
            assert browser.get(budget_url).status_code == 200
            adjusted = browser.post(budget_url, data={
                "csrf": browser.cookies["__Host-teamledger-csrf"], "delta_minor": "200",
            })
            assert adjusted.status_code == 303
            assert current_budget() == original + 200
            assert "Approve expense" in browser.get(root).text
            decision = browser.post(f"{root}/decision", data={
                "csrf": browser.cookies["__Host-teamledger-csrf"], "action": "approve",
            })
            assert decision.status_code == 303
            # The seed fixture's amount is 1500 minor units.
            assert current_budget() == original + 200 - 1500
            assert "Mark reimbursed" in browser.get(root).text
            reimbursement = browser.post(f"{root}/reimburse", data={
                "csrf": browser.cookies["__Host-teamledger-csrf"],
            })
            assert reimbursement.status_code == 303
            assert "Reimbursed" in browser.get(root).text
            assert current_budget() == original + 200 - 1500
            duplicate = api.post("/rest/v1/rpc/reimburse_expense", headers=headers, json={
                "p_team_id": team, "p_expense_id": expense,
            })
            assert duplicate.status_code == 409
            records = api.get("/rest/v1/reimbursements", headers=headers, params={
                "expense_id": f"eq.{expense}", "select": "amount_minor,reimbursed_by",
            })
            assert records.status_code == 200
            assert records.json() == [{"amount_minor": 1500, "reimbursed_by": user_id}]


def test_real_viewer_reports_and_direct_tenant_isolation() -> None:
    origin, public, admin_headers = local_api()
    team = "10000000-0000-4000-8000-000000000001"
    other_team = "10000000-0000-4000-8000-000000000002"
    root = f"/teams/{team}"
    email = f"viewer-{uuid4().hex}@example.com"
    password = secrets.token_urlsafe(32) + "Aa1!"
    with httpx.Client(base_url=origin, timeout=15, trust_env=False) as api:
        created = api.post("/auth/v1/admin/users", headers=admin_headers, json={
            "email": email, "password": password, "email_confirm": True,
        })
        assert created.status_code in {200, 201}
        user_id = created.json()["id"]
        membership = api.post("/rest/v1/team_memberships", headers=admin_headers, json={
            "team_id": team, "user_id": user_id, "role": "viewer",
        })
        assert membership.status_code in {200, 201, 204}
        with TestClient(
            create_app(AuthSettings(origin, SecretStr(public))),
            base_url="https://teamledger.example.invalid", follow_redirects=False,
        ) as browser:
            browser.get("/")
            login = browser.post("/signin", data={
                "csrf": browser.cookies["__Host-teamledger-csrf"],
                "email": email, "password": password,
            })
            assert login.status_code == 303
            audit = browser.get(f"{root}/audit")
            assert audit.status_code == 200
            assert "Not recorded" in audit.text
            assert other_team not in audit.text
            report = browser.get(f"{root}/expenses/export.csv")
            assert report.status_code == 200
            rows = list(csv.DictReader(StringIO(report.text)))
            assert "Team lunch" in {row["description"] for row in rows}
            assert "Printing" not in {row["description"] for row in rows}
            empty = browser.get(f"{root}/expenses/export.csv", params={"q": uuid4().hex})
            assert empty.status_code == 200
            assert list(csv.DictReader(StringIO(empty.text))) == []
            assert browser.get(f"/teams/{other_team}/audit").status_code == 404
            assert browser.get(f"/teams/{other_team}/expenses/export.csv").status_code == 404
            headers = {
                "apikey": public, "Authorization": (
                    f'Bearer {browser.cookies["__Host-teamledger-session"]}'
                ),
            }
            for table in ("audit_entries", "expenses"):
                own = api.get(f"/rest/v1/{table}", headers=headers, params={"select": "team_id"})
                assert own.status_code == 200
                assert own.json()
                assert {row["team_id"] for row in own.json()} == {team}
                outside = api.get(f"/rest/v1/{table}", headers=headers, params={
                    "team_id": f"eq.{other_team}", "select": "team_id",
                })
                assert outside.status_code == 200 and outside.json() == []
            forbidden = api.delete("/rest/v1/audit_entries", headers=headers,
                                   params={"team_id": f"eq.{team}"})
            assert forbidden.status_code == 403
