"""Entrypoint of the central server version (Docker).

Commands:
  serve          start the web server (default)
  set-password   set the office access password
  admin ...      run an administrative command of ``app.cli``
                 (for example ``admin init-db --confirm INITIALIZE``)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Mapping, Sequence

from app import create_app
from app.config import (
    ConfigError,
    DEFAULT_ARCHIVE_DATABASE_NAME,
    DEFAULT_WORKING_DATABASE_NAME,
    Settings,
)
from app.runtime import StartupError, validate_startup_settings
from app.server_mode import ServerOptions, read_or_create_secret_key
from app.services.admin_auth import AdminPasswordError, hash_password


ACCESS_PASSWORD_FILE_NAME = "access_password.hash"
SECRET_KEY_FILE_NAME = "secret_key"
MIN_ACCESS_PASSWORD_LENGTH = 8


class ServerConfigError(RuntimeError):
    """The container environment is incomplete."""


def _flag(values: Mapping[str, str], name: str) -> bool:
    return values.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _int(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ServerConfigError(f"{name} должен быть целым числом.") from exc
    if value <= 0:
        raise ServerConfigError(f"{name} должен быть положительным.")
    return value


@dataclass(frozen=True, slots=True)
class ServerEnvironment:
    data_directory: Path
    config_directory: Path
    working_database_name: str
    archive_database_name: str
    host: str
    port: int
    threads: int
    secure_cookies: bool
    trust_proxy: bool

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "ServerEnvironment":
        return cls(
            data_directory=Path(values.get("SAFE_CELLS_DATA_DIR", "/data")),
            config_directory=Path(values.get("SAFE_CELLS_CONFIG_DIR", "/config")),
            working_database_name=values.get(
                "SAFE_CELLS_WORKING_DB", DEFAULT_WORKING_DATABASE_NAME
            ),
            archive_database_name=values.get(
                "SAFE_CELLS_ARCHIVE_DB", DEFAULT_ARCHIVE_DATABASE_NAME
            ),
            host=values.get("SAFE_CELLS_HOST", "0.0.0.0"),
            port=_int(values, "SAFE_CELLS_PORT", 8080),
            threads=_int(values, "SAFE_CELLS_THREADS", 8),
            secure_cookies=_flag(values, "SAFE_CELLS_SECURE_COOKIES"),
            trust_proxy=_flag(values, "SAFE_CELLS_TRUST_PROXY"),
        )

    @property
    def password_file(self) -> Path:
        return self.config_directory / ACCESS_PASSWORD_FILE_NAME

    @property
    def secret_key_file(self) -> Path:
        return self.config_directory / SECRET_KEY_FILE_NAME

    def settings(self) -> Settings:
        return Settings(
            database_directory=self.data_directory,
            working_database_name=self.working_database_name,
            archive_database_name=self.archive_database_name,
        )

    def config_mapping(self) -> dict[str, str]:
        return {
            "database_directory": str(self.data_directory),
            "working_database_name": self.working_database_name,
            "archive_database_name": self.archive_database_name,
        }


def read_access_password_hash(path: Path) -> str:
    if not path.is_file():
        raise ServerConfigError(
            "Пароль входа не задан. Выполните: docker compose run --rm safe-cells set-password"
        )
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ServerConfigError("Файл пароля входа пуст. Задайте пароль заново.")
    return value


def write_access_password_hash(path: Path, password: str) -> None:
    if len(password) < MIN_ACCESS_PASSWORD_LENGTH:
        raise AdminPasswordError(
            f"Пароль должен содержать не меньше {MIN_ACCESS_PASSWORD_LENGTH} символов."
        )
    encoded = hash_password(password)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(encoded + "\n", encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(path)


def build_server_app(environment: ServerEnvironment):
    try:
        settings = environment.settings()
    except ConfigError as exc:
        raise StartupError(str(exc)) from exc
    validate_startup_settings(settings)
    options = ServerOptions(
        access_password_hash=read_access_password_hash(environment.password_file),
        secret_key=read_or_create_secret_key(environment.secret_key_file),
        secure_cookies=environment.secure_cookies,
    )
    app = create_app(settings, server_options=options)
    if environment.trust_proxy:
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    return app


def serve(environment: ServerEnvironment) -> int:
    from waitress import serve as waitress_serve

    app = build_server_app(environment)
    coordinator = app.extensions["safe_cells_instance_coordinator"]
    print(
        f"Сейфовые ячейки: серверная версия слушает {environment.host}:{environment.port}",
        flush=True,
    )
    try:
        waitress_serve(
            app,
            host=environment.host,
            port=environment.port,
            threads=environment.threads,
            ident="safe-cells",
        )
    finally:
        coordinator.close()
    return 0


def set_password(environment: ServerEnvironment, *, password: str | None = None) -> int:
    if password is None:
        password = getpass.getpass("Новый пароль входа: ")
        confirmation = getpass.getpass("Повторите пароль: ")
        if password != confirmation:
            print("Пароли не совпадают. Ничего не изменено.", file=sys.stderr)
            return 2
    try:
        write_access_password_hash(environment.password_file, password)
    except AdminPasswordError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("Пароль входа сохранён. Перезапустите контейнер: docker compose restart")
    return 0


def run_admin_command(environment: ServerEnvironment, arguments: Sequence[str]) -> int:
    from app.cli import main as cli_main

    if not arguments:
        print("Укажите административную команду, например: admin init-db --confirm INITIALIZE", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as directory:
        config_path = Path(directory) / "config.json"
        config_path.write_text(
            json.dumps(environment.config_mapping(), ensure_ascii=False),
            encoding="utf-8",
        )
        return cli_main([*arguments, "--config", str(config_path)])


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сейфовые ячейки — серверная версия")
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=("serve", "set-password", "admin"),
    )
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        environment = ServerEnvironment.from_mapping(os.environ if env is None else env)
        if args.command == "set-password":
            return set_password(environment)
        if args.command == "admin":
            return run_admin_command(environment, args.arguments)
        return serve(environment)
    except (ServerConfigError, StartupError) as exc:
        print(f"Сейфовые ячейки не запущены: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
