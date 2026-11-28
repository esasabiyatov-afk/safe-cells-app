"""Server version: login gate and separate state for every browser."""

from __future__ import annotations

from pathlib import Path
import re
from uuid import uuid4

import pytest

from app import create_app
from app.db.connections import open_write
from app.server import (
    ServerConfigError,
    ServerEnvironment,
    build_server_app,
    main as server_main,
    read_access_password_hash,
    write_access_password_hash,
)
from app.server_mode import (
    LOGIN_REQUIRED_HEADER,
    LoginThrottle,
    ServerOptions,
    ServerSessionStore,
    _safe_next,
)
from app.services.admin_auth import AdminPasswordError, hash_password
from app.services.employee import (
    EMPLOYEES_CONFIG_KEY,
    EmployeeRecord,
    encode_employee_config,
)
from app.runtime import StartupError


PASSWORD = "office-test-password"
TOKEN_PATTERN = re.compile(r'data-private-token="([^"]+)"')


@pytest.fixture(scope="module")
def password_hash() -> str:
    return hash_password(PASSWORD)


@pytest.fixture
def server_app(settings, initialized_databases, password_hash):
    options = ServerOptions(
        access_password_hash=password_hash,
        secret_key="test-secret-key-" + "x" * 40,
    )
    return create_app(settings, server_options=options)


def _login(client, password: str = PASSWORD, next_path: str = "/"):
    return client.post("/login", data={"password": password, "next": next_path})


def _token(client) -> str:
    page = client.get("/")
    assert page.status_code == 200
    match = TOKEN_PATTERN.search(page.get_data(as_text=True))
    assert match is not None
    return match.group(1)


def _store_employees(settings, employees: list[EmployeeRecord]) -> None:
    with open_write(settings) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE config SET value = ? WHERE key = ?",
            (encode_employee_config(employees), EMPLOYEES_CONFIG_KEY),
        )
        connection.commit()


def test_pages_and_api_require_login_but_health_is_public(server_app):
    client = server_app.test_client()

    page = client.get("/")
    assert page.status_code == 302
    assert "/login" in page.headers["Location"]

    api = client.get("/api/employee")
    assert api.status_code == 401
    assert api.headers[LOGIN_REQUIRED_HEADER] == "1"

    assert client.get("/health").status_code == 200
    assert client.get("/login").status_code == 200
    assert client.get("/static/js/server.js").status_code == 200


def test_wrong_password_is_rejected_and_repeated_guessing_is_blocked(server_app):
    client = server_app.test_client()
    for _ in range(5):
        assert _login(client, "wrong-password").status_code == 401
    blocked = _login(client)
    assert blocked.status_code == 429
    assert client.get("/api/employee").status_code == 401


def test_correct_password_opens_interface_with_session_cookie(server_app):
    client = server_app.test_client()
    response = _login(client, next_path="/journal")
    assert response.status_code == 303
    assert response.headers["Location"] == "/journal"
    cookie = client.get_cookie("safe_cells_session")
    assert cookie is not None and cookie.http_only and cookie.same_site == "Strict"

    page = client.get("/")
    body = page.get_data(as_text=True)
    assert 'data-server-mode="true"' in body
    assert "server.js" in body
    assert client.get("/api/employee").status_code == 200


def test_each_browser_has_its_own_employee_and_token(settings, server_app):
    first = EmployeeRecord(str(uuid4()), "Тестов Иван", True)
    second = EmployeeRecord(str(uuid4()), "Примерова Анна", True)
    _store_employees(settings, [first, second])

    first_client = server_app.test_client()
    second_client = server_app.test_client()
    _login(first_client)
    _login(second_client)
    first_token = _token(first_client)
    second_token = _token(second_client)
    assert first_token != second_token

    # Another browser's token is useless.
    assert first_client.post(
        "/api/employee/select",
        headers={"X-Safe-Cells-Token": second_token},
        json={"employee_id": first.employee_id},
    ).status_code == 403

    assert first_client.post(
        "/api/employee/select",
        headers={"X-Safe-Cells-Token": first_token},
        json={"employee_id": first.employee_id},
    ).status_code == 200
    assert second_client.post(
        "/api/employee/select",
        headers={"X-Safe-Cells-Token": second_token},
        json={"employee_id": second.employee_id},
    ).status_code == 200

    assert first_client.get("/api/employee").get_json()["selected_employee_name"] == "Тестов Иван"
    assert second_client.get("/api/employee").get_json()["selected_employee_name"] == "Примерова Анна"

    third_client = server_app.test_client()
    _login(third_client)
    assert third_client.get("/api/employee").get_json()["selection_required"] is True


def test_logout_requires_own_token_and_ends_only_that_session(server_app):
    first_client = server_app.test_client()
    second_client = server_app.test_client()
    _login(first_client)
    _login(second_client)
    first_token = _token(first_client)

    assert first_client.post("/logout", data={"token": "forged"}).status_code == 403
    assert first_client.post("/logout", data={"token": first_token}).status_code == 303
    assert first_client.get("/api/employee").status_code == 401
    assert second_client.get("/api/employee").status_code == 200


def test_login_rotates_session_identifier(server_app):
    client = server_app.test_client()
    _login(client)
    old_token = _token(client)
    _login(client)
    assert _token(client) != old_token
    assert len(server_app.extensions["safe_cells_server_sessions"]) == 1


@pytest.mark.parametrize(
    "value, expected",
    [
        ("/journal", "/journal"),
        ("/?filter=1", "/?filter=1"),
        ("//evil.example", "/"),
        ("https://evil.example/", "/"),
        ("/\\evil", "/"),
        (None, "/"),
    ],
)
def test_post_login_target_stays_on_this_site(value, expected):
    assert _safe_next(value) == expected


def test_portable_mode_has_no_login_gate(settings, initialized_databases):
    app = create_app(settings)
    client = app.test_client()
    assert client.get("/").status_code == 200
    assert "server.js" not in client.get("/").get_data(as_text=True)
    assert client.get("/login").status_code == 404


def test_session_store_expires_idle_sessions_and_limits_count():
    now = [0.0]
    store = ServerSessionStore(idle_timeout_seconds=10, max_sessions=2, clock=lambda: now[0])
    first = store.create()
    now[0] = 5
    second = store.create()
    now[0] = 6
    third = store.create()  # evicts the oldest
    assert store.get(first) is None
    assert store.get(second) is not None
    now[0] = 30
    assert store.get(third) is None
    assert store.get("") is None and store.get(None) is None


def test_login_throttle_forgets_old_failures():
    now = [0.0]
    throttle = LoginThrottle(limit=2, window_seconds=10, clock=lambda: now[0])
    throttle.record_failure("a")
    throttle.record_failure("a")
    assert throttle.blocked("a") and not throttle.blocked("b")
    now[0] = 11
    assert not throttle.blocked("a")


def _environment(tmp_path: Path, data_directory: Path) -> ServerEnvironment:
    return ServerEnvironment.from_mapping(
        {
            "SAFE_CELLS_DATA_DIR": str(data_directory),
            "SAFE_CELLS_CONFIG_DIR": str(tmp_path / "config"),
        }
    )


def test_password_file_is_hashed_and_short_passwords_are_refused(tmp_path: Path):
    path = tmp_path / "config" / "access_password.hash"
    with pytest.raises(AdminPasswordError):
        write_access_password_hash(path, "short")
    assert not path.exists()
    write_access_password_hash(path, PASSWORD)
    stored = read_access_password_hash(path)
    assert PASSWORD not in stored and stored.startswith("scrypt")


def test_server_refuses_to_start_without_password(tmp_path, settings, initialized_databases):
    (settings.database_directory / "templates").mkdir()
    environment = _environment(tmp_path, settings.database_directory)
    with pytest.raises(ServerConfigError, match="set-password"):
        build_server_app(environment)


def test_server_refuses_missing_data_folder_without_creating_it(tmp_path: Path):
    missing = tmp_path / "missing"
    environment = _environment(tmp_path, missing)
    write_access_password_hash(environment.password_file, PASSWORD)
    with pytest.raises(StartupError):
        build_server_app(environment)
    assert not missing.exists()


def test_server_app_builds_from_environment_and_keeps_secret_key(
    tmp_path, settings, initialized_databases
):
    (settings.database_directory / "templates").mkdir()
    environment = _environment(tmp_path, settings.database_directory)
    write_access_password_hash(environment.password_file, PASSWORD)

    app = build_server_app(environment)
    key = environment.secret_key_file.read_text(encoding="utf-8").strip()
    assert app.secret_key == key
    assert build_server_app(environment).secret_key == key

    client = app.test_client()
    assert client.get("/").status_code == 302
    assert _login(client).status_code == 303
    assert client.get("/").status_code == 200


def test_admin_command_forwards_to_cli_with_generated_config(tmp_path: Path, capsys):
    data_directory = tmp_path / "data"
    data_directory.mkdir()
    env = {
        "SAFE_CELLS_DATA_DIR": str(data_directory),
        "SAFE_CELLS_CONFIG_DIR": str(tmp_path / "config"),
    }
    assert server_main(["admin", "init-db", "--confirm", "INITIALIZE"], env=env) == 0
    assert (data_directory / "vault_cells.sqlite3").is_file()
    assert (data_directory / "vault_archive.sqlite3").is_file()
