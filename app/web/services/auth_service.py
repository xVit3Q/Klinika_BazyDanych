from datetime import date, datetime
from decimal import Decimal

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from app.database import db
from app.database.models import Patient, User, WalletTransaction
from app.database.repositories import UserRepository


def register_patient(
    email: str,
    first_name: str,
    last_name: str,
    password: str,
    birth_date: date | None = None,
    phone_number: str | None = None,
) -> tuple[bool, str]:
    """Tworzy nowe konto użytkownika oraz powiązany profil pacjenta."""
    normalized_email = email.strip().lower()
    admin_login = current_app.config.get("ADMIN_LOGIN", "admin").strip().lower()

    if normalized_email == admin_login:
        return False, "Ten adres jest zarezerwowany dla administratora systemu."

    user_repo = UserRepository()
    if user_repo.get_by_email(normalized_email) is not None:
        return False, "Konto z takim adresem e-mail już istnieje."

    cleaned_phone = (phone_number or "").strip() or None
    now = datetime.now()
    initial_bonus = Decimal("1000.00")

    try:
        user = User(
            email=normalized_email,
            first_name=first_name.strip(),
            last_name=last_name.strip(),
            is_active=True,
            created_at=now,
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()

        patient = Patient(
            user_id=user.user_id,
            balance=initial_bonus,
            birth_date=birth_date,
            phone_number=cleaned_phone,
            is_active=True,
            created_at=now,
        )
        db.session.add(patient)
        db.session.flush()

        db.session.add(
            WalletTransaction(
                patient_id=patient.patient_id,
                therapist_id=None,
                reservation_id=None,
                payment_id=None,
                transaction_type="INITIAL_BONUS",
                amount=initial_bonus,
                balance_before=Decimal("0.00"),
                balance_after=initial_bonus,
                description="Początkowe środki powitalne na koncie pacjenta",
                created_at=now,
            )
        )

        db.session.commit()
        return True, "Konto zostało utworzone. Możesz się teraz zalogować."
    except SQLAlchemyError:
        db.session.rollback()
        raise