import unicodedata
import uuid

from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.clinic_settings import SPECIALIZATIONS_TABLE, get_specialization_config
from app.database import db
from app.database.models import (
    Specialization,
    Therapist,
    TherapistSpecialization,
    User,
)


def _normalize_ascii(text: str) -> str:
    """Zamienia polskie znaki na ASCII na potrzeby generowania technicznego identyfikatora."""
    normalized = unicodedata.normalize("NFKD", text.strip().lower())
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(ch for ch in ascii_only if ch.isalnum())
    return cleaned or "terapeuta"


def ensure_initial_specializations() -> None:
    """
    Dodaje specjalizacje z tabeli SPECIALIZATIONS_TABLE wyłącznie wtedy, gdy
    tabela specializations w bazie jest jeszcze pusta.
    """
    count = db.session.scalar(db.select(func.count(Specialization.specialization_id)))
    if count == 0:
        for item in SPECIALIZATIONS_TABLE:
            db.session.add(
                Specialization(
                    name=item["name"],
                    description=item["description"],
                    is_active=True,
                )
            )
        db.session.commit()


def get_active_specializations() -> list[Specialization]:
    """Zwraca listę wszystkich aktywnych specjalizacji z tabeli specializations."""
    stmt = (
        db.select(Specialization)
        .where(Specialization.is_active.is_(True))
        .order_by(Specialization.name.asc())
    )
    return list(db.session.scalars(stmt).all())


def get_active_therapists() -> list[Therapist]:
    """Zwraca listę aktywnych terapeutów wraz z danymi użytkownika i specjalizacjami."""
    stmt = (
        db.select(Therapist)
        .where(Therapist.is_active.is_(True))
        .options(
            joinedload(Therapist.user),
            joinedload(Therapist.therapist_specializations).joinedload(
                TherapistSpecialization.specialization
            ),
        )
        .order_by(Therapist.therapist_id.asc())
    )
    return list(db.session.scalars(stmt).unique().all())


def get_therapist_by_id(therapist_id: int) -> Therapist | None:
    """Pobiera pojedynczego aktywnego terapeutę wraz z powiązaniami."""
    stmt = (
        db.select(Therapist)
        .where(
            Therapist.therapist_id == therapist_id,
            Therapist.is_active.is_(True),
        )
        .options(
            joinedload(Therapist.user),
            joinedload(Therapist.therapist_specializations).joinedload(
                TherapistSpecialization.specialization
            ),
        )
    )
    return db.session.scalars(stmt).unique().first()


def _sync_therapist_specializations(therapist: Therapist, specialization_ids: list[int]) -> None:
    """Aktualizuje przypisane specjalizacje terapeuty (aktywuje wybrane, dezaktywuje odznaczone)."""
    selected_set = set(specialization_ids)
    existing_links = {
        link.specialization_id: link for link in therapist.therapist_specializations
    }

    # Dezaktywuj odznaczone lub reaktywuj wcześniej przypisane
    for spec_id, link in existing_links.items():
        link.is_active = spec_id in selected_set

    # Dodaj zupełnie nowe powiązania
    missing_ids = selected_set - set(existing_links.keys())
    if missing_ids:
        valid_specs = db.session.scalars(
            db.select(Specialization).where(
                Specialization.specialization_id.in_(missing_ids),
                Specialization.is_active.is_(True),
            )
        ).all()

        for spec in valid_specs:
            spec_cfg = get_specialization_config(spec.name)
            db.session.add(
                TherapistSpecialization(
                    therapist_id=therapist.therapist_id,
                    specialization_id=spec.specialization_id,
                    price=spec_cfg["price"],
                    is_active=True,
                )
            )


def create_or_reactivate_therapist(
    first_name: str,
    last_name: str,
    specialization_ids: list[int],
) -> tuple[Therapist | None, str]:
    """
    Tworzy nowego terapeutę lub przywraca istniejącego, jeśli ma status is_active = False.
    Zwraca krotkę (obiekt Therapist lub None, komunikat statusu).
    """
    clean_first = first_name.strip()
    clean_last = last_name.strip()

    # Szukaj istniejącego terapeuty o tym samym imieniu i nazwisku (bez względu na wielkość liter)
    existing_stmt = (
        db.select(Therapist)
        .join(User, Therapist.user_id == User.user_id)
        .where(
            func.lower(User.first_name) == clean_first.lower(),
            func.lower(User.last_name) == clean_last.lower(),
        )
        .options(
            joinedload(Therapist.user),
            joinedload(Therapist.therapist_specializations),
        )
    )
    existing_therapist = db.session.scalars(existing_stmt).unique().first()

    if existing_therapist is not None:
        if existing_therapist.is_active:
            return None, f"Terapeuta {clean_first} {clean_last} znajduje się już na aktywnej liście."

        # Reaktywacja wcześniej usuniętego (nieaktywnego) terapeuty
        existing_therapist.is_active = True
        if existing_therapist.user:
            existing_therapist.user.first_name = clean_first
            existing_therapist.user.last_name = clean_last
            existing_therapist.user.is_active = True

        _sync_therapist_specializations(existing_therapist, specialization_ids)
        db.session.commit()
        return (
            existing_therapist,
            f"Przywrócono wcześniej nieaktywnego terapeutę: {existing_therapist.user.full_name}.",
        )

    # Utworzenie nowego rekordu terapeuty
    first_slug = _normalize_ascii(clean_first)
    last_slug = _normalize_ascii(clean_last)
    unique_suffix = uuid.uuid4().hex[:6]

    tech_email = f"{first_slug}.{last_slug}.{unique_suffix}@klinika.local"
    license_number = f"LIC-{uuid.uuid4().hex[:8].upper()}"

    user = User(
        email=tech_email,
        first_name=clean_first,
        last_name=clean_last,
        is_active=True,
    )
    user.set_password("therapist123")
    db.session.add(user)
    db.session.flush()

    therapist = Therapist(
        user_id=user.user_id,
        license_number=license_number,
        is_active=True,
    )
    db.session.add(therapist)
    db.session.flush()

    _sync_therapist_specializations(therapist, specialization_ids)
    db.session.commit()
    return therapist, f"Dodano nowego terapeutę: {user.full_name}."


def deactivate_therapist(therapist_id: int) -> bool:
    """
    Dezaktywuje terapeutę bez fizycznego usuwania go z bazy danych (is_active = False).
    """
    therapist = db.session.get(Therapist, therapist_id)
    if therapist is None or not therapist.is_active:
        return False

    therapist.is_active = False
    if therapist.user:
        therapist.user.is_active = False

    for link in therapist.therapist_specializations:
        link.is_active = False

    db.session.commit()
    return True