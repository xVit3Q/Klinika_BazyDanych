from typing import Any
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

db = SQLAlchemy()

EXPECTED_ERD_TABLES = [
    "users",
    "patients",
    "therapists",
    "specializations",
    "therapist_specializations",
    "schedule",
    "reservations",
    "payments",
]


def init_database() -> None:
    """Importuje wszystkie modele ERD i tworzy brakujące tabele w bazie MySQL."""
    from app.database import models  # noqa: F401

    db.create_all()


def check_database_connection() -> dict[str, Any]:
    """
    Sprawdza połączenie z serwerem MySQL, wersję silnika oraz listę utworzonych tabel.
    Zwraca słownik diagnostyczny wykorzystywany przez warstwę webową.
    """
    try:
        version_row = db.session.execute(text("SELECT VERSION()")).scalar()
        inspector = inspect(db.engine)
        existing_tables = inspector.get_table_names()

        tables_status = []
        for table_name in EXPECTED_ERD_TABLES:
            exists = table_name in existing_tables
            row_count = None
            if exists:
                row_count = db.session.execute(
                    text(f"SELECT COUNT(*) FROM `{table_name}`")
                ).scalar()
            tables_status.append(
                {
                    "name": table_name,
                    "exists": exists,
                    "row_count": row_count,
                }
            )

        all_tables_ready = all(item["exists"] for item in tables_status)

        return {
            "connected": True,
            "mysql_version": version_row,
            "all_tables_ready": all_tables_ready,
            "tables": tables_status,
            "error": None,
        }
    except SQLAlchemyError as exc:
        db.session.rollback()
        return {
            "connected": False,
            "mysql_version": None,
            "all_tables_ready": False,
            "tables": [
                {"name": name, "exists": False, "row_count": None}
                for name in EXPECTED_ERD_TABLES
            ],
            "error": str(exc.orig) if getattr(exc, "orig", None) else str(exc),
        }