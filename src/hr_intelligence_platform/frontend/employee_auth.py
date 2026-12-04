"""Employee sign-in broker with CSRF checks, bounded attempts and private sessions."""

from collections.abc import AsyncIterator, Awaitable, Callable
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hmac import compare_digest
import logging
import os
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from .api_client import validate_base_url
from .auth_contract import SESSION_COOKIE, PENDING_COOKIE, cookie_name
from .auth_server import Vault
from ..backend.adapters.employees import PostgresEmployees
from ..backend.adapters.identity import PostgresIdentityStore
from ..backend.adapters.passwords import ArgonPasswords
from ..backend.adapters.postgres import DatabaseRole, PostgresConnector
from ..backend.application.auth import AuthenticationService
from ..backend.application.employee_login import EmployeeLogin
from ..backend.domain.employees import EmployeeCredentials
from ..backend.domain.signup import Signup
from ..backend.domain.errors import AuthenticationRequired, PermissionDenied


def _log_unavailable(correlation_id: str, operation: str, stage: str) -> bool:
    """Log fixed operation metadata only; return False if diagnostics cannot be written."""
    try:
        logging.getLogger(__name__).warning("employee_auth_unavailable", extra={
            "correlation_id": correlation_id, "operation": operation, "stage": stage,
        })
    except Exception:
        return False
    return True


@dataclass(frozen=True)
class EmployeeSettings:
    """Exact operator-controlled origins and internal service credential."""

    public_url: str
    frontend_url: str
    service_secret: str = field(repr=False)

    def __post_init__(self) -> None:
        public, front = validate_base_url(self.public_url), validate_base_url(self.frontend_url)
        a, b = urlsplit(public), urlsplit(front)
        if a.hostname != b.hostname or a.scheme != b.scheme:
            raise ValueError("Login and frontend must share a hostname and transport")
        secret = self.service_secret
        if not 32 <= len(secret) <= 128 or not secret.isascii() or any(
                c.isspace() or ord(c) < 32 for c in secret):
            raise ValueError("Configure a strong internal service secret")
        object.__setattr__(self, "public_url", public)
        object.__setattr__(self, "frontend_url", front)

    @classmethod
    def from_environment(cls) -> "EmployeeSettings":
        """Validate process configuration; errors never contain secret values."""
        try:
            return cls(os.environ["HR_LOGIN_PUBLIC_URL"], os.environ["HR_FRONTEND_URL"],
                       os.environ["HR_LOGIN_SERVICE_SECRET"])
        except (KeyError, ValueError):
            raise ValueError("Employee login configuration is missing or invalid") from None


def create_employee_app(settings: EmployeeSettings | None = None, *,
                        login_service: EmployeeLogin | None = None,
                        authentication: AuthenticationService | None = None,
                        clock: Callable[[], float] = time) -> FastAPI:
    """Create the single-replica employee broker; injected services support offline tests."""
    settings = settings or EmployeeSettings.from_environment()
    signup_setting = os.environ.get("HR_SELF_SERVICE_ENABLED", "0")
    if signup_setting not in {"0", "1"}:
        raise ValueError("HR_SELF_SERVICE_ENABLED must be 0 or 1")
    signup_enabled = signup_setting == "1"
    sessions, pending = Vault(clock), Vault(clock)
    # Mutated only on the ASGI event loop, before awaiting password verification.
    attempts: dict[str, tuple[int, float]] = {}
    global_attempts = [0, 0.0]
    password_slots = asyncio.Semaphore(2)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        connector = None
        try:
            if login_service is not None and authentication is not None:
                app.state.login, app.state.authentication = login_service, authentication
            else:
                connector = PostgresConnector(DatabaseRole.APPLICATION)
                await run_in_threadpool(connector.pool.open, wait=True, timeout=5)
                accounts, audit = PostgresEmployees(connector), PostgresIdentityStore(connector)
                app.state.login = EmployeeLogin(accounts, ArgonPasswords(), audit)
                app.state.authentication = AuthenticationService(accounts, audit, audit)
            yield
        finally:
            sessions.clear()
            pending.clear()
            attempts.clear()
            if connector is not None:
                await run_in_threadpool(connector.pool.close)
            for name in ("login", "authentication"):
                if hasattr(app.state, name):
                    delattr(app.state, name)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
        telemetry={"tracing": False, "metrics": False, "logs": False,
                   "operation_spans": False, "auto_configure": False})
    secure = settings.public_url.startswith("https://")
    session_cookie = cookie_name(SESSION_COOKIE, settings.public_url)
    csrf_cookie = cookie_name(PENDING_COOKIE, settings.public_url)

    def failure(status: int, message: str) -> JSONResponse:
        return JSONResponse({"message": message}, status_code=status)

    @app.middleware("http")
    async def boundary(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.correlation_id = uuid4()
        request.state.auth_stage = "request_validation"
        operation = {"/login": "login", "/signup": "signup",
                     "/internal/session": "session", "/internal/logout": "logout"}.get(
                         request.url.path, "other")
        try:
            if request.url.query:
                response = failure(400, "Invalid request")
            elif request.url.path.startswith("/internal/") and not compare_digest(
                    request.headers.get("authorization", "").encode()[:1024],
                    ("Bearer " + settings.service_secret).encode()):
                # Reuse authentication auditing without accepting any caller identity.
                try:
                    await run_in_threadpool(app.state.authentication.authenticate,
                                            None, request.state.correlation_id)
                except AuthenticationRequired:
                    pass
                response = failure(403, "Access denied")
            else:
                body = bytearray()
                async for part in request.stream():
                    if len(body) + len(part) > 4096:
                        response = failure(413, "Invalid request")
                        break
                    body.extend(part)
                else:
                    request._body = bytes(body)
                    response = await call_next(request)
            if response.status_code >= 400:
                request.state.auth_stage = "failure_audit"
                await run_in_threadpool(app.state.login.record, request.state.correlation_id, allowed=False)
        except Exception:
            # Credentials and request bodies must never reach framework diagnostics.
            _log_unavailable(str(request.state.correlation_id), operation, request.state.auth_stage)
            response = failure(503, "Sign-in unavailable")
        if request.url.path in {"/login", "/signup"} and response.status_code >= 400:
            signing_up = request.url.path == "/signup"
            title = "Unable to create account" if signing_up else "Unable to sign in"
            retry_path = "/signup" if signing_up else "/login"
            retry_label = "Start account creation again" if signing_up else "Start sign-in again"
            messages = {401: "Email, employee ID or password is incorrect.",
                403: "Your form expired or its origin could not be verified. Please start again.",
                404: "Account creation is unavailable.",
                413: "The submitted form is too large.",
                415: "The submitted form format is unsupported.",
                422: ("Check all profile fields and use a password of 15–128 characters."
                      if signing_up else "Check your email or employee ID and password."),
                429: "Too many attempts. Please try again later."}
            unavailable = ("Account creation is unavailable. Please try again."
                           if signing_up else "Sign-in is unavailable. Please try again.")
            message = messages.get(response.status_code, unavailable)
            response = HTMLResponse('<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>{title}</title><h1>{title}</h1><p>{message}</p>'
                f'<p>Reference: {request.state.correlation_id}</p>'
                f'<a href="{retry_path}">{retry_label}</a></html>',
                status_code=response.status_code)
        request.scope["query_string"] = b""
        # no-referrer also turns a browser form POST's Origin into "null".
        # Preserve same-origin POSTs while withholding cross-origin referrers.
        response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "same-origin",
            "X-Correlation-ID": str(request.state.correlation_id),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"})
        return response

    @app.get("/login")
    async def login_form() -> Response:
        """Render a browser password form with a single-use server-side CSRF challenge."""
        challenge = pending.put({}, clock() + 600)
        response = HTMLResponse('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Company Intelligence sign in</title><style>'
            'body{font:16px system-ui;background:#f1f5f9;color:#0f172a;display:grid;'
            'place-items:center;min-height:95vh;margin:0}main{background:white;padding:2rem;'
            'border-radius:16px;box-shadow:0 8px 32px #0f172a18;width:min(360px,80vw)}'
            'h1{margin-top:0}p{line-height:1.5}label{display:block;font-weight:600}'
            'input:not([type=hidden]){box-sizing:border-box;display:block;width:100%;padding:.8rem;'
            'margin-top:.4rem;border:1px solid #94a3b8;border-radius:8px;font:inherit}'
            'button{width:100%;padding:.8rem;border:0;border-radius:8px;background:#1d4ed8;'
            'color:white;font:inherit;font-weight:600;cursor:pointer}'
            'input:focus,button:focus{outline:3px solid #93c5fd;outline-offset:2px}'
            '</style><main><h1>Company Intelligence</h1>'
            '<p>Sign in to your private workspace.</p>'
            '<form method="post" action="/login">'
            f'<input type="hidden" name="csrf" value="{challenge}">'
            '<p><label>Email or existing employee ID <input name="employee_id" required maxlength="254" '
            'autocomplete="username"></label></p>'
            '<p><label>Password <input name="password" type="password" required maxlength="128" '
            'autocomplete="current-password"></label></p><button>Sign in</button></form>'
            + ('<p><a href="/signup">Create account</a></p>' if signup_enabled else '')
            + '</main></html>')
        response.set_cookie(csrf_cookie, challenge, max_age=600, httponly=True,
                            secure=secure, samesite="strict", path="/")
        return response

    @app.post("/login")
    async def sign_in(request: Request) -> Response:
        """Verify form origin, challenge and bounded credentials before creating a session."""
        if request.headers.get("origin") != settings.public_url.rstrip("/"):
            return failure(403, "Start sign-in again")
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            return failure(415, "Invalid request")
        request.state.auth_stage = "login_form"
        form = await request.form(max_fields=3, max_files=0)
        if set(form) != {"employee_id", "password", "csrf"} or any(len(form.getlist(k)) != 1 for k in form):
            return failure(422, "Invalid request")
        csrf = request.cookies.get(csrf_cookie, "")
        if not compare_digest(csrf.encode(), str(form["csrf"]).encode()) or pending.get(csrf, consume=True) is None:
            return failure(403, "Start sign-in again")
        try:
            identifier = str(form["employee_id"]).strip()
            email = Signup.normalize_email(identifier) if "@" in identifier else None
            credentials = EmployeeCredentials(employee_id="EMAIL-LOGIN" if email else identifier,
                                               password=form["password"])
        except ValueError:
            return failure(401, "Employee ID or password is incorrect. Start sign-in again.")
        now = clock()
        expired = [key for key, (_, until) in attempts.items() if until <= now]
        for key in expired:
            del attempts[key]
        if global_attempts[1] <= now:
            global_attempts[:] = [0, now + 60]
        attempt_key = email or credentials.employee_id
        count, until = attempts.get(attempt_key, (0, now + 900))
        if count >= 5 or global_attempts[0] >= 20 or len(attempts) >= 4096:
            return failure(429, "Too many sign-in attempts. Try again later.")
        attempts[attempt_key] = (count + 1, until)
        global_attempts[0] += 1
        try:
            try:
                async with asyncio.timeout(0.1):
                    await password_slots.acquire()
            except TimeoutError:
                return failure(429, "Sign-in is busy. Try again shortly.")
            try:
                if email:
                    request.state.auth_stage = "email_authentication"
                    token = await run_in_threadpool(app.state.login.login_email, email,
                                                   credentials.password, request.state.correlation_id)
                else:
                    request.state.auth_stage = "employee_authentication"
                    token = await run_in_threadpool(app.state.login.login, credentials,
                                                   request.state.correlation_id)
            finally:
                password_slots.release()
        except AuthenticationRequired:
            return failure(401, "Employee ID or password is incorrect. Start sign-in again.")
        request.state.auth_stage = "session_creation"
        old = sessions.get(request.cookies.get(session_cookie, ""), consume=True)
        if old:
            await run_in_threadpool(app.state.login.logout, old["token"])
        try:
            handle = sessions.put({"token": token}, clock() + 3600)
        except ValueError:
            await run_in_threadpool(app.state.login.logout, token)
            return failure(503, "Sign-in unavailable")
        response = RedirectResponse(settings.frontend_url, status_code=303)
        response.set_cookie(session_cookie, handle, max_age=3600, httponly=True,
                            secure=secure, samesite="lax", path="/")
        response.delete_cookie(csrf_cookie, path="/", secure=secure, httponly=True, samesite="strict")
        return response

    @app.get("/signup")
    async def signup_form() -> Response:
        """Render self-service registration with an expiring one-use form challenge."""
        if not signup_enabled:
            return failure(404, "Not found")
        challenge = pending.put({"purpose": "signup"}, clock() + 600)
        response = HTMLResponse('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Create account</title><main><h1>Create your account</h1>'
            '<form method="post" action="/signup">'
            f'<input type="hidden" name="csrf" value="{challenge}">'
            '<p><label>Company <input name="company" required maxlength="120" autocomplete="organization"></label></p>'
            '<p><label>Your name <input name="name" required maxlength="120" autocomplete="name"></label></p>'
            '<p><label>Email <input name="email" type="email" required maxlength="254" autocomplete="email"></label></p>'
            '<p><label>Job role (optional) <input name="job_role" maxlength="120"></label></p>'
            '<p><label>Password (15–128 characters) <input name="password" type="password" '
            'required minlength="15" maxlength="128" autocomplete="new-password"></label></p>'
            '<button>Create account</button></form><p><a href="/login">Sign in</a></p></main></html>')
        response.set_cookie(csrf_cookie, challenge, max_age=600, httponly=True,
                            secure=secure, samesite="strict", path="/")
        return response

    @app.post("/signup")
    async def signup(request: Request) -> Response:
        """Bound signup work, validate CSRF and create a private workspace atomically."""
        if not signup_enabled:
            return failure(404, "Not found")
        if request.headers.get("origin") != settings.public_url.rstrip("/"):
            return failure(403, "Start again")
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            return failure(415, "Invalid request")
        request.state.auth_stage = "signup_form"
        form = await request.form(max_fields=6, max_files=0)
        fields = {"csrf", "email", "name", "company", "job_role", "password"}
        if set(form) != fields or any(len(form.getlist(k)) != 1 for k in form):
            return failure(422, "Invalid request")
        csrf = request.cookies.get(csrf_cookie, "")
        attempt = pending.get(csrf, consume=True)
        if (not compare_digest(csrf.encode(), str(form["csrf"]).encode())
                or attempt != {"purpose": "signup"}):
            return failure(403, "Start again")
        try:
            profile = Signup(**{key: form[key] for key in fields if key != "csrf"})
        except ValueError:
            return failure(422, "Check profile and password requirements")
        now = clock()
        if global_attempts[1] <= now:
            global_attempts[:] = [0, now + 60]
        if global_attempts[0] >= 20:
            return failure(429, "Try again later")
        global_attempts[0] += 1
        try:
            async with asyncio.timeout(0.1):
                await password_slots.acquire()
        except TimeoutError:
            return failure(429, "Try again later")
        try:
            request.state.auth_stage = "account_registration"
            await run_in_threadpool(app.state.login.signup, profile, request.state.correlation_id)
        except AuthenticationRequired:
            # Same response for existing emails avoids an account enumeration signal.
            await run_in_threadpool(app.state.login.record, request.state.correlation_id, allowed=False)
        finally:
            password_slots.release()
        response = HTMLResponse('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<title>Continue</title><h1>Continue to sign in</h1>'
            '<p>Use your email and password. If you already have an account, use its existing password.</p>'
            '<a href="/login">Sign in</a></html>')
        response.delete_cookie(csrf_cookie, path="/", secure=secure, httponly=True, samesite="strict")
        return response

    async def handle_body(request: Request) -> str:
        from .auth_server import SessionHandle
        return SessionHandle.model_validate_json(await request.body()).handle

    @app.post("/internal/session")
    async def session(request: Request) -> Response:
        """Resolve a browser handle only after fresh API-equivalent permission checks."""
        try:
            handle = await handle_body(request)
        except ValueError:
            return failure(422, "Invalid request")
        item = sessions.get(handle)
        try:
            await run_in_threadpool(app.state.authentication.authenticate,
                                    item["token"] if item else None, request.state.correlation_id)
        except (AuthenticationRequired, PermissionDenied):
            if item:
                await run_in_threadpool(app.state.login.logout, item["token"])
            sessions.get(handle, consume=True)
            return failure(401, "Session expired. Sign in again.")
        return JSONResponse(item)

    @app.post("/internal/logout")
    async def logout(request: Request) -> Response:
        """Revoke the API credential before discarding its browser-handle mapping."""
        try:
            handle = await handle_body(request)
        except ValueError:
            return failure(422, "Invalid request")
        item = sessions.get(handle)
        if item:
            await run_in_threadpool(app.state.login.logout, item["token"])
        sessions.get(handle, consume=True)
        await run_in_threadpool(app.state.login.record, request.state.correlation_id, allowed=True)
        return JSONResponse({"ok": True})

    return app
