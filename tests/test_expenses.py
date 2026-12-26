"""Expense calculation, permissions and server-rendered route tests."""

import csv
import json
from collections.abc import Callable
from io import StringIO
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from teamledger.auth import AuthSettings
from teamledger.expenses import ExpenseError, literal_search, make_splits, parse_delta, parse_minor
from teamledger.main import create_app
from teamledger.reports import spreadsheet_text

TEAM = UUID("10000000-0000-4000-8000-000000000001")
OTHER_TEAM = UUID("10000000-0000-4000-8000-000000000002")
ACTOR = UUID("00000000-0000-4000-8000-000000000003")
OTHER = UUID("00000000-0000-4000-8000-000000000001")
EXPENSE = UUID("20000000-0000-4000-8000-000000000001")
TOKEN = "mock.header.signature"
ROOT = f"/teams/{TEAM}/expenses"


def test_equal_splits_distribute_remainder_in_stable_order() -> None:
    splits = make_splits(101, "equal", [ACTOR, OTHER], {})
    assert [(x.user_id, x.amount_minor) for x in splits] == [(OTHER, 51), (ACTOR, 50)]
    assert make_splits(101, "equal", [OTHER, ACTOR], {}) == splits


def test_custom_splits_require_exact_total() -> None:
    splits = make_splits(100, "custom", [ACTOR, OTHER], {ACTOR: "70", OTHER: "30"})
    assert sum(x.amount_minor for x in splits) == 100
    with pytest.raises(ExpenseError, match="add up exactly"):
        make_splits(101, "custom", [ACTOR, OTHER], {ACTOR: "70", OTHER: "30"})


@pytest.mark.parametrize("amount", ["", "0", "-10", "1.25", "1e3", "9223372036854775808", "１"])
def test_invalid_minor_units(amount: str) -> None:
    with pytest.raises(ExpenseError):
        parse_minor(amount)


def test_split_requires_positive_unique_participants() -> None:
    for people in ([], [ACTOR, ACTOR], [ACTOR, OTHER]):
        with pytest.raises(ExpenseError):
            make_splits(1, "equal", people, {})


def test_search_special_characters_are_literal() -> None:
    assert literal_search("a.*(b)") == r"imatch.a\.\*\(b\)"


def auth_api(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/auth/v1/user"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    return httpx.Response(200, json={
        "id": str(ACTOR), "email": "member@example.invalid",
        "role": "authenticated", "is_anonymous": False,
    })


class MockData:
    def __init__(
        self, *, role: str = "member", status: str = "pending",
        submitter: UUID = ACTOR,
    ) -> None:
        self.role = role
        self.status = status
        self.submitter = submitter
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        assert request.headers["apikey"] == "sb_publishable_test"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        params = request.url.params
        if request.url.path == "/rest/v1/team_memberships":
            if "user_id" in params:
                assert params["user_id"] == f"eq.{ACTOR}"
                if params.get("team_id") == f"eq.{OTHER_TEAM}":
                    return httpx.Response(200, json=[])
                return httpx.Response(200, json=[{
                    "team_id": str(TEAM), "user_id": str(ACTOR), "role": self.role,
                    "teams": {"id": str(TEAM), "name": "Northwind Studio", "currency": "USD"},
                }])
            assert params["team_id"] == f"eq.{TEAM}"
            return httpx.Response(200, json=[
                {"user_id": str(ACTOR), "role": self.role},
                {"user_id": str(OTHER), "role": "owner"},
            ])
        if request.url.path == "/rest/v1/expenses":
            assert params["team_id"] == f"eq.{TEAM}"
            return httpx.Response(200, json=[{
                "id": str(EXPENSE), "team_id": str(TEAM), "submitted_by": str(self.submitter),
                "amount_minor": 101, "description": "<script>Lunch</script>",
                "expense_date": "2026-01-15", "status": self.status,
                "expense_splits": [{"user_id": str(ACTOR), "amount_minor": 101}],
            }])
        if request.url.path == "/rest/v1/team_budgets":
            assert params["team_id"] == f"eq.{TEAM}"
            return httpx.Response(200, json=[{"team_id": str(TEAM), "available_minor": 500}])
        if request.url.path == "/rest/v1/rpc/adjust_team_budget":
            assert request.method == "POST"
            return httpx.Response(200, json=600)
        if request.url.path in {
            "/rest/v1/rpc/submit_expense", "/rest/v1/rpc/edit_pending_expense",
            "/rest/v1/rpc/decide_expense", "/rest/v1/rpc/reimburse_expense",
        }:
            assert request.method == "POST"
            return httpx.Response(200, json=str(EXPENSE))
        raise AssertionError("Unexpected Data API request")

    def mutations(self) -> list[httpx.Request]:
        return [call for call in self.calls if call.method == "POST"]


def client_for(
    database: Callable[[httpx.Request], httpx.Response], *, signed_in: bool = True,
) -> TestClient:
    settings = AuthSettings("https://auth.example.invalid", SecretStr("sb_publishable_test"))
    app = create_app(
        settings, auth_transport=httpx.MockTransport(auth_api),
        data_transport=httpx.MockTransport(database),
    )
    client = TestClient(app, base_url="https://teamledger.example.invalid", follow_redirects=False)
    if signed_in:
        client.cookies.set("__Host-teamledger-session", TOKEN)
    return client


def form(client: TestClient, *, mode: str = "equal") -> dict[str, str]:
    return {
        "csrf": client.cookies["__Host-teamledger-csrf"], "description": "Lunch",
        "amount_minor": "101", "expense_date": "2026-01-15", "split_mode": mode,
        f"include_{ACTOR}": "1", f"include_{OTHER}": "1",
        f"split_{ACTOR}": "50", f"split_{OTHER}": "51",
    }


def test_team_list_search_and_detail_are_scoped_and_escaped() -> None:
    data = MockData()
    with client_for(data) as client:
        assert "Northwind Studio" in client.get("/teams").text
        response = client.get(ROOT, params={"q": "a.*(b)", "page": "2"})
        assert response.status_code == 200
        assert "&lt;script&gt;Lunch&lt;/script&gt;" in response.text
        assert "<script>" not in response.text
        request = data.calls[-1]
        assert request.url.params["description"] == literal_search("a.*(b)")
        assert request.url.params["offset"] == "50"
        detail = client.get(f"{ROOT}/{EXPENSE}")
        assert detail.status_code == 200
        assert "expense_splits(user_id,amount_minor)" in data.calls[-1].url.params["select"]
        assert not any(call.url.path.endswith("/expense_splits") for call in data.calls)
        assert client.get(f"/teams/{OTHER_TEAM}/expenses").status_code == 404
        # Membership denial happens before attempting to fetch any expense rows.
        assert data.calls[-1].url.path.endswith("/team_memberships")


def test_unauthenticated_requests_are_redirected() -> None:
    data = MockData()
    with client_for(data, signed_in=False) as client:
        assert client.get(ROOT).headers["location"] == "/"
        assert not data.calls


def test_create_passes_only_validated_data_and_uses_equal_minor_units() -> None:
    data = MockData()
    with client_for(data) as client:
        assert client.get(f"{ROOT}/new").status_code == 200
        response = client.post(f"{ROOT}/new", data=form(client))
        assert response.status_code == 303
        assert response.headers["location"] == f"{ROOT}/{EXPENSE}"
    payload = json.loads(data.mutations()[0].content)
    assert payload == {
        "p_team_id": str(TEAM), "p_amount_minor": 101, "p_description": "Lunch",
        "p_expense_date": "2026-01-15", "p_splits": [
            {"user_id": str(OTHER), "amount_minor": 51},
            {"user_id": str(ACTOR), "amount_minor": 50},
        ],
    }


def test_edit_own_pending_with_custom_splits() -> None:
    data = MockData()
    with client_for(data) as client:
        assert client.get(f"{ROOT}/{EXPENSE}/edit").status_code == 200
        response = client.post(f"{ROOT}/{EXPENSE}/edit", data=form(client, mode="custom"))
        assert response.status_code == 303
        assert data.mutations()[0].url.path.endswith("edit_pending_expense")
        payload = json.loads(data.mutations()[0].content)
        assert payload["p_expense_id"] == str(EXPENSE)
        assert payload["p_splits"][0]["amount_minor"] == 51


@pytest.mark.parametrize("role,status,submitter,expected", [
    ("viewer", "pending", ACTOR, 403),
    ("owner", "pending", OTHER, 403),
    ("member", "approved", ACTOR, 409),
    ("member", "rejected", ACTOR, 409),
    ("member", "reimbursed", ACTOR, 409),
])
def test_edit_denied_for_viewer_other_author_or_terminal(
    role: str, status: str, submitter: UUID, expected: int,
) -> None:
    data = MockData(role=role, status=status, submitter=submitter)
    with client_for(data) as client:
        client.get(ROOT)
        assert client.get(f"{ROOT}/{EXPENSE}/edit").status_code == expected
        assert client.post(f"{ROOT}/{EXPENSE}/edit", data=form(client)).status_code == expected
        assert not data.mutations()


def test_viewer_cannot_create() -> None:
    data = MockData(role="viewer")
    with client_for(data) as client:
        assert "Submit expense" not in client.get(ROOT).text
        assert client.get(f"{ROOT}/new").status_code == 403
        assert client.post(f"{ROOT}/new", data=form(client)).status_code == 403
        assert not data.mutations()


@pytest.mark.parametrize("bad_field,bad_value,expected", [
    ("csrf", "invalid", 403), ("amount_minor", "-1", 400),
    (f"split_{ACTOR}", "99", 400), ("submitted_by", str(OTHER), 400),
    ("team_id", str(OTHER_TEAM), 400),
    ("include_00000000-0000-4000-8000-000000000005", "1", 400),
])
def test_invalid_or_forged_submission_never_reaches_rpc(
    bad_field: str, bad_value: str, expected: int,
) -> None:
    data = MockData()
    with client_for(data) as client:
        client.get(f"{ROOT}/new")
        fields = form(client, mode="custom")
        fields[bad_field] = bad_value
        assert client.post(f"{ROOT}/new", data=fields).status_code == expected
        assert not data.mutations()


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_owner_or_approver_decides_other_pending_expense(action: str) -> None:
    data = MockData(role="approver", submitter=OTHER)
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Approve expense" in page.text and "Reject expense" in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "action": action,
        })
        assert response.status_code == 303
    assert data.mutations()[0].url.path.endswith("decide_expense")
    assert json.loads(data.mutations()[0].content) == {
        "p_team_id": str(TEAM), "p_expense_id": str(EXPENSE), "p_decision": action,
    }


@pytest.mark.parametrize("role,status,submitter,expected", [
    ("viewer", "pending", OTHER, 403),
    ("member", "pending", OTHER, 403),
    ("owner", "pending", ACTOR, 403),
    ("approver", "approved", OTHER, 409),
    ("owner", "rejected", OTHER, 409),
    ("owner", "reimbursed", OTHER, 409),
])
def test_forbidden_decisions_are_denied_before_rpc(
    role: str, status: str, submitter: UUID, expected: int,
) -> None:
    data = MockData(role=role, status=status, submitter=submitter)
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Approve expense" not in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "action": "approve",
        })
        assert response.status_code == expected
        assert not data.mutations()


def test_decision_csrf_and_unknown_action_rejected() -> None:
    data = MockData(role="owner", submitter=OTHER)
    with client_for(data) as client:
        client.get(f"{ROOT}/{EXPENSE}")
        csrf = client.cookies["__Host-teamledger-csrf"]
        assert client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": "forged", "action": "approve",
        }).status_code == 403
        assert client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": csrf, "action": "reimburse",
        }).status_code == 400
        assert not data.mutations()


def test_reimbursement_sends_only_team_and_expense_identity() -> None:
    data = MockData(role="owner", submitter=OTHER, status="approved")
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Mark reimbursed" in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/reimburse", data={
            "csrf": client.cookies["__Host-teamledger-csrf"],
        })
        assert response.status_code == 303
    assert data.mutations()[0].url.path.endswith("reimburse_expense")
    assert json.loads(data.mutations()[0].content) == {
        "p_team_id": str(TEAM), "p_expense_id": str(EXPENSE),
    }


@pytest.mark.parametrize("role,status,expected", [
    ("member", "approved", 403), ("viewer", "approved", 403),
    ("owner", "pending", 409), ("owner", "rejected", 409),
    ("approver", "reimbursed", 409),
])
def test_reimbursement_requires_approver_and_approved_state(
    role: str, status: str, expected: int,
) -> None:
    data = MockData(role=role, status=status)
    with client_for(data) as client:
        page = client.get(f"{ROOT}/{EXPENSE}")
        assert "Mark reimbursed" not in page.text
        response = client.post(f"{ROOT}/{EXPENSE}/reimburse", data={
            "csrf": client.cookies["__Host-teamledger-csrf"],
        })
        assert response.status_code == expected
        assert not data.mutations()


def test_owner_adjusts_budget_with_signed_delta() -> None:
    data = MockData(role="owner")
    url = f"/teams/{TEAM}/budget"
    with client_for(data) as client:
        page = client.get(url)
        assert "500 USD minor units" in page.text
        assert "Adjust budget" in page.text
        response = client.post(url, data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "delta_minor": "-100",
        })
        assert response.status_code == 303
    assert json.loads(data.mutations()[0].content) == {
        "p_team_id": str(TEAM), "p_delta_minor": -100,
    }


@pytest.mark.parametrize("role", ["approver", "member", "viewer"])
def test_non_owner_can_read_but_not_adjust_budget(role: str) -> None:
    data = MockData(role=role)
    url = f"/teams/{TEAM}/budget"
    with client_for(data) as client:
        page = client.get(url)
        assert "500 USD minor units" in page.text and "Adjust budget" not in page.text
        response = client.post(url, data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "delta_minor": "100",
        })
        assert response.status_code == 403
        assert not data.mutations()
        assert client.get(f"/teams/{OTHER_TEAM}/budget").status_code == 404


@pytest.mark.parametrize("value", ["0", "1.5", "-9223372036854775809", "9223372036854775808", "x"])
def test_bad_budget_delta(value: str) -> None:
    with pytest.raises(ExpenseError):
        parse_delta(value)


def test_insufficient_budget_is_a_safe_error() -> None:
    data = MockData(role="approver", submitter=OTHER)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/decide_expense"):
            return httpx.Response(422, json={"message": "private database error"})
        return data(request)

    with client_for(handler) as client:
        client.get(f"{ROOT}/{EXPENSE}")
        response = client.post(f"{ROOT}/{EXPENSE}/decision", data={
            "csrf": client.cookies["__Host-teamledger-csrf"], "action": "approve",
        })
        assert response.status_code == 422
        assert "team budget cannot cover" in response.text
        assert "private database error" not in response.text


AUDIT = f"/teams/{TEAM}/audit"
EXPORT = f"{ROOT}/export.csv"


class ReportData(MockData):
    def __init__(self, *, role: str = "viewer") -> None:
        super().__init__(role=role)
        self.audit_rows: list[dict[str, object]] = [{
            "id": str(UUID(int=i+1)), "team_id": str(TEAM), "actor_id": str(ACTOR),
            "entity_type": "expense_splits", "entity_id": str(ACTOR), "action": "INSERT",
            "occurred_at": "2026-01-15T12:30:00+00:00",
            "entity_key": {"expense_id": str(EXPENSE), "user_id": str(ACTOR), "team_id": str(TEAM)},
        } for i in range(51)]
        self.expense_rows: list[dict[str, object]] = [{
            "id": str(UUID(int=i+1)), "team_id": str(TEAM), "submitted_by": str(ACTOR),
            "amount_minor": 101, "description": 'Supplies, "paper"\nPens',
            "expense_date": "2026-01-15", "status": "pending",
        } for i in range(51)]
        self.content_range: str | None = "0-50/51"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/rest/v1/audit_entries" or (
            path == "/rest/v1/expenses" and request.headers.get("Prefer") == "count=exact"
        ):
            self.calls.append(request)
            assert request.method == "GET"
            assert request.headers["apikey"] == "sb_publishable_test"
            assert request.headers["Authorization"] == f"Bearer {TOKEN}"
            assert request.url.params["team_id"] == f"eq.{TEAM}"
            if path.endswith("audit_entries"):
                return httpx.Response(200, json=self.audit_rows)
            headers = {"Content-Range": self.content_range} if self.content_range else {}
            return httpx.Response(200, json=self.expense_rows, headers=headers)
        return super().__call__(request)


@pytest.mark.parametrize("role", ["owner", "approver", "member", "viewer"])
def test_team_reports_are_readable_by_every_role(role: str) -> None:
    data = ReportData(role=role)
    with client_for(data) as client:
        screen = client.get(ROOT, params={"q": "a+b", "page": "2"})
        assert f'href="{AUDIT}"' in screen.text
        assert f'href="{EXPORT}?q=a%2Bb"' in screen.text
        audit = client.get(AUDIT)
        assert audit.status_code == 200
        assert f"expense_id: {EXPENSE}" in audit.text and f"user_id: {ACTOR}" in audit.text
        assert audit.text.count("<time ") == 50
        assert 'href="?page=2"' in audit.text
        assert data.calls[-1].url.params["order"] == "occurred_at.desc,id.desc"
        assert data.calls[-1].url.params["limit"] == "51"
        assert client.get(AUDIT, params={"page": "2"}).status_code == 200
        assert data.calls[-1].url.params["offset"] == "50"
        response = client.get(EXPORT, params={"q": "a+b", "page": "2"})
        assert response.status_code == 200
        assert response.headers["content-disposition"] == (
            f'attachment; filename="expenses-{TEAM}.csv"'
        )
        assert response.headers["content-type"].startswith("text/csv")
        assert response.headers["cache-control"] == "no-store"
        rows = list(csv.DictReader(StringIO(response.text)))
        assert len(rows) == 51
        assert rows[0] == {
            "expense_id": str(UUID(int=1)), "expense_date": "2026-01-15",
            "description": 'Supplies, "paper"\nPens', "status": "pending",
            "amount_minor": "101", "currency": "USD", "submitted_by": str(ACTOR),
        }
        request = data.calls[-1]
        assert request.url.params["description"] == literal_search("a+b")
        assert request.url.params["limit"] == "1000"
        assert request.url.params["order"] == "expense_date.desc,id.desc"
        assert "offset" not in request.url.params
        assert not data.mutations()


@pytest.mark.parametrize("resource", ["audit", "expenses/export.csv"])
def test_reports_require_signed_in_team_membership(resource: str) -> None:
    data = ReportData()
    with client_for(data, signed_in=False) as client:
        assert client.get(f"/teams/{TEAM}/{resource}").status_code == 303
        assert not data.calls
    with client_for(data) as client:
        assert client.get(f"/teams/{OTHER_TEAM}/{resource}").status_code == 404
        assert len(data.calls) == 1
        assert data.calls[0].url.path.endswith("/team_memberships")


def test_audit_legacy_keys_and_empty_page_are_honest() -> None:
    data = ReportData()
    data.audit_rows = [dict(data.audit_rows[0], entity_key=None, actor_id=None)]
    with client_for(data) as client:
        result = client.get(AUDIT)
        assert "Full record key not recorded" in result.text
        assert f"ID: {ACTOR}" in result.text
        assert "Not recorded" in result.text
        assert client.post(AUDIT, data={}).status_code == 405
        data.audit_rows = []
        assert "No audit entries on this page." in client.get(AUDIT).text
        assert not data.mutations()


def test_reports_reject_cross_team_rows_even_from_upstream() -> None:
    data = ReportData()
    data.expense_rows[0]["team_id"] = str(OTHER_TEAM)
    data.audit_rows[0]["team_id"] = str(OTHER_TEAM)
    with client_for(data) as client:
        for path in (AUDIT, EXPORT):
            response = client.get(path)
            assert response.status_code == 503
            assert "Invalid " in response.text
            assert str(OTHER_TEAM) not in response.text
            assert "content-disposition" not in response.headers


@pytest.mark.parametrize("header,status", [
    ("0-50/1001", 422), ("0-50/100", 422), ("0-50/50", 503), ("0-50/*", 503), (None, 503),
    ("0-0/51", 503), ("*/51", 503),
])
def test_export_refuses_incomplete_or_unverifiable_results(header: str | None, status: int) -> None:
    data = ReportData()
    data.content_range = header
    with client_for(data) as client:
        response = client.get(EXPORT)
        assert response.status_code == status
        assert "content-disposition" not in response.headers
        assert "Supplies" not in response.text


def test_export_empty_results_contain_header_only() -> None:
    data = ReportData()
    data.expense_rows = []
    data.content_range = "*/0"
    with client_for(data) as client:
        result = client.get(EXPORT)
        assert result.status_code == 200
        assert list(csv.reader(StringIO(result.text))) == [[
            "expense_id", "expense_date", "description", "status", "amount_minor",
            "currency", "submitted_by",
        ]]


def test_export_allows_exactly_one_thousand_rows() -> None:
    data = ReportData()
    data.expense_rows = [
        dict(data.expense_rows[0], id=str(UUID(int=i + 1))) for i in range(1000)
    ]
    data.content_range = "0-999/1000"
    with client_for(data) as client:
        response = client.get(EXPORT)
        assert response.status_code == 200
        assert len(list(csv.DictReader(StringIO(response.text)))) == 1000


@pytest.mark.parametrize("value", [
    "=1+1", "+1", "-1", "@SUM(1)", "  =1+1", "\tPlain", "\rPlain",
    "\nPlain", "\ufeff=1+1", "＝1+1", "＋1", "－1", "＠SUM(1)",
])
def test_formula_like_descriptions_are_exported_as_text(value: str) -> None:
    assert spreadsheet_text(value) == "'" + value


def test_csv_quotes_and_formula_protection_preserve_field_boundaries() -> None:
    data = ReportData()
    description = '=1+1,"nested"\nNext'
    data.expense_rows = [dict(data.expense_rows[0], description=description)]
    data.content_range = "0-0/1"
    with client_for(data) as client:
        result = client.get(EXPORT)
        assert result.status_code == 200
        rows = list(csv.reader(StringIO(result.text)))
        assert len(rows) == 2 and len(rows[1]) == len(rows[0])
        assert rows[1][2] == "'" + description
        assert data.expense_rows[0]["description"] == description


def test_report_query_limits_are_enforced() -> None:
    data = ReportData()
    with client_for(data) as client:
        assert client.get(EXPORT, params={"q": "x" * 101}).status_code == 422
        assert client.get(AUDIT, params={"page": 0}).status_code == 422
        assert client.get(AUDIT, params={"page": 10001}).status_code == 422
        assert not data.calls
        last_page = client.get(AUDIT, params={"page": 10000})
        assert last_page.status_code == 200
        assert 'href="?page=10001"' not in last_page.text
