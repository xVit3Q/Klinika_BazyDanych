import os
from urllib.parse import quote_plus

from dotenv import load_dotenv

load_dotenv()


def _build_database_uri() -> str:
    """Buduje bezpieczny URI połączenia z MySQL/MariaDB na podstawie pliku .env."""
    explicit_uri = (
        os.getenv("SQLALCHEMY_DATABASE_URI") or os.getenv("DATABASE_URL") or ""
    ).strip()
    if explicit_uri:
        return explicit_uri

    db_host = os.getenv("DB_HOST", "127.0.0.1").strip()
    db_port = os.getenv("DB_PORT", "3306").strip()
    db_name = os.getenv("DB_NAME", "klinika_db").strip()
    db_user = quote_plus(os.getenv("DB_USER", "root").strip())
    db_password = quote_plus(os.getenv("DB_PASSWORD", ""))

    return (
        f"mysql+pymysql://{db_user}:{db_password}"
        f"@{db_host}:{db_port}/{db_name}?charset=utf8mb4"
    )


class Config:
    """Główna klasa konfiguracyjna aplikacji i połączenia z MySQL."""

    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-key-do-zmiany")

    # Dane konta administratora ładowane z .env
    ADMIN_LOGIN = os.getenv("ADMIN_LOGIN", "admin")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "1234")

    # Parametry połączenia z bazą danych (widoczne również w panelu administratora)
    DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
    DB_PORT = os.getenv("DB_PORT", "3306")
    DB_NAME = os.getenv("DB_NAME", "klinika_db")
    DB_USER = os.getenv("DB_USER", "root")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")

    SQLALCHEMY_DATABASE_URI = _build_database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
    }
    MAX_CONTENT_LENGTH = 20 * 1024 * 1024