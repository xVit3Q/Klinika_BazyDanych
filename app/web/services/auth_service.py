from flask import current_app
from sqlalchemy.exc import IntegrityError

from app.database import db
from app.database.models import Patient, User
from app.database.repositories import UserRepository


def ensure_admin_account() -> None:
    """
    Tworzy stałe konto administratora w tabeli users na podstawie konfiguracji,
    jeśli jeszcze nie istnieje, lub aktualizuje jego hasło po zmianie w config.py/.env.
    """
    admin_login = current_app.config.get("ADMIN_LOGIN", "admin").strip().lower()
    admin_password = current_app.config.get("ADMIN_PASSWORD", "1234")

    user_repo = UserRepository()
    admin_user = user_repo.get_by_email(admin_login)

    if admin_user is None:
        admin_user = User(
            email=admin_login,
            first_name="Administrator",
            last_name="Systemu",
            is_active=True,
        )
        admin_user.set_password(admin_password)
        db.session.add(admin_user)
        db.session.commit()
    elif not admin_user.check_password(admin_password):
        admin_user.set_password(admin_password)
        db.session.commit()


def register_patient(
    email: str,
    first_name: str,
    last_name: str,
    password: str,
) -> tuple[bool, str]:
    """
    Rejestruje nowego pacjenta: tworzy rekord w tabeli users oraz powiązany profil w tabeli patients.
    Zwraca krotkę (sukces: bool, komunikat: str).
    """
    normalized_email = email.strip().lower()
    admin_login = current_app.config.get("ADMIN_LOGIN", "admin").strip().lower()

    if normalized_email == admin_login:
        return False, "Ten login jest zarezerwowany dla administratora."

    user_repo = UserRepository()
    if user_repo.get_by_email(normalized_email) is not None:
        return False, "Konto o podanym adresie e-mail już istnieje w bazie."

    try:
        new_user = User(
            email=normalized_email,
            first_name=first_name.strip(),
            last_name=last_name.strip(),
            is_active=True,
        )
        new_user.set_password(password)
        db.session.add(new_user)
        db.session.flush()

        new_patient = Patient(
            user_id=new_user.user_id,
            is_active=True,
        )
        db.session.add(new_patient)
        from app.web.services.payment_service import initialize_patient_wallet
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return False, "Konto o podanym adresie e-mail już istnieje w bazie."

    return True, "Konto pacjenta zostało utworzone. Możesz się teraz zalogować."