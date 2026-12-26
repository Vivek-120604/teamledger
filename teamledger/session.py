"""Cookie and CSRF handling for server-rendered forms."""

import hmac
import re
import secrets
from dataclasses import dataclass
from urllib.parse import parse_qs

from fastapi import HTTPException, Request, Response

CSRF_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
MAX_FORM_BYTES = 16_384


@dataclass(frozen=True)
class SessionCookies:
    secure: bool

    @property
    def access(self) -> str:
        return "__Host-teamledger-session" if self.secure else "teamledger-session"

    @property
    def csrf(self) -> str:
        return "__Host-teamledger-csrf" if self.secure else "teamledger-csrf"

    def csrf_token(self, request: Request) -> str:
        token = request.cookies.get(self.csrf, "")
        return token if CSRF_PATTERN.fullmatch(token) else secrets.token_urlsafe(32)

    def set_csrf(self, response: Response, token: str) -> None:
        response.set_cookie(
            self.csrf, token, secure=self.secure, httponly=True, samesite="lax", path="/"
        )

    def set_access(self, response: Response, token: str, max_age: int) -> None:
        response.set_cookie(
            self.access, token, max_age=max_age, secure=self.secure, httponly=True,
            samesite="lax", path="/"
        )

    def clear(self, response: Response) -> None:
        for name in (self.access, self.csrf):
            response.delete_cookie(
                name, path="/", secure=self.secure, httponly=True, samesite="lax"
            )

    def validate_csrf(self, request: Request, submitted: str) -> None:
        cookie = request.cookies.get(self.csrf, "")
        if (
            not CSRF_PATTERN.fullmatch(cookie)
            or not CSRF_PATTERN.fullmatch(submitted)
            or not hmac.compare_digest(cookie, submitted)
        ):
            raise HTTPException(status_code=403, detail="Invalid form token")


async def read_form(
    request: Request, fields: set[str], optional: set[str] | None = None,
    *, max_bytes: int = MAX_FORM_BYTES,
) -> dict[str, str]:
    """Accept bounded, unambiguous URL-encoded HTML forms only."""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/x-www-form-urlencoded":
        raise HTTPException(status_code=415, detail="Unsupported form encoding")
    allowed = fields | (optional or set())
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail="Form too large")
        body.extend(chunk)
    try:
        parsed = parse_qs(
            body.decode("utf-8"), keep_blank_values=True, strict_parsing=True,
            max_num_fields=len(allowed), errors="strict"
        )
    except (UnicodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid form") from None
    if (not fields <= parsed.keys() <= allowed
            or any(len(values) != 1 for values in parsed.values())):
        raise HTTPException(status_code=400, detail="Invalid form")
    return {name: values[0] for name, values in parsed.items()}
