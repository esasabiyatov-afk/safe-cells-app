"""Server version: no extra login, separate state for every browser."""

from __future__ import annotations

from pathlib import Path
import re
from uuid import uuid4

import pytest

from app import create_app
from app.db.connections import open_write
from app.runtime import StartupError
from app.server import ServerEnvironment, build_server_app, main as server_main
from app.server_mode import RELOAD_REQUIRED_HEADER, ServerOptions, ServerSessionStore
from app.services.employee import (
    EMPLOYEES_CONFIG_KEY,
    EmployeeRecord,
    encode_employee_config,
)


TOKEN_PATTERN = re.compile(r'data-private-token="([^"]+)"')
SECRET = "test-secret-key-" + "x" * 40


@pytest.fixture
def server_app(settings, initialized_databases):
    return create_app(settings, server_options=ServerOptions(secret_key=SECRET))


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


def _select(client, token: str, employee_id: str):
    return client.post(
        "/api/employee/select",
        headers={"X-Safe-Cells-Token": token},
        json={"employee_id": employee_id},
    )


def test_interface_opens_without_any_password(server_app):
    client = server_app.test_client()
    page = client.get("/")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert 'data-server-mode="true"' in body
    assert "server.js" in body
    cookie = client.get_cookie("safe_cells_session")
    assert cookie is not None and cookie.http_only and cookie.same_site == "Strict"
    # Lives until the browser is closed, like closing the EXE.
    assert cookie.expires is None
    assert client.get("/api/employee").get_json()["selection_required"] is True
    assert client.get("/login").status_code == 404


def test_each_browser_has_its_own_employee_and_token(settings, server_app):
    first = EmployeeRecord(str(uuid4()), "Тестов Иван", True)
    second = EmployeeRecord(str(uuid4()), "Примерова Анна", True)
    _store_employees(settings, [first, second])

    first_client = server_app.test_client()
    second_client = server_app.test_client()
    first_token = _token(first_client)
    second_token = _token(second_client)
    assert first_token != second_token

    # Another browser's token is useless.
    assert _select(first_client, second_token, first.employee_id).status_code == 403

    assert _select(first_client, first_token, first.employee_id).status_code == 200
    assert _select(second_client, second_token, second.employee_id).status_code == 200
    assert first_client.get("/api/employee").get_json()["selected_employee_name"] == "Тестов Иван"
    assert second_client.get("/api/employee").get_json()["selected_employee_name"] == "Примерова Анна"

    third_client = server_app.test_client()
    _token(third_client)
    assert third_client.get("/api/employee").get_json()["selection_required"] is True


def test_logout_requires_own_token_and_resets_only_that_browser(settings, server_app):
    employee = EmployeeRecord(str(uuid4()), "Тестов Иван", True)
    _store_employees(settings, [employee])
    first_client = server_app.test_client()
    second_client = server_app.test_client()
    first_token = _token(first_client)
    second_token = _token(second_client)
    _select(first_client, first_token, employee.employee_id)
    _select(second_client, second_token, employee.employee_id)

    assert first_client.post("/logout", data={"token": "forged"}).status_code == 403
    response = first_client.post("/logout", data={"token": first_token})
    assert response.status_code == 303 and response.headers["Location"] == "/"

    _token(first_client)
    assert first_client.get("/api/employee").get_json()["selection_required"] is True
    assert second_client.get("/api/employee").get_json()["selected_employee_name"] == "Тестов Иван"


def test_unknown_browser_state_on_api_asks_page_to_reload(settings, initialized_databases):
    # Simulates a server restart: the cookie is valid but the state is gone.
    first_app = create_app(settings, server_options=ServerOptions(secret_key=SECRET))
    client = first_app.test_client()
    _token(client)
    cookie_value = client.get_cookie("safe_cells_session").value

    restarted = create_app(settings, server_options=ServerOptions(secret_key=SECRET))
    restarted_client = restarted.test_client()
    restarted_client.set_cookie("safe_cells_session", cookie_value)

    response = restarted_client.get("/api/employee")
    assert response.status_code == 409
    assert response.headers[RELOAD_REQUIRED_HEADER] == "1"
    assert restarted_client.get("/").status_code == 200
    assert restarted_client.get("/api/employee").status_code == 200


def test_health_and_static_do_not_create_browser_state(server_app):
    client = server_app.test_client()
    assert client.get("/health").status_code == 200
    assert client.get("/static/js/server.js").status_code == 200
    assert len(server_app.extensions["safe_cells_server_sessions"]) == 0


def test_portable_mode_is_unchanged(settings, initialized_databases):
    app = create_app(settings)
    client = app.test_client()
    body = client.get("/").get_data(as_text=True)
    assert "server.js" not in body
    assert 'data-server-mode="false"' in body
    assert client.post("/logout").status_code == 404


def test_session_store_drops_least_recently_used_when_full():
    now = [0.0]
    store = ServerSessionStore(max_sessions=2, clock=lambda: now[0])
    first, _ = store.create()
    now[0] = 5
    second, _ = store.create()
    now[0] = 6
    assert store.get(first) is not None  # first is now the most recent
    now[0] = 7
    store.create()
    assert store.get(second) is None
    assert store.get(first) is not None
    assert store.get("") is None and store.get(None) is None


def _environment(tmp_path: Path, data_directory: Path) -> ServerEnvironment:
    return ServerEnvironment.from_mapping(
        {
            "SAFE_CELLS_DATA_DIR": str(data_directory),
            "SAFE_CELLS_CONFIG_DIR": str(tmp_path / "config"),
        }
    )


def test_server_refuses_missing_data_folder_without_creating_it(tmp_path: Path):
    missing = tmp_path / "missing"
    with pytest.raises(StartupError):
        build_server_app(_environment(tmp_path, missing))
    assert not missing.exists()


def test_server_app_builds_from_environment_and_keeps_secret_key(
    tmp_path, settings, initialized_databases
):
    (settings.database_directory / "templates").mkdir()
    environment = _environment(tmp_path, settings.database_directory)

    app = build_server_app(environment)
    key = environment.secret_key_file.read_text(encoding="utf-8").strip()
    assert app.secret_key == key
    assert build_server_app(environment).secret_key == key
    assert app.test_client().get("/").status_code == 200


def test_admin_command_forwards_to_cli_with_generated_config(tmp_path: Path):
    data_directory = tmp_path / "data"
    data_directory.mkdir()
    env = {
        "SAFE_CELLS_DATA_DIR": str(data_directory),
        "SAFE_CELLS_CONFIG_DIR": str(tmp_path / "config"),
    }
    assert server_main(["admin", "init-db", "--confirm", "INITIALIZE"], env=env) == 0
    assert (data_directory / "vault_cells.sqlite3").is_file()
    assert (data_directory / "vault_archive.sqlite3").is_file()
