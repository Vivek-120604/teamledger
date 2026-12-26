"""FastAPI application entry point."""

import secrets
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import RequestResponseEndpoint

from teamledger.auth import (
    MAX_SESSION_SECONDS,
    AuthRejected,
    AuthSettings,
    AuthUnavailable,
    SupabaseAuth,
)
from teamledger.session import SessionCookies, read_form


class HealthResponse(BaseModel):
    status: str


def create_app(
    settings: AuthSettings | None = None, *, auth_transport: httpx.BaseTransport | None = None
) -> FastAPI:
    """Build the application without external service connections at import time."""
    app = FastAPI(title="Teamledger", version="0.1.0")
    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
    settings = settings or AuthSettings.from_environment()
    auth = SupabaseAuth(settings, auth_transport) if settings else None
    cookies = SessionCookies(secure=settings.secure_cookies if settings else True)

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    def login_page(
        request: Request, *, error: str | None = None, status: int = 200
    ) -> Response:
        csrf = cookies.csrf_token(request)
        response = templates.TemplateResponse(
            request=request, name="index.html", status_code=status,
            context={"configured": auth is not None, "csrf": csrf, "error": error},
        )
        cookies.set_csrf(response, csrf)
        return response

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> Response:
        if auth is not None and request.cookies.get(cookies.access):
            return RedirectResponse("/workspace", status_code=303)
        return login_page(request)

    @app.post("/signin")
    async def sign_in(request: Request) -> Response:
        if auth is None:
            return login_page(request, error="Sign-in is not configured.", status=503)
        form = await read_form(request, {"email", "password", "csrf"})
        cookies.validate_csrf(request, form["csrf"])
        email, password = form["email"].strip(), form["password"]
        if not email or len(email) > 254 or not password or len(password) > 1024:
            return login_page(request, error="Enter a valid email and password.", status=400)
        try:
            session = await run_in_threadpool(auth.sign_in, email, password)
        except AuthRejected:
            return login_page(request, error="Invalid email or password.", status=401)
        except AuthUnavailable:
            return login_page(request, error="Sign-in unavailable. Try again later.", status=503)
        response = RedirectResponse("/workspace", status_code=303)
        cookies.set_access(
            response, session.access_token.get_secret_value(),
            min(session.expires_in, MAX_SESSION_SECONDS),
        )
        cookies.set_csrf(response, secrets.token_urlsafe(32))
        return response

    @app.get("/workspace", response_class=HTMLResponse)
    def workspace(request: Request) -> Response:
        token = request.cookies.get(cookies.access)
        if auth is None or not token:
            return RedirectResponse("/", status_code=303)
        try:
            user = auth.user(token)
        except AuthRejected:
            response = RedirectResponse("/", status_code=303)
            cookies.clear(response)
            return response
        except AuthUnavailable:
            return HTMLResponse("Authentication unavailable. Try again later.", status_code=503)
        csrf = cookies.csrf_token(request)
        page = templates.TemplateResponse(
            request=request, name="workspace.html", context={"user": user, "csrf": csrf}
        )
        cookies.set_csrf(page, csrf)
        return page

    @app.post("/signout")
    async def sign_out(request: Request) -> Response:
        form = await read_form(request, {"csrf"})
        cookies.validate_csrf(request, form["csrf"])
        token = request.cookies.get(cookies.access)
        response: Response = RedirectResponse("/", status_code=303)
        if auth is not None and token:
            try:
                await run_in_threadpool(auth.sign_out, token)
            except AuthRejected:
                pass
            except AuthUnavailable:
                response = HTMLResponse(
                    'Signed out of this browser. The server session could not be closed. '
                    '<a href="/">Return to sign-in</a>.',
                    status_code=503,
                )
        cookies.clear(response)
        return response

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(status="ok")

    return app


app = create_app()
