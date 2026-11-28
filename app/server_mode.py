"""Server mode: one shared process, separate state for each logged-in browser.

The portable EXE keeps one employee, one ABS session and one admin session per
local process. On a central server many employees share one process, so this
module keeps that state per browser session and protects the whole interface
with an office access password.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from hmac import compare_digest
from pathlib import Path
import secrets
from threading import Lock
from time import monotonic
from typing import Any, Callable
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    Flask,
    current_app,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.services.abs_integration import AbsSessionManager
from app.services.admin_auth import AdminAccessManager, verify_password
from app.services.document_downloads import DocumentDownloadStore
from app.services.employee import EmployeeSelectionManager


SESSION_IDLE_TIMEOUT_SECONDS = 12 * 60 * 60
MAX_SERVER_SESSIONS = 200
LOGIN_FAILURE_LIMIT = 5
LOGIN_FAILURE_WINDOW_SECONDS = 5 * 60
LOGIN_REQUIRED_HEADER = "X-Safe-Cells-Login-Required"
LOGIN_REQUIRED_MESSAGE = "Сеанс завершён. Войдите снова."
WRONG_PASSWORD_MESSAGE = "Неверный пароль."
TOO_MANY_ATTEMPTS_MESSAGE = (
    "Слишком много неудачных попыток. Подождите несколько минут и попробуйте снова."
)

# Extension keys whose value must be different for every logged-in browser.
SESSION_SCOPED_EXTENSIONS = {
    "safe_cells_employee_selection": "employee_selection",
    "safe_cells_admin_access": "admin_access",
    "safe_cells_abs_session": "abs_session",
    "safe_cells_document_downloads": "document_downloads",
    "safe_cells_private_token": "private_token",
}

PUBLIC_ENDPOINTS = {
    "server_auth.login_form",
    "server_auth.login_submit",
    "static",
    "system.health",
}


@dataclass(frozen=True, slots=True)
class ServerOptions:
    """Server-only settings supplied by the container entrypoint."""

    access_password_hash: str
    secret_key: str
    secure_cookies: bool = False
    idle_timeout_seconds: int = SESSION_IDLE_TIMEOUT_SECONDS
    max_sessions: int = MAX_SERVER_SESSIONS


@dataclass(slots=True)
class ServerSessionState:
    employee_selection: EmployeeSelectionManager = field(
        default_factory=EmployeeSelectionManager
    )
    admin_access: AdminAccessManager = field(default_factory=AdminAccessManager)
    abs_session: AbsSessionManager = field(default_factory=AbsSessionManager)
    document_downloads: DocumentDownloadStore = field(
        default_factory=DocumentDownloadStore
    )
    private_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    last_seen: float = 0.0

    def close(self) -> None:
        self.abs_session.clear()
        self.admin_access.revoke_all()
        self.employee_selection.clear()


class ServerSessionStore:
    """In-memory sessions; a server restart simply asks everyone to log in."""

    def __init__(
        self,
        *,
        idle_timeout_seconds: int = SESSION_IDLE_TIMEOUT_SECONDS,
        max_sessions: int = MAX_SERVER_SESSIONS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if idle_timeout_seconds <= 0 or max_sessions <= 0:
            raise ValueError("Параметры сеансов должны быть положительными.")
        self._idle_timeout = idle_timeout_seconds
        self._max_sessions = max_sessions
        self._clock = clock
        self._sessions: dict[str, ServerSessionState] = {}
        self._lock = Lock()

    def _purge_expired(self, now: float) -> None:
        expired = [
            session_id
            for session_id, state in self._sessions.items()
            if now - state.last_seen > self._idle_timeout
        ]
        for session_id in expired:
            self._sessions.pop(session_id).close()

    def create(self) -> str:
        with self._lock:
            now = self._clock()
            self._purge_expired(now)
            while len(self._sessions) >= self._max_sessions:
                oldest = min(self._sessions, key=lambda key: self._sessions[key].last_seen)
                self._sessions.pop(oldest).close()
            session_id = secrets.token_urlsafe(32)
            self._sessions[session_id] = ServerSessionState(last_seen=now)
            return session_id

    def get(self, session_id: object) -> ServerSessionState | None:
        if not isinstance(session_id, str) or not session_id:
            return None
        with self._lock:
            now = self._clock()
            self._purge_expired(now)
            state = self._sessions.get(session_id)
            if state is not None:
                state.last_seen = now
            return state

    def discard(self, session_id: object) -> None:
        if not isinstance(session_id, str):
            return
        with self._lock:
            state = self._sessions.pop(session_id, None)
        if state is not None:
            state.close()

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


class LoginThrottle:
    """Blocks password guessing from one address after repeated failures."""

    def __init__(
        self,
        *,
        limit: int = LOGIN_FAILURE_LIMIT,
        window_seconds: int = LOGIN_FAILURE_WINDOW_SECONDS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = Lock()

    def _recent(self, address: str, now: float) -> deque[float]:
        failures = self._failures.setdefault(address, deque())
        while failures and now - failures[0] > self._window:
            failures.popleft()
        return failures

    def blocked(self, address: str) -> bool:
        with self._lock:
            now = self._clock()
            blocked = len(self._recent(address, now)) >= self._limit
            if not self._failures.get(address):
                self._failures.pop(address, None)
            return blocked

    def record_failure(self, address: str) -> None:
        with self._lock:
            now = self._clock()
            self._recent(address, now).append(now)

    def reset(self, address: str) -> None:
        with self._lock:
            self._failures.pop(address, None)


class SessionScopedExtensions(dict):
    """Returns the current browser's own managers for session-scoped keys.

    Existing routes read ``current_app.extensions[...]``; this keeps them
    unchanged while giving every logged-in employee separate state.
    """

    def _scoped(self, key: Any) -> tuple[bool, Any]:
        attribute = SESSION_SCOPED_EXTENSIONS.get(key)
        if attribute is None or not has_request_context():
            return False, None
        state = g.get("safe_cells_server_session")
        if state is None:
            raise RuntimeError("Серверный сеанс не открыт.")
        return True, getattr(state, attribute)

    def __getitem__(self, key: Any) -> Any:
        scoped, value = self._scoped(key)
        return value if scoped else super().__getitem__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        scoped, value = self._scoped(key)
        return value if scoped else super().get(key, default)


def _client_address() -> str:
    return request.remote_addr or "unknown"


def _safe_next(value: object) -> str:
    """Allow only local paths as the post-login target."""

    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return "/"
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or "\\" in value:
        return "/"
    return value


server_auth_blueprint = Blueprint("server_auth", __name__)


def _store() -> ServerSessionStore:
    return current_app.extensions["safe_cells_server_sessions"]


def _options() -> ServerOptions:
    return current_app.extensions["safe_cells_server_options"]


@server_auth_blueprint.get("/login")
def login_form():
    return render_template(
        "login.html", error=None, next_path=_safe_next(request.args.get("next"))
    )


@server_auth_blueprint.post("/login")
def login_submit():
    throttle: LoginThrottle = current_app.extensions["safe_cells_login_throttle"]
    address = _client_address()
    next_path = _safe_next(request.form.get("next"))
    if throttle.blocked(address):
        return render_template(
            "login.html", error=TOO_MANY_ATTEMPTS_MESSAGE, next_path=next_path
        ), 429
    password = request.form.get("password", "")
    if not verify_password(password, _options().access_password_hash):
        throttle.record_failure(address)
        return render_template(
            "login.html", error=WRONG_PASSWORD_MESSAGE, next_path=next_path
        ), 401
    throttle.reset(address)
    # A new identifier on every login prevents reuse of an old cookie.
    _store().discard(session.get("sid"))
    session.clear()
    session["sid"] = _store().create()
    session.permanent = True
    return redirect(next_path, code=303)


@server_auth_blueprint.post("/logout")
def logout():
    state: ServerSessionState = g.safe_cells_server_session
    supplied = request.form.get("token", "")
    if not supplied or not compare_digest(supplied, state.private_token):
        return jsonify({"message": "Выход не подтверждён."}), 403
    _store().discard(session.get("sid"))
    session.clear()
    return redirect(url_for("server_auth.login_form"), code=303)


def _login_required_response():
    if request.path.startswith("/api/"):
        response = jsonify({"message": LOGIN_REQUIRED_MESSAGE})
        response.status_code = 401
        response.headers[LOGIN_REQUIRED_HEADER] = "1"
        return response
    target = request.full_path if request.query_string else request.path
    return redirect(url_for("server_auth.login_form", next=_safe_next(target)))


def install_server_mode(app: Flask, options: ServerOptions) -> None:
    """Switch an application created by ``create_app`` into server mode."""

    if not options.access_password_hash:
        raise ValueError("Не задан пароль входа в серверную версию.")
    if len(options.secret_key) < 32:
        raise ValueError("Секретный ключ сервера слишком короткий.")

    app.secret_key = options.secret_key
    app.config.update(
        SESSION_COOKIE_NAME="safe_cells_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=options.secure_cookies,
        PERMANENT_SESSION_LIFETIME=options.idle_timeout_seconds,
        SERVER_MODE=True,
    )
    scoped = SessionScopedExtensions(app.extensions)
    app.extensions = scoped
    scoped["safe_cells_server_options"] = options
    scoped["safe_cells_server_sessions"] = ServerSessionStore(
        idle_timeout_seconds=options.idle_timeout_seconds,
        max_sessions=options.max_sessions,
    )
    scoped["safe_cells_login_throttle"] = LoginThrottle()
    app.register_blueprint(server_auth_blueprint)

    def require_login():
        if request.endpoint in PUBLIC_ENDPOINTS:
            return None
        state = _store().get(session.get("sid"))
        if state is None:
            session.clear()
            return _login_required_response()
        g.safe_cells_server_session = state
        return None

    # Must run before every other hook, including instance registration.
    app.before_request_funcs.setdefault(None, []).insert(0, require_login)

    @app.context_processor
    def server_mode_context():
        state = g.get("safe_cells_server_session")
        return {
            "server_mode": True,
            "server_logout_token": None if state is None else state.private_token,
        }


def read_or_create_secret_key(path: Path) -> str:
    """Keep the cookie key between restarts so employees stay logged in."""

    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if len(value) >= 32:
            return value
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(48)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(value + "\n", encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(path)
    return value
