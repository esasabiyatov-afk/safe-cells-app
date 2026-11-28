"""Server mode: one shared process, separate state for each browser.

The portable EXE keeps one employee, one ABS session and one admin session per
local process. On a central server many employees share one process, so this
module keeps that state per browser. There is no extra login: as in the EXE,
the employee only picks their name, and only the administrator has a password.

A browser is recognised by a signed cookie that lives until the browser is
closed, which matches closing the EXE.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hmac import compare_digest
from pathlib import Path
import secrets
from threading import Lock
from time import monotonic
from typing import Any, Callable

from flask import (
    Blueprint,
    Flask,
    current_app,
    g,
    has_request_context,
    jsonify,
    redirect,
    request,
    session,
)

from app.services.abs_integration import AbsSessionManager
from app.services.admin_auth import AdminAccessManager
from app.services.document_downloads import DocumentDownloadStore
from app.services.employee import EmployeeSelectionManager


# Memory protection only: browsers that were closed leave stale entries, and
# the least recently used ones are dropped first.
MAX_SERVER_SESSIONS = 200
RELOAD_REQUIRED_HEADER = "X-Safe-Cells-Reload-Required"
RELOAD_REQUIRED_MESSAGE = "Программа на сервере была перезапущена. Страница обновится."

# Extension keys whose value must be different for every browser.
SESSION_SCOPED_EXTENSIONS = {
    "safe_cells_employee_selection": "employee_selection",
    "safe_cells_admin_access": "admin_access",
    "safe_cells_abs_session": "abs_session",
    "safe_cells_document_downloads": "document_downloads",
    "safe_cells_private_token": "private_token",
}

STATELESS_ENDPOINTS = {"static", "system.health"}


@dataclass(frozen=True, slots=True)
class ServerOptions:
    """Server-only settings supplied by the container entrypoint."""

    secret_key: str
    secure_cookies: bool = False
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
    """In-memory state per browser; a server restart starts everyone afresh."""

    def __init__(
        self,
        *,
        max_sessions: int = MAX_SERVER_SESSIONS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if max_sessions <= 0:
            raise ValueError("Число сеансов должно быть положительным.")
        self._max_sessions = max_sessions
        self._clock = clock
        self._sessions: dict[str, ServerSessionState] = {}
        self._lock = Lock()

    def create(self) -> tuple[str, ServerSessionState]:
        with self._lock:
            while len(self._sessions) >= self._max_sessions:
                oldest = min(self._sessions, key=lambda key: self._sessions[key].last_seen)
                self._sessions.pop(oldest).close()
            session_id = secrets.token_urlsafe(32)
            state = ServerSessionState(last_seen=self._clock())
            self._sessions[session_id] = state
            return session_id, state

    def get(self, session_id: object) -> ServerSessionState | None:
        if not isinstance(session_id, str) or not session_id:
            return None
        with self._lock:
            state = self._sessions.get(session_id)
            if state is not None:
                state.last_seen = self._clock()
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


class SessionScopedExtensions(dict):
    """Returns the current browser's own managers for session-scoped keys.

    Existing routes read ``current_app.extensions[...]``; this keeps them
    unchanged while giving every browser separate state.
    """

    def _scoped(self, key: Any) -> tuple[bool, Any]:
        attribute = SESSION_SCOPED_EXTENSIONS.get(key)
        if attribute is None or not has_request_context():
            return False, None
        state = g.get("safe_cells_server_session")
        if state is None:
            raise RuntimeError("Состояние браузера не открыто.")
        return True, getattr(state, attribute)

    def __getitem__(self, key: Any) -> Any:
        scoped, value = self._scoped(key)
        return value if scoped else super().__getitem__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        scoped, value = self._scoped(key)
        return value if scoped else super().get(key, default)


server_session_blueprint = Blueprint("server_session", __name__)


def _store() -> ServerSessionStore:
    return current_app.extensions["safe_cells_server_sessions"]


@server_session_blueprint.post("/logout")
def logout():
    """«Выйти»: forget this browser's employee, ABS and admin state."""

    state: ServerSessionState = g.safe_cells_server_session
    supplied = request.form.get("token", "")
    if not supplied or not compare_digest(supplied, state.private_token):
        return jsonify({"message": "Выход не подтверждён."}), 403
    _store().discard(session.get("sid"))
    session.clear()
    return redirect("/", code=303)


def install_server_mode(app: Flask, options: ServerOptions) -> None:
    """Switch an application created by ``create_app`` into server mode."""

    if len(options.secret_key) < 32:
        raise ValueError("Секретный ключ сервера слишком короткий.")

    app.secret_key = options.secret_key
    app.config.update(
        SESSION_COOKIE_NAME="safe_cells_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=options.secure_cookies,
        SERVER_MODE=True,
    )
    scoped = SessionScopedExtensions(app.extensions)
    app.extensions = scoped
    scoped["safe_cells_server_options"] = options
    scoped["safe_cells_server_sessions"] = ServerSessionStore(
        max_sessions=options.max_sessions
    )
    app.register_blueprint(server_session_blueprint)

    def attach_browser_state():
        if request.endpoint in STATELESS_ENDPOINTS:
            return None
        state = _store().get(session.get("sid"))
        if state is None:
            if request.path.startswith("/api/"):
                # The page holds a token of a state that no longer exists
                # (server restart). Ask the page to reload instead of failing.
                session.clear()
                response = jsonify({"message": RELOAD_REQUIRED_MESSAGE})
                response.status_code = 409
                response.headers[RELOAD_REQUIRED_HEADER] = "1"
                return response
            session_id, state = _store().create()
            session.clear()
            session["sid"] = session_id
        g.safe_cells_server_session = state
        return None

    # Must run before every other hook, including instance registration.
    app.before_request_funcs.setdefault(None, []).insert(0, attach_browser_state)

    @app.context_processor
    def server_mode_context():
        state = g.get("safe_cells_server_session")
        return {
            "server_mode": True,
            "server_logout_token": None if state is None else state.private_token,
        }


def read_or_create_secret_key(path: Path) -> str:
    """Keep the cookie key between restarts."""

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
