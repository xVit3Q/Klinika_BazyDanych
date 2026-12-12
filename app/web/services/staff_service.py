import re
import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import joinedload, selectinload
from app.web.services.pagination_service import PaginationResult, paginate_select

from app.clinic_settings import get_specialization_config
from app.database import db
from app.database.models import (
    Patient,
    Reservation,
    Schedule,
    Specialization,
    Therapist,
    TherapistSpecialization,
    User,
)
from app.web.services.notification_service import create_notification
from app.web.services.payment_service import (
    ensure_therapist_wallet_ready,
    initialize_therapist_wallet,
    refund_reservation_if_paid,
)

_POLISH_CHAR_MAP = str.maketrans(
    "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ",
    "acelnoszzACELNOSZZ",
)


def build_default_therapist_login(first_name: str, last_name: str) -> str:
    """
    Generuje domyślny login terapeuty według wzoru (imie).(nazwisko)@KlinikaMed.pl
    z automatyczną zamianą polskich znaków diakrytycznych.
    """
    norm_first = re.sub(
        r"[^a-z0-9]", "", first_name.strip().translate(_POLISH_CHAR_MAP).lower()
    )
    norm_last = re.sub(
        r"[^a-z0-9]", "", last_name.strip().translate(_POLISH_CHAR_MAP).lower()
    )
    local_part = ".".join(part for part in (norm_first, norm_last) if part) or "terapeuta"
    candidate = f"{local_part}@KlinikaMed.pl"

    # Jeśli taki login już istnieje w bazie, dopisujemy kolejny numer porządkowy
    suffix = 2
    while (
        db.session.scalars(
            db.select(User.user_id).where(func.lower(User.email) == candidate.lower())
        ).first()
        is not None
    ):
        candidate = f"{local_part}{suffix}@KlinikaMed.pl"
        suffix += 1

    return candidate


def get_active_specializations() -> list[Specialization]:
    return list(
        db.session.scalars(
            db.select(Specialization)
            .where(Specialization.is_active.is_(True))
            .order_by(Specialization.name.asc())
        ).all()
    )


def get_all_therapists(include_inactive: bool = False) -> list[Therapist]:
    stmt = (
        db.select(Therapist)
        .options(
            joinedload(Therapist.user),
            joinedload(Therapist.therapist_specializations).joinedload(
                TherapistSpecialization.specialization
            ),
        )
        .order_by(Therapist.therapist_id.asc())
    )
    if not include_inactive:
        stmt = stmt.where(Therapist.is_active.is_(True))
    return list(db.session.scalars(stmt).unique().all())


def get_therapist_by_id(therapist_id: int) -> Therapist | None:
    stmt = (
        db.select(Therapist)
        .where(Therapist.therapist_id == therapist_id)
        .options(
            joinedload(Therapist.user),
            joinedload(Therapist.therapist_specializations).joinedload(
                TherapistSpecialization.specialization
            ),
        )
    )
    return db.session.scalars(stmt).unique().first()


def find_therapists_by_full_name(first_name: str, last_name: str) -> dict[str, Any]:
    """
    Etap 1 dodawania terapeuty: sprawdza, czy w bazie istnieje już terapeuta
    o podanym imieniu i nazwisku (zarówno nieaktywny is_active=0, jak i aktywny is_active=1).
    """
    clean_first = first_name.strip().lower()
    clean_last = last_name.strip().lower()

    stmt = (
        db.select(Therapist)
        .join(User, Therapist.user_id == User.user_id)
        .where(
            func.lower(User.first_name) == clean_first,
            func.lower(User.last_name) == clean_last,
        )
        .options(joinedload(Therapist.user))
        .order_by(Therapist.therapist_id.asc())
    )
    matches = list(db.session.scalars(stmt).unique().all())

    inactive_match = next((t for t in matches if not t.is_active), None)
    active_match = next((t for t in matches if t.is_active), None)

    return {
        "inactive_therapist": inactive_match,
        "active_therapist": active_match,
    }


def reactivate_therapist(therapist_id: int) -> tuple[bool, str]:
    """
    Przypadek 1 z Etapu 1: przywraca nieaktywnego terapeutę (is_active: 0 -> 1)
    wraz z jego kontem logowania w tabeli users, bez tworzenia duplikatów.
    """
    therapist = db.session.scalars(
        db.select(Therapist)
        .where(Therapist.therapist_id == therapist_id)
        .options(joinedload(Therapist.user))
        .with_for_update()
    ).first()

    if therapist is None:
        return False, "Nie znaleziono rekordu terapeuty do aktywacji."

    therapist.is_active = True
    if therapist.user is not None:
        therapist.user.is_active = True

    db.session.flush()
    ensure_therapist_wallet_ready(therapist.therapist_id)
    db.session.commit()

    return (
        True,
        f"Przywrócono i aktywowano istniejący profil terapeuty: {therapist.user.full_name} "
        f"(login: {therapist.user.email}).",
    )


def create_therapist_with_account(
    first_name: str,
    last_name: str,
    login_identifier: str,
    raw_password: str,
    specialization_ids: list[int],
    license_number: str = "",
) -> tuple[bool, str]:
    """
    Etap 2 dodawania terapeuty: atomowo tworzy:
    - konto w tabeli users (rola 'therapist')
    - profil w tabeli therapists (z wylosowanym saldem 400–10 000 PLN)
    - powiązania specjalizacji w therapist_specializations.
    """
    clean_first = first_name.strip()
    clean_last = last_name.strip()
    clean_login = login_identifier.strip()

    if not clean_first or not clean_last:
        return False, "Podaj imię oraz nazwisko terapeuty."

    if not clean_login or len(clean_login) < 3:
        return False, "Podaj poprawny login (min. 3 znaki) do konta pracownika."

    if not raw_password or len(raw_password) < 4:
        return False, "Hasło pracownika musi mieć co najmniej 4 znaki."

    if not specialization_ids:
        return False, "Wybierz przynajmniej jedną specjalizację terapeuty."

    existing_user = db.session.scalars(
        db.select(User).where(func.lower(User.email) == clean_login.lower())
    ).first()
    if existing_user is not None:
        return False, f"Login '{clean_login}' jest już zajęty przez innego użytkownika."

    clean_license = license_number.strip()
    if not clean_license:
        clean_license = f"PWZ-{datetime.now().year}-{1000 + secrets.randbelow(9000)}"

    existing_license = db.session.scalars(
        db.select(Therapist).where(Therapist.license_number == clean_license)
    ).first()
    if existing_license is not None:
        return False, f"Numer prawa wykonywania zawodu '{clean_license}' jest już przypisany."

    specializations = list(
        db.session.scalars(
            db.select(Specialization).where(
                Specialization.specialization_id.in_(specialization_ids),
                Specialization.is_active.is_(True),
            )
        ).all()
    )
    if not specializations:
        return False, "Nie znaleziono wybranych specjalizacji."

    try:
        new_user = User(
            email=clean_login,
            first_name=clean_first,
            last_name=clean_last,
            is_active=True,
            created_at=datetime.now(),
        )
        new_user.set_password(raw_password)
        db.session.add(new_user)
        db.session.flush()

        new_therapist = Therapist(
            user_id=new_user.user_id,
            license_number=clean_license,
            is_active=True,
            created_at=datetime.now(),
        )
        db.session.add(new_therapist)
        db.session.flush()

        for spec in specializations:
            cfg = get_specialization_config(spec.name)
            db.session.add(
                TherapistSpecialization(
                    therapist_id=new_therapist.therapist_id,
                    specialization_id=spec.specialization_id,
                    price=cfg["price"],
                    is_active=True,
                )
            )

        initial_bal = initialize_therapist_wallet(new_therapist, commit=False)
        db.session.commit()

        spec_names = ", ".join(s.name for s in specializations)
        return (
            True,
            f"Utworzono konto terapeuty {new_user.full_name} (login: {new_user.email}, "
            f"specjalizacje: {spec_names}, saldo startowe: {initial_bal:.2f} PLN).",
        )
    except Exception:
        db.session.rollback()
        raise


def deactivate_therapist(therapist_id: int) -> tuple[bool, str]:
    """Dezaktywuje terapeutę (soft-delete is_active = False), anuluje przyszłe wizyty i zwraca środki."""
    therapist = db.session.scalars(
        db.select(Therapist)
        .where(Therapist.therapist_id == therapist_id)
        .options(joinedload(Therapist.user))
        .with_for_update()
    ).first()

    if therapist is None:
        return False, "Nie znaleziono terapeuty."

    now = datetime.now()

    # 1. Dezaktywacja przyszłych dyżurów terapeuty
    future_schedules = db.session.scalars(
        db.select(Schedule).where(
            Schedule.therapist_id == therapist_id,
            Schedule.is_active.is_(True),
            Schedule.end_at >= now,
        )
    ).all()
    for sch in future_schedules:
        sch.is_active = False

    # 2. Pobranie aktywnych rezerwacji terapeuty (PENDING oraz przyszłych CONFIRMED)
    reservations = db.session.scalars(
        db.select(Reservation)
        .join(
            TherapistSpecialization,
            Reservation.therapist_specialization_id
            == TherapistSpecialization.therapist_specialization_id,
        )
        .where(
            TherapistSpecialization.therapist_id == therapist_id,
            Reservation.is_active.is_(True),
            or_(
                Reservation.status == "PENDING",
                and_(Reservation.status == "CONFIRMED", Reservation.end_at >= now),
            ),
        )
        .options(
            joinedload(Reservation.patient),
            joinedload(Reservation.payments),
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
        )
        .with_for_update()
    ).unique().all()

    for res in reservations:
        if res.status == "PENDING":
            res.status = "CANCELLED"
            res.is_active = False
            res.hold_expires_at = None
            res.cancelled_at = now
            res.cancellation_reason = (
                f"Terapeuta {therapist.user.full_name} zakończył współpracę z kliniką."
            )
            for p in res.payments:
                if p.status == "PENDING":
                    p.status = "CANCELLED"
                    p.is_code_used = True
                    p.is_active = False
        else:
            visit_label = (
                f"{res.start_at.strftime('%d.%m.%Y')} "
                f"({res.start_at.strftime('%H:%M')}–{res.end_at.strftime('%H:%M')})"
            )
            spec_name = (
                res.therapist_specialization.specialization.name
                if res.therapist_specialization and res.therapist_specialization.specialization
                else "Konsultacja"
            )
            was_refunded, refund_amount = refund_reservation_if_paid(
                reservation=res,
                cancellation_reason=(
                    f"Wizyta odwołana — terapeuta {therapist.user.full_name} zakończył współpracę z kliniką."
                ),
                force_refund=True,
            )
            if res.patient and res.patient.user_id:
                refund_note = (
                    f" Na Twoje konto zwrócono pełną kwotę {refund_amount:.2f} PLN."
                    if was_refunded
                    else ""
                )
                create_notification(
                    user_id=res.patient.user_id,
                    category="CANCELLED",
                    title=f"Wizyta odwołana ({spec_name})",
                    message=(
                        f"Twoja wizyta w dniu {visit_label} u specjalisty {therapist.user.full_name} "
                        f"została odwołana z powodu zakończenia współpracy z kliniką.{refund_note}"
                    ),
                )

    # Poza pętlą — wykona się również wtedy, gdy terapeuta nie miał żadnych wizyt
    therapist.is_active = False
    if therapist.user is not None:
        therapist.user.is_active = False

    db.session.commit()
    return True, f"Dezaktywowano terapeutę {therapist.user.full_name} (można go przywrócić przy ponownym dodawaniu)."

def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _case_insensitive_like_variants(token: str) -> list[str]:
    """Zwraca warianty wielkości liter dla wzorca LIKE (także dla polskich znaków)."""
    lower_val = token.lower()
    variants = [lower_val]
    cap_val = lower_val.capitalize()
    if cap_val not in variants:
        variants.append(cap_val)
    upper_val = token.upper()
    if upper_val not in variants:
        variants.append(upper_val)
    return [_escape_like_pattern(v) for v in variants]


def _matches_word_prefix_ci(text: str, query_lower: str) -> bool:
    """Sprawdza bez rozróżniania wielkości liter, czy dowolne słowo w `text` zaczyna się od `query_lower`."""
    if not text or not query_lower:
        return False
    lower_text = text.lower()
    if lower_text.startswith(query_lower):
        return True
    return any(word.startswith(query_lower) for word in lower_text.split())


def _build_staff_search_filters(search_query: str) -> list[Any]:
    """
    Buduje warunki SQLAlchemy WHERE dla listy aktywnych terapeutów:
    dopasowuje każdy wpisany wyraz po imieniu, nazwisku, specjalizacji,
    numerze licencji (PWZ) lub loginie.
    """
    clean_query = (search_query or "").strip()
    if not clean_query:
        return []

    conditions: list[Any] = []
    for raw_token in clean_query.split():
        token_clauses: list[Any] = []
        spec_clauses: list[Any] = []

        for escaped_term in _case_insensitive_like_variants(raw_token):
            prefix_pattern = f"{escaped_term}%"
            word_prefix_pattern = f"% {escaped_term}%"
            contains_pattern = f"%{escaped_term}%"

            token_clauses.extend(
                [
                    func.lower(User.first_name).like(prefix_pattern, escape="\\"),
                    func.lower(User.last_name).like(prefix_pattern, escape="\\"),
                    func.lower(User.email).like(prefix_pattern, escape="\\"),
                    func.lower(Therapist.license_number).like(contains_pattern, escape="\\"),
                ]
            )
            spec_clauses.extend(
                [
                    func.lower(Specialization.name).like(prefix_pattern, escape="\\"),
                    func.lower(Specialization.name).like(word_prefix_pattern, escape="\\"),
                ]
            )

        token_clauses.append(
            Therapist.therapist_specializations.any(
                and_(
                    TherapistSpecialization.is_active.is_(True),
                    TherapistSpecialization.specialization.has(
                        and_(
                            Specialization.is_active.is_(True),
                            or_(*spec_clauses),
                        )
                    ),
                )
            )
        )
        conditions.append(or_(*token_clauses))

    return conditions


def search_active_therapists(
    search_query: str = "",
    page: int = 1,
    per_page: int | None = None,
) -> tuple[list[Therapist], PaginationResult]:
    """Pobiera stronicowaną i przefiltrowaną listę aktywnych terapeutów."""
    search_filters = _build_staff_search_filters(search_query)

    base_stmt = (
        db.select(Therapist)
        .join(User, Therapist.user_id == User.user_id)
        .where(
            Therapist.is_active.is_(True),
            *search_filters,
        )
        .order_by(User.last_name.asc(), User.first_name.asc(), Therapist.therapist_id.asc())
    )

    loader_options = (
        joinedload(Therapist.user),
        selectinload(Therapist.therapist_specializations).joinedload(
            TherapistSpecialization.specialization
        ),
    )

    pagination = paginate_select(
        base_stmt=base_stmt,
        page=page,
        per_page=per_page,
        loader_options=loader_options,
        unique_results=False,
    )

    return list(pagination.items), pagination


def get_staff_search_suggestions(
    raw_query: str = "",
    limit: int = 3,
) -> list[dict[str, str]]:
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania dla tabeli pracowników."""
    clean_query = (raw_query or "").strip()
    suggestions: list[dict[str, str]] = []
    seen_values: set[str] = set()

    def _add_suggestion(value: str, category: str) -> None:
        clean_val = value.strip()
        if not clean_val:
            return
        key = clean_val.lower()
        if key in seen_values or len(suggestions) >= limit:
            return
        seen_values.add(key)
        suggestions.append({"value": clean_val, "category": category})

    active_specs = list(
        db.session.scalars(
            db.select(Specialization.name)
            .distinct()
            .join(
                TherapistSpecialization,
                TherapistSpecialization.specialization_id == Specialization.specialization_id,
            )
            .join(Therapist, Therapist.therapist_id == TherapistSpecialization.therapist_id)
            .where(
                Therapist.is_active.is_(True),
                TherapistSpecialization.is_active.is_(True),
                Specialization.is_active.is_(True),
            )
            .order_by(Specialization.name.asc())
        ).all()
    )

    active_staff_rows = db.session.execute(
        db.select(User.first_name, User.last_name, Therapist.license_number)
        .join(Therapist, Therapist.user_id == User.user_id)
        .where(Therapist.is_active.is_(True))
        .order_by(User.last_name.asc(), User.first_name.asc())
    ).all()

    if not clean_query:
        for spec_name in active_specs[:2]:
            _add_suggestion(spec_name, "Specjalizacja")
        for first_name, last_name, _ in active_staff_rows:
            _add_suggestion(f"{first_name} {last_name}", "Terapeuta")
            if len(suggestions) >= limit:
                break
        return suggestions[:limit]

    tokens = clean_query.split()
    prefix_str = " ".join(tokens[:-1]).strip()
    active_token = tokens[-1]
    active_lower = active_token.lower()

    def _compose_value(completed_token: str) -> str:
        return f"{prefix_str} {completed_token}".strip() if prefix_str else completed_token

    for first_name, last_name, _ in active_staff_rows:
        full_name = f"{first_name} {last_name}"
        if len(tokens) > 1 and all(_matches_word_prefix_ci(full_name, t.lower()) for t in tokens):
            _add_suggestion(full_name, "Terapeuta")
        elif _matches_word_prefix_ci(full_name, active_lower):
            _add_suggestion(_compose_value(full_name), "Terapeuta")
        if len(suggestions) >= limit:
            break

    if len(suggestions) < limit:
        for spec_name in active_specs:
            if len(tokens) > 1 and all(_matches_word_prefix_ci(spec_name, t.lower()) for t in tokens):
                _add_suggestion(spec_name, "Specjalizacja")
            elif _matches_word_prefix_ci(spec_name, active_lower):
                _add_suggestion(_compose_value(spec_name), "Specjalizacja")
            if len(suggestions) >= limit:
                break

    if len(suggestions) < limit:
        for _, _, license_num in active_staff_rows:
            if not license_num:
                continue
            lic_lower = license_num.lower()
            if lic_lower.startswith(active_lower) or active_lower in lic_lower:
                _add_suggestion(_compose_value(license_num), "Nr licencji")
            if len(suggestions) >= limit:
                break

    return suggestions[:limit]
def _build_patients_search_filters(search_query: str) -> list[Any]:
    """
    Buduje warunki SQLAlchemy WHERE dla listy aktywnych pacjentów:
    dopasowuje każdy wpisany wyraz po imieniu, nazwisku, adresie e-mail
    lub numerze telefonu (również z pominięciem spacji i myślników).
    """
    clean_query = (search_query or "").strip()
    if not clean_query:
        return []

    conditions: list[Any] = []
    for raw_token in clean_query.split():
        token_clauses: list[Any] = []
        for escaped_term in _case_insensitive_like_variants(raw_token):
            prefix_pattern = f"{escaped_term}%"
            contains_pattern = f"%{escaped_term}%"
            token_clauses.extend(
                [
                    func.lower(User.first_name).like(prefix_pattern, escape="\\"),
                    func.lower(User.last_name).like(prefix_pattern, escape="\\"),
                    func.lower(User.email).like(prefix_pattern, escape="\\"),
                    func.lower(func.coalesce(Patient.phone_number, "")).like(
                        contains_pattern, escape="\\"
                    ),
                ]
            )

        compact_digits = re.sub(r"[\s\-()]+", "", raw_token)
        if compact_digits:
            escaped_digits = _escape_like_pattern(compact_digits)
            normalized_phone_col = func.replace(
                func.replace(func.coalesce(Patient.phone_number, ""), " ", ""),
                "-",
                "",
            )
            token_clauses.append(
                normalized_phone_col.like(f"%{escaped_digits}%", escape="\\")
            )

        conditions.append(or_(*token_clauses))

    return conditions


def search_active_patients(
    search_query: str = "",
    page: int = 1,
    per_page: int | None = None,
) -> tuple[list[Patient], PaginationResult]:
    """Pobiera stronicowaną i przefiltrowaną listę aktywnych pacjentów."""
    search_filters = _build_patients_search_filters(search_query)

    base_stmt = (
        db.select(Patient)
        .join(User, Patient.user_id == User.user_id)
        .where(
            Patient.is_active.is_(True),
            User.is_active.is_(True),
            *search_filters,
        )
        .order_by(User.last_name.asc(), User.first_name.asc(), Patient.patient_id.asc())
    )

    pagination = paginate_select(
        base_stmt=base_stmt,
        page=page,
        per_page=per_page,
        loader_options=(joinedload(Patient.user),),
        unique_results=False,
    )

    return list(pagination.items), pagination


def get_patient_search_suggestions(
    raw_query: str = "",
    limit: int = 3,
) -> list[dict[str, str]]:
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania dla tabeli pacjentów."""
    clean_query = (raw_query or "").strip()
    suggestions: list[dict[str, str]] = []
    seen_values: set[str] = set()

    def _add_suggestion(value: str, category: str) -> None:
        clean_val = value.strip()
        if not clean_val:
            return
        key = clean_val.lower()
        if key in seen_values or len(suggestions) >= limit:
            return
        seen_values.add(key)
        suggestions.append({"value": clean_val, "category": category})

    active_patient_rows = db.session.execute(
        db.select(User.first_name, User.last_name, User.email, Patient.phone_number)
        .join(Patient, Patient.user_id == User.user_id)
        .where(Patient.is_active.is_(True), User.is_active.is_(True))
        .order_by(User.last_name.asc(), User.first_name.asc())
    ).all()

    if not clean_query:
        for first_name, last_name, _, _ in active_patient_rows[:limit]:
            _add_suggestion(f"{first_name} {last_name}", "Pacjent")
        return suggestions[:limit]

    tokens = clean_query.split()
    prefix_str = " ".join(tokens[:-1]).strip()
    active_token = tokens[-1]
    active_lower = active_token.lower()

    def _compose_value(completed_token: str) -> str:
        return f"{prefix_str} {completed_token}".strip() if prefix_str else completed_token

    for first_name, last_name, _, _ in active_patient_rows:
        full_name = f"{first_name} {last_name}"
        if len(tokens) > 1 and all(_matches_word_prefix_ci(full_name, t.lower()) for t in tokens):
            _add_suggestion(full_name, "Pacjent")
        elif _matches_word_prefix_ci(full_name, active_lower):
            _add_suggestion(_compose_value(full_name), "Pacjent")
        if len(suggestions) >= limit:
            break

    if len(suggestions) < limit:
        for _, _, email, _ in active_patient_rows:
            if email and email.lower().startswith(active_lower):
                _add_suggestion(_compose_value(email), "E-mail")
            if len(suggestions) >= limit:
                break

    if len(suggestions) < limit:
        for _, _, _, phone in active_patient_rows:
            if not phone:
                continue
            compact_phone = re.sub(r"[\s\-()]+", "", phone)
            compact_query = re.sub(r"[\s\-()]+", "", active_token)
            if active_lower in phone.lower() or (compact_query and compact_query in compact_phone):
                _add_suggestion(_compose_value(phone), "Telefon")
            if len(suggestions) >= limit:
                break

    return suggestions[:limit]