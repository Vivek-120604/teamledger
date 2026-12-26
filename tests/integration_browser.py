"""Drive the application in Chromium against a disposable local Supabase stack."""

import csv
import secrets
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from uuid import uuid4

import httpx
import uvicorn
from integration_auth import local_api
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, expect, sync_playwright
from pydantic import SecretStr

from teamledger.auth import AuthSettings
from teamledger.main import create_app


@contextmanager
def running_app(settings: AuthSettings) -> Iterator[str]:
    # Bind a loopback-only ephemeral port before starting Uvicorn so there is
    # no race with another process taking the port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            create_app(settings), host="127.0.0.1", port=port,
            log_level="warning", access_log=False,
        ))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Local Teamledger server did not start")
                time.sleep(0.025)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=15)
            assert not thread.is_alive(), "Local Teamledger server did not stop"


@dataclass(frozen=True)
class BrowserUser:
    id: str
    email: str
    password: SecretStr


def fixture_user(api: httpx.Client, headers: dict[str, str], role: str, team: str) -> BrowserUser:
    email = f"browser-{uuid4().hex}@example.com"
    password = SecretStr(secrets.token_urlsafe(32) + "Aa1!")
    created = api.post("/auth/v1/admin/users", headers=headers, json={
        "email": email, "password": password.get_secret_value(), "email_confirm": True,
    })
    assert created.status_code in {200, 201}, "Disposable auth fixture creation failed"
    user_id = str(created.json()["id"])
    member = api.post("/rest/v1/team_memberships", headers=headers, json={
        "team_id": team, "user_id": user_id, "role": role,
    })
    assert member.status_code in {200, 201, 204}, "Disposable membership creation failed"
    return BrowserUser(user_id, email, password)


def sign_in(page: Page, app_url: str, user: BrowserUser) -> None:
    page.goto(app_url)
    page.get_by_label("Email", exact=True).fill(user.email)
    try:
        page.get_by_label("Password", exact=True).fill(user.password.get_secret_value())
    except PlaywrightError:
        # Playwright action logs can include filled values on error.
        raise AssertionError("Password field could not be filled") from None
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_text(f"Signed in as {user.email}")).to_be_visible()
    page.get_by_role("link", name="View my teams").click()
    expect(page.get_by_role("heading", name="My teams")).to_be_visible()
    expect(page.get_by_role("heading", name="Cedar Workshop")).to_have_count(0)
    page.get_by_role("link", name="View expenses").click()


def sign_out(page: Page) -> None:
    page.get_by_role("navigation").get_by_role("link", name="Teamledger", exact=True).click()
    page.get_by_role("button", name="Sign out").click()
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()


def nav(page: Page, name: str) -> None:
    page.get_by_role("navigation").get_by_role("link", name=name, exact=True).click()


def test_expense_lifecycle_in_chromium(tmp_path: Path) -> None:
    origin, public, admin_headers = local_api()
    team = str(uuid4())
    team_name = "Browser flow studio"
    other_team = "10000000-0000-4000-8000-000000000002"
    # Provision a fresh team inside the disposable database, independently of
    # fixtures used by other integration tests. Audit rows persist until reset.
    with httpx.Client(base_url=origin, timeout=15, trust_env=False) as api:
        created = api.post("/rest/v1/teams", headers=admin_headers, json={
            "id": team, "name": team_name, "currency": "USD",
        })
        assert created.status_code in {200, 201, 204}
        funded = api.post("/rest/v1/team_budgets", headers=admin_headers, json={
            "team_id": team, "available_minor": 10_000,
        })
        assert funded.status_code in {200, 201, 204}
        member = fixture_user(api, admin_headers, "member", team)
        owner = fixture_user(api, admin_headers, "owner", team)

    settings = AuthSettings(origin, SecretStr(public), secure_cookies=False)
    with (
        running_app(settings) as app_url,
        sync_playwright() as playwright,
        playwright.chromium.launch() as browser,
    ):
        context = browser.new_context(
            accept_downloads=True, viewport={"width": 1100, "height": 800},
        )
        page = context.new_page()
        page.set_default_timeout(15_000)
        sign_in(page, app_url, member)
        expect(page.get_by_text(team_name, exact=False)).to_be_visible()
        forbidden = page.goto(f"{app_url}/teams/{other_team}/expenses")
        assert forbidden is not None and forbidden.status == 404
        page.goto(f"{app_url}/teams/{team}/expenses")
        page.get_by_role("link", name="Submit expense").click()
        page.get_by_label("Description").fill("Browser lunch <b>meal</b>")
        page.get_by_label("Amount (USD minor units)").fill("101")
        page.get_by_label("Expense date").fill("2026-01-15")
        page.get_by_role("checkbox", name=f"{owner.id} (owner)").check()
        page.get_by_role("button", name="Submit expense").click()
        expect(page.get_by_role("heading", name="Browser lunch <b>meal</b>")).to_be_visible()
        expect(page.locator("h1 b")).to_have_count(0)
        expense_url = page.url
        expense_id = expense_url.rsplit("/", 1)[1]
        expect(page.locator(".status")).to_have_text("Pending")
        allocations = page.locator("tbody tr td.number")
        assert sorted(int(value) for value in allocations.all_text_contents()) == [50, 51]
        expect(page.get_by_role("button", name="Approve expense")).to_have_count(0)

        description = "Browser supplies (A+B)*"
        page.get_by_role("link", name="Edit expense").click()
        page.get_by_label("Description").fill(description)
        page.get_by_label("Split method").select_option("custom")
        page.get_by_label(f"Custom allocation for {member.id}").fill("77")
        page.get_by_label(f"Custom allocation for {owner.id}").fill("24")
        page.get_by_role("button", name="Save changes").click()
        expect(page.get_by_role("heading", name=description, exact=True)).to_be_visible()
        assert page.url == expense_url
        assert sorted(int(value) for value in allocations.all_text_contents()) == [24, 77]
        sign_out(page)
        page.goto(expense_url)
        expect(page.get_by_role("heading", name="Sign in")).to_be_visible()

        sign_in(page, app_url, owner)
        nav(page, "Team budget")
        expect(page.get_by_role("heading", name="10000 USD minor units")).to_be_visible()
        adjustment = page.get_by_label("Adjustment (USD minor units)")
        adjustment.fill("invalid")
        expect(page.locator("#delta:invalid")).to_be_visible()
        adjustment.fill("+200")
        page.get_by_role("button", name="Adjust budget").click()
        expect(page.get_by_role("heading", name="10200 USD minor units")).to_be_visible()
        nav(page, "Expenses")
        page.get_by_label("Search descriptions").fill("(A+B)*")
        page.get_by_role("button", name="Search", exact=True).click()
        page.get_by_role("link", name=description, exact=True).click()
        page.get_by_role("button", name="Approve expense").click()
        expect(page.locator(".status")).to_have_text("Approved")
        expect(page.get_by_role("link", name="Edit expense")).to_have_count(0)
        page.get_by_role("button", name="Mark reimbursed").click()
        expect(page.locator(".status")).to_have_text("Reimbursed")
        expect(page.get_by_role("button", name="Mark reimbursed")).to_have_count(0)
        nav(page, "Team budget")
        expect(page.get_by_role("heading", name="10099 USD minor units")).to_be_visible()

        page.set_viewport_size({"width": 390, "height": 844})
        nav(page, "Audit log")
        expect(page.get_by_role("heading", name="Audit log")).to_be_visible()
        events = page.get_by_role("row").filter(has_text=expense_id)
        expect(events.filter(has_text=owner.id).first).to_be_visible()
        expect(events.filter(has_text=member.id).first).to_be_visible()
        nav(page, "Expenses")
        page.get_by_label("Search descriptions").fill("(A+B)*")
        page.get_by_role("button", name="Search", exact=True).click()
        with page.expect_download() as download:
            page.get_by_role("link", name="Download CSV").click()
        path = tmp_path / "expenses.csv"
        download.value.save_as(path)
        with path.open(encoding="utf-8", newline="") as file:
            rows = list(csv.DictReader(file))
        assert rows == [{
            "expense_id": expense_id, "expense_date": "2026-01-15",
            "description": description, "status": "reimbursed", "amount_minor": "101",
            "currency": "USD", "submitted_by": member.id,
        }]
        sign_out(page)
        context.close()
