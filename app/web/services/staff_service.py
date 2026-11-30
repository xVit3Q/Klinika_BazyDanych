from decimal import Decimal
import unicodedata
import uuid

from sqlalchemy.orm import joinedload

from app.database import db
from app.database.models import (
    Specialization,
    Therapist,
    TherapistSpecialization,
    User,
)

INITIAL_SPECIALIZATIONS = [
    {
        "name": "Fizjoterapia",
        "description": "Rehabilitacja ruchowa, terapia manualna oraz leczenie urazów narządu ruchu.",
    },
    {
        "name": "Psychoterapia",
        "description": "Indywidualne konsultacje psychologiczne i terapia poznawczo-behawioralna.",
    },
    {
        "name": "Dietetyka kliniczna",
        "description": "Indywidualne plany żywieniowe i wsparcie metaboliczne.",
    },
    {
        "name": "Kardiologia",
        "description": "Diagnostyka i leczenie chorób układu krążenia oraz profilaktyka kardiologiczna.",
    },
]


def _normalize_ascii(text: str) -> str:
    """Zamienia polskie znaki na ASCII na potrzeby generowania technicznego identyfikatora."""
    normalized = unicodedata.normalize("NFKD", text.strip().lower())
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(ch for ch in ascii_only if ch.isalnum())
    return cleaned or "terapeuta"


def ensure_initial_specializations() -> None:
    """
    Dodaje 4 przykładowe specjalizacje wyłącznie wtedy, gdy tabela specializations
    jest całkowicie pusta (nie nadpisuje późniejszych zmian w bazie).
    """
    count = db.session.scalar(db.select(db.func.count(Specialization.specialization_id)))
    if count == 0:
        for item in INITIAL_SPECIALIZATIONS:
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


def create_therapist(
    first_name: str,
    last_name: str,
    specialization_ids: list[int],
) -> Therapist:
    """
    Tworzy nowego terapeutę w bazie danych (rekordy w tabelach: users, therapists
    oraz powiązania w therapist_specializations).
    """
    first_slug = _normalize_ascii(first_name)
    last_slug = _normalize_ascii(last_name)
    unique_suffix = uuid.uuid4().hex[:6]

    tech_email = f"{first_slug}.{last_slug}.{unique_suffix}@klinika.local"
    license_number = f"LIC-{uuid.uuid4().hex[:8].upper()}"

    user = User(
        email=tech_email,
        first_name=first_name.strip(),
        last_name=last_name.strip(),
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

    if specialization_ids:
        valid_specs = db.session.scalars(
            db.select(Specialization).where(
                Specialization.specialization_id.in_(specialization_ids),
                Specialization.is_active.is_(True),
            )
        ).all()

        for spec in valid_specs:
            db.session.add(
                TherapistSpecialization(
                    therapist_id=therapist.therapist_id,
                    specialization_id=spec.specialization_id,
                    price=Decimal("150.00"),
                    is_active=True,
                )
            )

    db.session.commit()
    return therapist


def deactivate_therapist(therapist_id: int) -> bool:
    """
    Dezaktywuje terapeutę bez fizycznego usuwania go z bazy danych (is_active = False).
    Zwraca True, jeśli znaleziono i zdezaktywowano terapeutę.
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