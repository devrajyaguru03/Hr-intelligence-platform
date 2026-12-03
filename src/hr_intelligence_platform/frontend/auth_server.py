"""Single-process OIDC broker: browser cookies contain only random handles."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
import logging
import math
import os
from secrets import token_urlsafe
from threading import Lock
from time import time
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from authlib.integrations.starlette_client import OAuth
from authlib.common.errors import AuthlibBaseError
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
import httpx
import httpx2 as oidc_httpx
from joserfc.errors import JoseError
from pydantic import BaseModel, ConfigDict, Field

from .api_client import validate_base_url
from .auth_contract import SESSION_COOKIE, PENDING_COOKIE, cookie_name
from hr_intelligence_platform.backend.adapters.identity import (
    PostgresIdentityStore, validate_identity_database_transport,
)
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole, PostgresConnector
from hr_intelligence_platform.backend.application.ports import SecurityAudit
from hr_intelligence_platform.backend.domain.identity import SecurityEvent

@dataclass(frozen=True)
class LoginSettings:
    """Operator-supplied exact endpoints and secrets, validated before startup."""

    public_url: str
    frontend_url: str
    issuer: str
    authorize_url: str
    token_url: str
    jwks_url: str
    client_id: str
    client_secret: str = field(repr=False)
    service_secret: str = field(repr=False)
    scope: str = "openid"
    audience: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "public_url", validate_base_url(self.public_url))
        object.__setattr__(self, "frontend_url", validate_base_url(self.frontend_url))
        front, auth = urlsplit(self.frontend_url), urlsplit(self.public_url)
        if front.hostname != auth.hostname or front.scheme != auth.scheme:
            raise ValueError("Login and frontend must share a hostname and transport.")
        for value in (self.issuer, self.authorize_url, self.token_url, self.jwks_url):
            url = httpx.URL(value)
            if (url.scheme != "https" or not url.host or url.username or url.password
                    or url.query or url.fragment or url.port not in {None, 443}):
                raise ValueError("Configure exact HTTPS OIDC endpoints.")
        if (not 32 <= len(self.service_secret) <= 128 or not self.service_secret.isascii()
                or any(c.isspace() or ord(c) < 32 for c in self.service_secret)
                or not self.client_id or not self.client_secret
                or "openid" not in self.scope.split()):
            raise ValueError("Configure OIDC client credentials, scope and a strong service secret.")

    @classmethod
    def from_environment(cls) -> "LoginSettings":
        """Load process configuration without dotenv or exposing missing/invalid values."""
        names = {"public_url": "HR_LOGIN_PUBLIC_URL", "frontend_url": "HR_FRONTEND_URL",
                 "issuer": "HR_OIDC_ISSUER", "authorize_url": "HR_LOGIN_AUTHORIZE_URL",
                 "token_url": "HR_LOGIN_TOKEN_URL", "jwks_url": "HR_OIDC_JWKS_URL",
                 "client_id": "HR_LOGIN_CLIENT_ID", "client_secret": "HR_LOGIN_CLIENT_SECRET",
                 "service_secret": "HR_LOGIN_SERVICE_SECRET"}
        try:
            values = {key: os.environ[name] for key, name in names.items()}
            return cls(**values, scope=os.environ.get("HR_LOGIN_SCOPE", "openid"),
                       audience=os.environ.get("HR_LOGIN_AUDIENCE", ""))
        except (KeyError, ValueError, httpx.InvalidURL):
            raise ValueError("Login service configuration is missing or invalid.") from None


class Vault:
    """Bounded, locked, expiring server memory; stores only hashes of cookie handles."""

    def __init__(self, clock: Callable[[], float] = time, capacity: int = 1024) -> None:
        """Create an isolated bounded store using an injectable expiry clock."""
        self._clock, self._capacity = clock, capacity
        self._items: dict[str, tuple[float, dict]] = {}
        self._lock = Lock()

    def put(self, value: dict, expires: float) -> str:
        """Store a record until expiry; raise ValueError if full or already expired."""
        with self._lock:
            now = self._clock()
            self._items = {key: item for key, item in self._items.items() if item[0] > now}
            if not math.isfinite(expires) or expires <= now or len(self._items) >= self._capacity:
                raise ValueError("Session unavailable")
            handle = token_urlsafe(32)
            self._items[sha256(handle.encode()).hexdigest()] = (expires, value)
            return handle

    def get(self, handle: str, *, consume: bool = False) -> dict | None:
        """Read or atomically consume a handle; expired/unknown handles return None."""
        if not 32 <= len(handle) <= 128:
            return None
        key = sha256(handle.encode()).hexdigest()
        with self._lock:
            record = self._items.pop(key, None) if consume else self._items.get(key)
            if record is None:
                return None
            if record[0] <= self._clock():
                self._items.pop(key, None)
                return None
            return record[1].copy()

    def clear(self) -> None:
        """Erase all credentials and pending login records on service shutdown."""
        with self._lock:
            self._items.clear()


class LoginProvider(Protocol):
    """The two Authlib capabilities needed by the broker."""

    async def authorize_redirect(self, request: Request, redirect_uri: str,
                                 **kwargs: str) -> RedirectResponse:
        """Save state/nonce/PKCE in request.session and redirect to the provider."""
        ...

    async def authorize_access_token(self, request: Request, *, leeway: int) -> dict[str, Any]:
        """Validate the callback and ID token or raise a provider/protocol error."""
        ...


class SessionHandle(BaseModel):
    """Bounded opaque handle accepted only on authenticated internal operations."""

    model_config = ConfigDict(extra="forbid")
    handle: Annotated[str, Field(min_length=32, max_length=128, repr=False)]


async def _bounded_response(response: oidc_httpx.Response) -> None:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > 262144:
            await response.aclose()
            raise ValueError("Provider response too large")
        body.extend(chunk)
    response._content = bytes(body)


def create_login_app(settings: LoginSettings | None = None, *,
                     oauth_client: LoginProvider | None = None,
                     audit: SecurityAudit | None = None,
                     clock: Callable[[], float] = time) -> FastAPI:
    """Compose an OIDC service; injected provider/clock enable offline contract tests.

    Authlib verifies ID-token signature, issuer, audience, expiry and nonce.
    API access-token authorization remains with the existing FastAPI backend.
    """
    from ..backend.adapters.auth_mode import auth_mode
    if settings is None and auth_mode(os.environ) == "employee":
        from .employee_auth import create_employee_app
        return create_employee_app()
    settings = settings or LoginSettings.from_environment()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        connector = None
        try:
            if audit is not None:
                app.state.audit = audit
            else:
                validate_identity_database_transport(os.environ)
                connector = PostgresConnector(DatabaseRole.APPLICATION)
                await run_in_threadpool(connector.pool.open, wait=True, timeout=5)
                app.state.audit = PostgresIdentityStore(connector)
            yield
        finally:
            sessions.clear()
            pending.clear()
            if connector is not None:
                await run_in_threadpool(connector.pool.close)
            if hasattr(app.state, "audit"):
                del app.state.audit

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  telemetry={"tracing": False, "metrics": False, "logs": False,
                             "operation_spans": False, "auto_configure": False})
    sessions, pending = Vault(clock), Vault(clock)
    app.state.sessions = sessions
    # Authlib debug messages include PKCE secrets. Do not allow raw framework logs.
    logging.getLogger("authlib").setLevel(logging.WARNING)
    oauth = OAuth()
    client = oauth_client or oauth.register("company", client_id=settings.client_id,
        client_secret=settings.client_secret, authorize_url=settings.authorize_url,
        access_token_url=settings.token_url, issuer=settings.issuer, jwks_uri=settings.jwks_url,
        id_token_signing_alg_values_supported=["RS256"],
        client_kwargs={"scope": settings.scope, "code_challenge_method": "S256",
                       "timeout": 5, "trust_env": False, "follow_redirects": False,
                       "event_hooks": {"response": [_bounded_response]}})
    secure = settings.public_url.startswith("https://")
    session_cookie = cookie_name(SESSION_COOKIE, settings.public_url)
    pending_cookie = cookie_name(PENDING_COOKIE, settings.public_url)

    async def record(request: Request, action: str,
                     outcome: Literal["allowed", "denied", "failed"],
                     actor_handle: str | None = None) -> None:
        # Existing DB constraints enforce append-only writes and allowlisted fields.
        handle = actor_handle or request.cookies.get(session_cookie)
        event = SecurityEvent(correlation_id=request.state.correlation_id,
            actor_ref=sha256(handle.encode()).hexdigest() if handle else None,
            action="authorization" if action == "session_access" else "authentication",
            outcome=outcome)
        await run_in_threadpool(app.state.audit.append, event)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"message": "Invalid request"}, status_code=422,
                            headers={"Cache-Control": "no-store"})

    @app.middleware("http")
    async def safe_boundary(request: Request,
                            call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.correlation_id = uuid4()
        correlation_id = str(request.state.correlation_id)

        def failure(status: int, message: str) -> JSONResponse:
            request.scope["query_string"] = b""
            return JSONResponse({"message": message, "correlation_id": correlation_id}, status_code=status,
                headers={"X-Correlation-ID": correlation_id, "Cache-Control": "no-store",
                         "Referrer-Policy": "no-referrer"})

        # Bound callback query and internal JSON before provider or validation work.
        if len(request.scope.get("query_string", b"")) > 16384:
            return failure(400, "Invalid request")
        if request.url.path.startswith("/internal/"):
            supplied = request.headers.get("authorization", "")
            if len(supplied) > 256 or not compare_digest(
                    supplied.encode(), ("Bearer " + settings.service_secret).encode()):
                try:
                    await record(request, "session_access", "denied")
                except Exception:
                    return failure(503, "Sign-in unavailable")
                return failure(403, "Access denied")
            body = bytearray()
            async for part in request.stream():
                if len(body) + len(part) > 1024:
                    return failure(413, "Invalid request")
                body.extend(part)
            request._body = bytes(body)
        try:
            response = await call_next(request)
        except Exception:
            # Error strings can contain OAuth codes or provider credentials.
            response = JSONResponse({"message": "Sign-in unavailable",
                                     "correlation_id": correlation_id}, status_code=503)
        # ASGI servers log the scope on response start. Remove callback codes/state.
        request.scope["query_string"] = b""
        response.headers["X-Correlation-ID"] = correlation_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/login")
    async def login(request: Request) -> Response:
        """Start PKCE login; retain OAuth state and nonce exclusively in server memory."""
        request.scope["session"] = {}
        sessions.get(request.cookies.get(session_cookie, ""), consume=True)
        try:
            async with asyncio.timeout(10):
                kwargs = {"audience": settings.audience} if settings.audience else {}
                response = await client.authorize_redirect(
                    request, settings.public_url.rstrip("/") + "/callback", **kwargs)
            handle = pending.put(dict(request.session), clock() + 600)
        except (AuthlibBaseError, JoseError, oidc_httpx.HTTPError, ValueError, TimeoutError):
            await record(request, "login", "failed")
            return JSONResponse({"message": "Sign-in unavailable"}, status_code=503)
        response.set_cookie(pending_cookie, handle, max_age=600, httponly=True,
                            secure=secure, samesite="lax", path="/")
        return response

    @app.get("/callback")
    async def callback(request: Request) -> Response:
        """Consume one login attempt and issue an opaque, expiring session cookie."""
        attempt = pending.get(request.cookies.get(pending_cookie, ""), consume=True)
        if attempt is None:
            await record(request, "login", "denied")
            return JSONResponse({"message": "Sign-in expired. Start again."}, status_code=401)
        request.scope["session"] = attempt
        try:
            async with asyncio.timeout(15):
                token = await client.authorize_access_token(request, leeway=0)
            identity = token.get("userinfo", {})
            access = token.get("access_token")
            if (not isinstance(access, str) or not access.isascii() or not 1 <= len(access) <= 16384
                    or any(c.isspace() or ord(c) < 32 for c in access)
                    or not identity.get("sub") or identity.get("iss") != settings.issuer):
                raise ValueError("Invalid provider response")
            expires = min(float(identity["exp"]), float(token["expires_at"]), clock() + 3600)
            handle = sessions.put({"token": access}, expires)
        except (AuthlibBaseError, JoseError, oidc_httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError):
            await record(request, "login", "denied")
            return JSONResponse({"message": "Sign-in failed. Start again."}, status_code=401)
        # Reauthentication invalidates the old browser session immediately.
        sessions.get(request.cookies.get(session_cookie, ""), consume=True)
        await record(request, "login", "allowed")
        response = RedirectResponse(settings.frontend_url, status_code=303)
        response.delete_cookie(pending_cookie, path="/", secure=secure, httponly=True, samesite="lax")
        response.set_cookie(session_cookie, handle, max_age=max(1, int(expires - clock())),
                            httponly=True, secure=secure, samesite="lax", path="/")
        return response

    @app.post("/internal/session")
    async def session(body: SessionHandle, request: Request) -> JSONResponse:
        """Return an access token only to the separately authenticated frontend server."""
        item = sessions.get(body.handle)
        await record(request, "session_access", "allowed" if item else "denied", body.handle)
        if item is None:
            return JSONResponse({"message": "Session expired"}, status_code=401)
        return JSONResponse(item)

    @app.post("/internal/logout")
    async def logout(body: SessionHandle, request: Request) -> dict[str, bool]:
        """Revoke server credentials immediately without sending them to the browser."""
        sessions.get(body.handle, consume=True)
        await record(request, "logout", "allowed", body.handle)
        return {"ok": True}

    return app
