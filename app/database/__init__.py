from datetime import datetime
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
    "days_off",
]

TABLES_WITH_SOFT_DELETE = {
    "users",
    "patients",
    "therapists",
    "specializations",
    "therapist_specializations",
    "schedule",
    "reservations",
    "payments",
    "wallet_transactions",
}


def init_database() -> None:
    """Importuje wszystkie modele ERD, tworzy/aktualizuje tabele w MySQL i zasila kalendarz świąt."""
    from app.database import models  # noqa: F401
    from app.web.services.holiday_service import sync_polish_holidays_to_db

    db.create_all()
    _ensure_therapist_contact_columns()
    sync_polish_holidays_to_db()


def check_database_connection() -> dict[str, Any]:
    """
    Wymusza świeży odczyt z MySQL (bez cache sesji) i zwraca dokładne liczby
    aktywnych oraz wszystkich rekordów w tabelach bazy danych.
    """
    try:
        db.session.expire_all()
        db.session.commit()

        version_row = db.session.execute(text("SELECT VERSION()")).scalar()
        inspector = inspect(db.engine)
        existing_tables = inspector.get_table_names()

        tables_to_check = list(EXPECTED_ERD_TABLES)
        if "wallet_transactions" in existing_tables and "wallet_transactions" not in tables_to_check:
            tables_to_check.append("wallet_transactions")

        tables_status = []
        for table_name in tables_to_check:
            exists = table_name in existing_tables
            row_count = None
            active_count = None

            if exists:
                row_count = int(
                    db.session.execute(text(f"SELECT COUNT(*) FROM `{table_name}`")).scalar() or 0
                )
                columns = {col["name"] for col in inspector.get_columns(table_name)}
                if "is_active" in columns:
                    if table_name == "reservations":
                        active_count = int(
                            db.session.execute(
                                text(
                                    "SELECT COUNT(*) FROM `reservations` "
                                    "WHERE is_active = 1 AND status = 'CONFIRMED'"
                                )
                            ).scalar()
                            or 0
                        )
                    else:
                        active_count = int(
                            db.session.execute(
                                text(f"SELECT COUNT(*) FROM `{table_name}` WHERE is_active = 1")
                            ).scalar()
                            or 0
                        )
                else:
                    active_count = row_count

            tables_status.append(
                {
                    "name": table_name,
                    "exists": exists,
                    "row_count": row_count,
                    "active_count": active_count,
                }
            )

        all_tables_ready = all(
            item["exists"] for item in tables_status if item["name"] in EXPECTED_ERD_TABLES
        )

        return {
            "connected": True,
            "mysql_version": version_row,
            "all_tables_ready": all_tables_ready,
            "tables": tables_status,
            "checked_at": datetime.now().strftime("%H:%M:%S"),
            "error": None,
        }
    except SQLAlchemyError as exc:
        db.session.rollback()
        return {
            "connected": False,
            "mysql_version": None,
            "all_tables_ready": False,
            "tables": [
                {"name": name, "exists": False, "row_count": None, "active_count": None}
                for name in EXPECTED_ERD_TABLES
            ],
            "checked_at": datetime.now().strftime("%H:%M:%S"),
            "error": str(exc.orig) if getattr(exc, "orig", None) else str(exc),
        }
def _ensure_therapist_contact_columns() -> None:
    """Dodaje kolumny phone_number i contact_email do tabeli therapists, jeśli jeszcze ich nie ma."""
    inspector = inspect(db.engine)
    if not inspector.has_table("therapists"):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("therapists")}
    with db.engine.begin() as conn:
        if "phone_number" not in existing_cols:
            conn.execute(text("ALTER TABLE therapists ADD COLUMN phone_number VARCHAR(20) NULL"))
        if "contact_email" not in existing_cols:
            conn.execute(text("ALTER TABLE therapists ADD COLUMN contact_email VARCHAR(255) NULL"))
    