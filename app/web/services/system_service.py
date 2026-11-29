from typing import Any
from flask import current_app
from app.database import check_database_connection


def get_system_diagnostics() -> dict[str, Any]:
    """
    Pobiera informacje o konfiguracji połączenia oraz stanie bazy MySQL
    do wyświetlenia na stronie startowej.
    """
    db_status = check_database_connection()
    return {
        "db_host": current_app.config.get("DB_HOST"),
        "db_port": current_app.config.get("DB_PORT"),
        "db_name": current_app.config.get("DB_NAME"),
        "db_user": current_app.config.get("DB_USER"),
        "db_status": db_status,
    }