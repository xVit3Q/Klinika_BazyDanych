import calendar
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import io
import os
import re
from typing import Any

from flask import (
    Blueprint,
    current_app,
    flash,
    get_template_attribute,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import and_, extract, false, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload, selectinload

from app.clinic_settings import CLINIC_SCHEDULE_TABLE, get_specialization_config
from app.database import db
from app.database.models import (
    Patient,
    Payment,
    Reservation,
    Schedule,
    Specialization,
    Therapist,
    TherapistSpecialization,
    User,
)
from app.web import role_required
from app.web.forms.admin_forms import ManageScheduleForm
from app.web.services.booking_service import (
    build_patient_booking_calendar,
    reschedule_confirmed_reservation,
)
from app.web.services.holiday_service import get_day_off_entry, get_days_off_map
from app.web.services.notification_service import create_notification
from app.web.services.pagination_service import PaginationResult, paginate_select
from app.web.services.payment_service import refund_reservation_if_paid
from app.web.services.schedule_service import (
    POLISH_MONTHS,
    POLISH_WEEKDAYS,
    build_therapist_month_calendar,
    calculate_available_slots,
    clear_therapist_schedule_for_days,
    get_hour_choices,
    get_today_schedule_constraints,
    release_expired_pending_reservations,
    save_therapist_schedule_for_days,
)

try:
    from app.clinic_settings import CALENDAR_UI_TABLE
except ImportError:
    CALENDAR_UI_TABLE = {}

therapist_bp = Blueprint("therapist", __name__, url_prefix="/therapist")

PHONE_PATTERN = re.compile(r"^[+\d\s\-()]{7,20}$")
ALLOWED_AVATAR_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_AVATAR_BYTES = 20 * 1024 * 1024

_DATE_FULL_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")
_DATE_MONTH_YEAR_RE = re.compile(r"^(\d{1,2})\.(\d{4})$")
_DATE_DAY_MONTH_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})$")

_POLISH_ASCII_MAP = str.maketrans("ąćęłńóśźż", "acelnoszz")

_POLISH_MONTH_NAMES: dict[str, int] = {
    "styczen": 1, "stycznia": 1, "styczniu": 1,
    "luty": 2, "lutego": 2, "lutym": 2,
    "marzec": 3, "marca": 3, "marcu": 3,
    "kwiecien": 4, "kwietnia": 4, "kwietniu": 4,
    "maj": 5, "maja": 5, "maju": 5,
    "czerwiec": 6, "czerwca": 6, "czerwcu": 6,
    "lipiec": 7, "lipca": 7, "lipcu": 7,
    "sierpien": 8, "sierpnia": 8, "sierpniu": 8,
    "wrzesien": 9, "wrzesnia": 9, "wrzesniu": 9,
    "pazdziernik": 10, "pazdziernika": 10, "pazdzierniku": 10,
    "listopad": 11, "listopada": 11, "listopadzie": 11,
    "grudzien": 12, "grudnia": 12, "grudniu": 12,
}

_POLISH_MONTH_NOMINATIVE: list[tuple[str, str]] = [
    ("styczeń", "styczen"),
    ("luty", "luty"),
    ("marzec", "marzec"),
    ("kwiecień", "kwiecien"),
    ("maj", "maj"),
    ("czerwiec", "czerwiec"),
    ("lipiec", "lipiec"),
    ("sierpień", "sierpien"),
    ("wrzesień", "wrzesien"),
    ("październik", "pazdziernik"),
    ("listopad", "listopad"),
    ("grudzień", "grudzien"),
]


def _get_therapist_avatar_path(therapist_id: int) -> str:
    """Zwraca pełną ścieżkę do pliku zdjęcia profilowego terapeuty."""
    avatars_dir = os.path.join(current_app.static_folder, "img", "therapists")
    return os.path.join(avatars_dir, f"therapist_{therapist_id}.jpg")


def _get_therapist_avatar_version(therapist_id: int) -> int | None:
    """Zwraca znacznik czasu modyfikacji zdjęcia lub None, jeśli plik nie istnieje."""
    avatar_path = _get_therapist_avatar_path(therapist_id)
    if os.path.isfile(avatar_path):
        return int(os.path.getmtime(avatar_path))
    return None


def _save_therapist_avatar_file(file_storage, therapist_id: int) -> tuple[bool, str]:
    """Waliduje i zapisuje zdjęcie profilowe terapeuty w formacie JPG (400x400 px)."""
    if file_storage is None or not file_storage.filename:
        return False, "Nie wybrano pliku ze zdjęciem."

    ext = os.path.splitext(file_storage.filename.strip().lower())[1]
    if ext not in ALLOWED_AVATAR_EXTENSIONS:
        return False, "Dozwolone formaty zdjęcia to: JPG, PNG lub WEBP."

    raw_bytes = file_storage.read(MAX_AVATAR_BYTES + 1)
    if not raw_bytes:
        return False, "Wybrany plik jest pusty."
    if len(raw_bytes) > MAX_AVATAR_BYTES:
        return False, "Maksymalny rozmiar zdjęcia wynosi 20 MB."

    target_path = _get_therapist_avatar_path(therapist_id)
    os.makedirs(os.path.dirname(target_path), exist_ok=True)

    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                rgb_img = background
            else:
                rgb_img = img.convert("RGB")

            fitted = ImageOps.fit(
                rgb_img,
                (400, 400),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.25),
            )
            fitted.save(target_path, format="JPEG", quality=88, optimize=True)
    except ImportError:
        with open(target_path, "wb") as f:
            f.write(raw_bytes)
    except Exception:
        return False, "Nie udało się odczytać pliku graficznego. Upewnij się, że plik nie jest uszkodzony."

    return True, "Zdjęcie profilowe zostało zaktualizowane."


def _format_visits_count_label(count: int) -> str:
    """Zwraca poprawną odmianę liczby wizyt w języku polskim."""
    if count == 1:
        return "1 wizyta"
    if 2 <= count % 10 <= 4 and not (12 <= count % 100 <= 14):
        return f"{count} wizyty"
    return f"{count} wizyt"


def _active_blocking_filter(now: datetime):
    """Filtr aktywnych rezerwacji (potwierdzonych lub oczekujących na płatność)."""
    return and_(
        Reservation.is_active.is_(True),
        or_(
            Reservation.status == "CONFIRMED",
            and_(
                Reservation.status == "PENDING",
                Reservation.hold_expires_at.is_not(None),
                Reservation.hold_expires_at > now,
            ),
        ),
    )


def _get_therapist_min_slot_minutes(therapist: Therapist) -> int:
    """Wyznacza najkrótszy czas trwania konsultacji spośród aktywnych specjalizacji terapeuty."""
    durations = []
    for link in therapist.therapist_specializations:
        if link.is_active and link.specialization and link.specialization.is_active:
            cfg = get_specialization_config(link.specialization.name)
            durations.append(int(cfg["duration_minutes"]))
    return min(durations) if durations else 30


def _build_upcoming_two_weeks(therapist_id: int) -> list[dict]:
    """Buduje listę dni z najbliższych 14 dni wraz z nadchodzącymi wizytami terapeuty."""
    release_expired_pending_reservations(commit=True)
    now = datetime.now()
    today = now.date()
    end_date = today + timedelta(days=13)

    window_start = datetime.combine(today, time.min)
    window_end = datetime.combine(end_date, time.max)

    reservations = list(
        db.session.scalars(
            db.select(Reservation)
            .join(
                TherapistSpecialization,
                Reservation.therapist_specialization_id
                == TherapistSpecialization.therapist_specialization_id,
            )
            .where(
                TherapistSpecialization.therapist_id == therapist_id,
                Reservation.is_active.is_(True),
                Reservation.status == "CONFIRMED",
                Reservation.end_at >= now,
                Reservation.start_at >= window_start,
                Reservation.start_at <= window_end,
            )
            .options(
                joinedload(Reservation.patient),
                joinedload(Reservation.therapist_specialization).joinedload(
                    TherapistSpecialization.specialization
                ),
                joinedload(Reservation.payments),
            )
            .order_by(Reservation.start_at.asc())
        )
        .unique()
        .all()
    )

    by_date: dict[date, list[Reservation]] = {}
    for res in reservations:
        by_date.setdefault(res.start_at.date(), []).append(res)

    days_list: list[dict] = []
    for offset in range(14):
        day_obj = today + timedelta(days=offset)
        day_visits = by_date.get(day_obj, [])
        weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
        days_list.append(
            {
                "date": day_obj,
                "iso": day_obj.isoformat(),
                "header_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                "is_today": day_obj == today,
                "visits": day_visits,
                "visits_count": len(day_visits),
                "visits_count_label": _format_visits_count_label(len(day_visits)),
            }
        )

    return days_list


def _normalize_search_token(token: str) -> str:
    return token.strip().lower().translate(_POLISH_ASCII_MAP)


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _case_insensitive_like_variants(token: str) -> list[str]:
    """
    Zwraca warianty wielkości liter dla wzorca LIKE (małe litery, wielka pierwsza litera,
    wielkie litery), aby wyszukiwanie działało niezależnie od wielkości liter także
    dla polskich znaków diakrytycznych.
    """
    lower_val = token.lower()
    variants = [lower_val]
    cap_val = lower_val.capitalize()
    if cap_val not in variants:
        variants.append(cap_val)
    upper_val = token.upper()
    if upper_val not in variants:
        variants.append(upper_val)
    return [_escape_like_pattern(v) for v in variants]


def _build_completed_visits_search_filters(search_query: str) -> list[Any]:
    """
    Buduje listę warunków SQLAlchemy WHERE na podstawie jednego pola tekstowego:
    - pełna data DD.MM.RRRR (np. 01.01.2003) -> zakres jednego dnia (indeksowalny),
    - miesiąc i rok MM.RRRR (np. 12.2026) -> zakres całego miesiąca (indeksowalny),
    - dzień i miesiąc DD.MM (np. 10.12) -> dzień oraz miesiąc wizyty,
    - sama liczba 1..31 -> dzień miesiąca wizyty,
    - sama liczba >= 2000 -> rok wizyty (zakres roczny, indeksowalny),
    - pełna nazwa miesiąca po polsku (np. 'marzec', 'MARZEC', 'marca') -> miesiąc wizyty,
    - dowolny inny tekst -> niewrażliwe na wielkość liter dopasowanie od początku słowa
      po imieniu pacjenta, nazwisku pacjenta lub nazwie specjalizacji.
    """
    clean_query = (search_query or "").strip()
    if not clean_query:
        return []

    conditions: list[Any] = []
    for raw_token in clean_query.split():
        m_full = _DATE_FULL_RE.match(raw_token)
        if m_full:
            day_num, month_num, year_num = map(int, m_full.groups())
            try:
                target_day = date(year_num, month_num, day_num)
                day_start = datetime.combine(target_day, time.min)
                day_end = day_start + timedelta(days=1)
                conditions.append(
                    and_(
                        Reservation.start_at >= day_start,
                        Reservation.start_at < day_end,
                    )
                )
            except ValueError:
                conditions.append(false())
            continue

        m_my = _DATE_MONTH_YEAR_RE.match(raw_token)
        if m_my:
            month_num, year_num = map(int, m_my.groups())
            if 1 <= month_num <= 12 and year_num >= 1900:
                month_start = datetime(year_num, month_num, 1, 0, 0, 0)
                if month_num == 12:
                    next_month_start = datetime(year_num + 1, 1, 1, 0, 0, 0)
                else:
                    next_month_start = datetime(year_num, month_num + 1, 1, 0, 0, 0)
                conditions.append(
                    and_(
                        Reservation.start_at >= month_start,
                        Reservation.start_at < next_month_start,
                    )
                )
            else:
                conditions.append(false())
            continue

        m_dm = _DATE_DAY_MONTH_RE.match(raw_token)
        if m_dm:
            day_num, month_num = map(int, m_dm.groups())
            if 1 <= day_num <= 31 and 1 <= month_num <= 12:
                conditions.append(
                    and_(
                        extract("day", Reservation.start_at) == day_num,
                        extract("month", Reservation.start_at) == month_num,
                    )
                )
            else:
                conditions.append(false())
            continue

        if raw_token.isdigit():
            num_val = int(raw_token)
            if 1 <= num_val <= 31:
                conditions.append(extract("day", Reservation.start_at) == num_val)
            elif num_val >= 2000:
                year_start = datetime(num_val, 1, 1, 0, 0, 0)
                year_end = datetime(num_val + 1, 1, 1, 0, 0, 0)
                conditions.append(
                    and_(
                        Reservation.start_at >= year_start,
                        Reservation.start_at < year_end,
                    )
                )
            else:
                conditions.append(false())
            continue

        normalized_token = _normalize_search_token(raw_token)
        if normalized_token in _POLISH_MONTH_NAMES:
            month_num = _POLISH_MONTH_NAMES[normalized_token]
            conditions.append(extract("month", Reservation.start_at) == month_num)
            continue

        token_clauses: list[Any] = []
        for escaped_term in _case_insensitive_like_variants(raw_token):
            prefix_pattern = f"{escaped_term}%"
            word_prefix_pattern = f"% {escaped_term}%"
            token_clauses.extend(
                [
                    db.func.lower(User.first_name).like(prefix_pattern, escape="\\"),
                    db.func.lower(User.last_name).like(prefix_pattern, escape="\\"),
                    db.func.lower(Specialization.name).like(prefix_pattern, escape="\\"),
                    db.func.lower(Specialization.name).like(word_prefix_pattern, escape="\\"),
                ]
            )
        conditions.append(or_(*token_clauses))

    return conditions


def _matches_word_prefix_ci(text: str, query_lower: str) -> bool:
    """Sprawdza bez rozróżniania wielkości liter, czy dowolne słowo w `text` zaczyna się od `query_lower`."""
    if not text or not query_lower:
        return False
    lower_text = text.lower()
    if lower_text.startswith(query_lower):
        return True
    return any(word.startswith(query_lower) for word in lower_text.split())


def _get_completed_visits_suggestions(
    therapist_id: int,
    raw_query: str = "",
    limit: int = 3,
) -> list[dict[str, str]]:
    """
    Zwraca maksymalnie 3 podpowiedzi wyszukiwania dla tabeli zakończonych wizyt
    danego terapeuty (współdzielone przez widok terapeuty oraz podgląd administratora).
    """
    now = datetime.now()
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

    if not clean_query:
        spec_names = list(
            db.session.scalars(
                db.select(Specialization.name)
                .join(
                    TherapistSpecialization,
                    TherapistSpecialization.specialization_id
                    == Specialization.specialization_id,
                )
                .where(
                    TherapistSpecialization.therapist_id == therapist_id,
                    TherapistSpecialization.is_active.is_(True),
                    Specialization.is_active.is_(True),
                )
                .order_by(Specialization.name.asc())
                .limit(2)
            ).all()
        )
        for spec_name in spec_names:
            _add_suggestion(spec_name, "Specjalizacja")

        recent_visit = db.session.execute(
            db.select(User.first_name, User.last_name, Reservation.start_at)
            .join(Patient, Patient.user_id == User.user_id)
            .join(Reservation, Reservation.patient_id == Patient.patient_id)
            .join(
                TherapistSpecialization,
                Reservation.therapist_specialization_id
                == TherapistSpecialization.therapist_specialization_id,
            )
            .where(
                TherapistSpecialization.therapist_id == therapist_id,
                Reservation.is_active.is_(True),
                Reservation.status == "CONFIRMED",
                Reservation.end_at < now,
            )
            .order_by(Reservation.start_at.desc())
            .limit(1)
        ).first()

        if recent_visit is not None:
            first_name, last_name, visit_start = recent_visit
            _add_suggestion(f"{first_name} {last_name}", "Pacjent")
            if visit_start is not None:
                _add_suggestion(str(visit_start.year), "Rok")

        return suggestions[:limit]

    tokens = clean_query.split()
    prefix_tokens = tokens[:-1]
    prefix_str = " ".join(prefix_tokens).strip()
    active_token = tokens[-1]
    active_lower = active_token.lower()

    def _compose_value(completed_token: str) -> str:
        return f"{prefix_str} {completed_token}".strip() if prefix_str else completed_token

    therapist_specs = list(
        db.session.scalars(
            db.select(Specialization.name)
            .join(
                TherapistSpecialization,
                TherapistSpecialization.specialization_id
                == Specialization.specialization_id,
            )
            .where(
                TherapistSpecialization.therapist_id == therapist_id,
                TherapistSpecialization.is_active.is_(True),
            )
            .order_by(Specialization.name.asc())
        ).all()
    )
    for spec_name in therapist_specs:
        if len(tokens) > 1 and all(_matches_word_prefix_ci(spec_name, t.lower()) for t in tokens):
            _add_suggestion(spec_name, "Specjalizacja")
        elif _matches_word_prefix_ci(spec_name, active_lower):
            _add_suggestion(_compose_value(spec_name), "Specjalizacja")
        if len(suggestions) >= limit:
            break

    if len(suggestions) < limit:
        therapist_patients = db.session.execute(
            db.select(User.first_name, User.last_name)
            .distinct()
            .join(Patient, Patient.user_id == User.user_id)
            .join(Reservation, Reservation.patient_id == Patient.patient_id)
            .join(
                TherapistSpecialization,
                Reservation.therapist_specialization_id
                == TherapistSpecialization.therapist_specialization_id,
            )
            .where(
                TherapistSpecialization.therapist_id == therapist_id,
                Reservation.is_active.is_(True),
                Reservation.status == "CONFIRMED",
                Reservation.end_at < now,
            )
            .order_by(User.last_name.asc(), User.first_name.asc())
        ).all()

        for first_name, last_name in therapist_patients:
            full_name = f"{first_name} {last_name}"
            if len(tokens) > 1 and all(_matches_word_prefix_ci(full_name, t.lower()) for t in tokens):
                _add_suggestion(full_name, "Pacjent")
            elif _matches_word_prefix_ci(full_name, active_lower):
                _add_suggestion(_compose_value(full_name), "Pacjent")
            if len(suggestions) >= limit:
                break

    if len(suggestions) < limit and not active_token.isdigit():
        norm_active = _normalize_search_token(active_token)
        for display_month, ascii_month in _POLISH_MONTH_NOMINATIVE:
            if display_month.lower().startswith(active_lower) or (
                norm_active and ascii_month.startswith(norm_active)
            ):
                _add_suggestion(_compose_value(display_month), "Miesiąc")
                if len(suggestions) >= limit:
                    break

    return suggestions[:limit]


def _build_completed_visits(
    therapist_id: int,
    search_query: str = "",
    page: int = 1,
    per_page: int | None = None,
) -> tuple[list[dict], PaginationResult]:
    """Pobiera pojedynczą stronę zakończonych wizyt terapeuty z filtrowaniem po stronie SQL."""
    now = datetime.now()
    search_filters = _build_completed_visits_search_filters(search_query)

    base_stmt = (
        db.select(Reservation)
        .join(
            TherapistSpecialization,
            Reservation.therapist_specialization_id
            == TherapistSpecialization.therapist_specialization_id,
        )
        .join(
            Specialization,
            TherapistSpecialization.specialization_id == Specialization.specialization_id,
        )
        .join(Patient, Reservation.patient_id == Patient.patient_id)
        .join(User, Patient.user_id == User.user_id)
        .where(
            TherapistSpecialization.therapist_id == therapist_id,
            Reservation.is_active.is_(True),
            Reservation.status == "CONFIRMED",
            Reservation.end_at < now,
            *search_filters,
        )
        .order_by(Reservation.start_at.desc(), Reservation.reservation_id.desc())
    )

    loader_options = (
        joinedload(Reservation.patient).joinedload(Patient.user),
        joinedload(Reservation.therapist_specialization).joinedload(
            TherapistSpecialization.specialization
        ),
        selectinload(Reservation.payments),
    )

    pagination = paginate_select(
        base_stmt=base_stmt,
        page=page,
        per_page=per_page,
        loader_options=loader_options,
        unique_results=False,
    )

    completed: list[dict] = []
    for res in pagination.items:
        paid_payment = next((p for p in res.payments if p.status == "PAID"), None)
        if paid_payment is not None:
            if paid_payment.method == "ON_SITE":
                payment_status_label = "Opłacona na miejscu"
            else:
                payment_status_label = "Opłacona online"
            payment_badge = "success"
            can_settle_on_site = False
        else:
            payment_status_label = "Do rozliczenia na miejscu"
            payment_badge = "warning"
            can_settle_on_site = True

        day_obj = res.start_at.date()
        weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
        patient_name = (
            res.patient.user.full_name
            if res.patient and res.patient.user
            else f"Pacjent #{res.patient_id}"
        )
        spec_name = (
            res.therapist_specialization.specialization.name
            if res.therapist_specialization and res.therapist_specialization.specialization
            else ""
        )

        completed.append(
            {
                "reservation_id": res.reservation_id,
                "day_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                "time_label": f"{res.start_at.strftime('%H:%M')} – {res.end_at.strftime('%H:%M')}",
                "patient_name": patient_name,
                "specialization_name": spec_name,
                "price_formatted": f"{Decimal(res.price_at_booking):.2f} PLN",
                "payment_badge": payment_badge,
                "payment_status_label": payment_status_label,
                "can_settle_on_site": can_settle_on_site,
            }
        )

    return completed, pagination


def _render_completed_visits_ajax_payload(
    therapist: Therapist,
    search_query: str,
    page: int,
    is_admin_preview: bool = False,
) -> dict[str, Any]:
    """
    Renderuje fragmenty HTML tabeli zakończonych wizyt oraz przycisków paginacji
    dla dynamicznego wyszukiwania (współdzielone przez panel terapeuty i admina).
    """
    completed_visits, completed_pagination = _build_completed_visits(
        therapist_id=therapist.therapist_id,
        search_query=search_query,
        page=page,
    )

    if is_admin_preview:
        pagination_endpoint = "admin.therapist_details"
        pagination_params = {
            "therapist_id": therapist.therapist_id,
            "tab": "completed",
            "q": search_query if search_query else None,
        }
    else:
        pagination_endpoint = "therapist.dashboard"
        pagination_params = {
            "tab": "completed",
            "q": search_query if search_query else None,
        }

    prev_html = ""
    next_html = ""
    if completed_pagination and completed_pagination.total_items > 0:
        render_prev = get_template_attribute("table_pagination.html", "render_prev_page_button")
        render_next = get_template_attribute("table_pagination.html", "render_next_page_button")
        prev_html = str(render_prev(completed_pagination, pagination_endpoint, pagination_params))
        next_html = str(render_next(completed_pagination, pagination_endpoint, pagination_params))

    results_html = render_template(
        "therapist/completed_visits_results.html",
        therapist=therapist,
        completed_visits=completed_visits,
        completed_pagination=completed_pagination,
        completed_search_query=search_query,
        is_admin_preview=is_admin_preview,
    )

    return {
        "prev_html": prev_html,
        "next_html": next_html,
        "results_html": results_html,
        "page": completed_pagination.page if completed_pagination else 1,
        "total_items": completed_pagination.total_items if completed_pagination else 0,
    }


def _build_therapist_schedule_calendar(
    therapist: Therapist,
    year: int,
    month: int,
    selected_day_str: str | None = None,
) -> dict:
    """Buduje interaktywny kalendarz grafiku pracy terapeuty na zakładce 'Mój grafik'."""
    release_expired_pending_reservations(commit=True)
    now = datetime.now()
    today = now.date()

    min_year, min_month = today.year - 1, 1
    max_year, max_month = today.year + 2, 12
    if (year, month) < (min_year, min_month):
        year, month = min_year, min_month
    elif (year, month) > (max_year, max_month):
        year, month = max_year, max_month

    can_go_prev = (year, month) > (min_year, min_month)
    can_go_next = (year, month) < (max_year, max_month)

    month_start = datetime(year, month, 1, 0, 0, 0)
    last_day_num = calendar.monthrange(year, month)[1]
    month_end = datetime(year, month, last_day_num, 23, 59, 59)

    days_off_by_date = get_days_off_map(
        month_start.date(),
        month_end.date(),
        therapist_id=therapist.therapist_id,
    )

    schedules = list(
        db.session.scalars(
            db.select(Schedule)
            .where(
                Schedule.therapist_id == therapist.therapist_id,
                Schedule.is_active.is_(True),
                Schedule.start_at >= month_start,
                Schedule.start_at <= month_end,
            )
            .order_by(Schedule.start_at.asc())
        ).all()
    )

    reservations = list(
        db.session.scalars(
            db.select(Reservation)
            .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
            .where(
                Schedule.therapist_id == therapist.therapist_id,
                _active_blocking_filter(now),
                Reservation.start_at >= month_start,
                Reservation.start_at <= month_end,
            )
            .options(
                joinedload(Reservation.patient),
                joinedload(Reservation.therapist_specialization).joinedload(
                    TherapistSpecialization.specialization
                ),
                joinedload(Reservation.payments),
            )
            .order_by(Reservation.start_at.asc())
        )
        .unique()
        .all()
    )

    schedules_by_date: dict[date, list[Schedule]] = {}
    for s in schedules:
        schedules_by_date.setdefault(s.start_at.date(), []).append(s)

    reservations_by_date: dict[date, list[Reservation]] = {}
    for r in reservations:
        reservations_by_date.setdefault(r.start_at.date(), []).append(r)

    min_slot_minutes = _get_therapist_min_slot_minutes(therapist)
    cal = calendar.Calendar(firstweekday=0)
    weeks_data: list[list[dict | None]] = []

    for week in cal.monthdatescalendar(year, month):
        week_row: list[dict | None] = []
        for day_obj in week:
            if day_obj.month != month:
                week_row.append(None)
                continue

            day_off = days_off_by_date.get(day_obj)
            day_schedules = schedules_by_date.get(day_obj, [])
            day_reservations = reservations_by_date.get(day_obj, [])
            shifts_labels = [
                f"{s.start_at.strftime('%H:%M')}–{s.end_at.strftime('%H:%M')}"
                for s in day_schedules
            ]

            if day_off is not None:
                color_status = "red"
                status_label = day_off.name
                is_clickable = False
            elif not day_schedules:
                color_status = "none"
                status_label = "Brak dyżuru"
                is_clickable = True
            else:
                free_slots = calculate_available_slots(
                    day_schedules, day_reservations, min_slot_minutes
                )
                if len(free_slots) == 0 and len(day_reservations) > 0:
                    color_status = "navy"
                    status_label = f"Brak wolnych miejsc ({len(day_reservations)})"
                    is_clickable = True
                elif len(day_reservations) > 0:
                    color_status = "blue"
                    status_label = f"Wizyty: {len(day_reservations)}"
                    is_clickable = True
                else:
                    color_status = "green"
                    status_label = "Wolny grafik"
                    is_clickable = True

            week_row.append(
                {
                    "iso": day_obj.isoformat(),
                    "day_number": day_obj.day,
                    "color_status": color_status,
                    "status_label": status_label,
                    "shifts": shifts_labels,
                    "is_clickable": is_clickable,
                }
            )
        weeks_data.append(week_row)

    selected_day_info: dict | None = None
    if selected_day_str:
        try:
            target_date = date.fromisoformat(selected_day_str)
            target_day_off = get_day_off_entry(
                target_date, therapist_id=therapist.therapist_id
            )
            if target_day_off is None:
                t_start = datetime.combine(target_date, time.min)
                t_end = datetime.combine(target_date, time.max)

                t_schedules = list(
                    db.session.scalars(
                        db.select(Schedule)
                        .where(
                            Schedule.therapist_id == therapist.therapist_id,
                            Schedule.is_active.is_(True),
                            Schedule.start_at >= t_start,
                            Schedule.start_at <= t_end,
                        )
                        .order_by(Schedule.start_at.asc())
                    ).all()
                )

                t_reservations = list(
                    db.session.scalars(
                        db.select(Reservation)
                        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
                        .where(
                            Schedule.therapist_id == therapist.therapist_id,
                            Reservation.is_active.is_(True),
                            Reservation.status == "CONFIRMED",
                            Reservation.start_at >= t_start,
                            Reservation.start_at <= t_end,
                        )
                        .options(
                            joinedload(Reservation.patient),
                            joinedload(Reservation.therapist_specialization).joinedload(
                                TherapistSpecialization.specialization
                            ),
                            joinedload(Reservation.payments),
                        )
                        .order_by(Reservation.start_at.asc())
                    )
                    .unique()
                    .all()
                )

                prev_day = target_date - timedelta(days=1)
                next_day = target_date + timedelta(days=1)
                weekday_name = POLISH_WEEKDAYS[target_date.weekday()]
                is_past = target_date < today

                selected_day_info = {
                    "iso": target_date.isoformat(),
                    "display_label": f"{weekday_name}, {target_date.strftime('%d.%m.%Y')}",
                    "shifts": [
                        f"{s.start_at.strftime('%H:%M')}–{s.end_at.strftime('%H:%M')}"
                        for s in t_schedules
                    ],
                    "reservations": t_reservations,
                    "is_past": is_past,
                    "is_holiday": False,
                    "can_cancel_day": (not is_past) and bool(t_schedules),
                    "can_go_prev_day": prev_day.year >= min_year,
                    "prev_iso": prev_day.isoformat(),
                    "prev_year": prev_day.year,
                    "prev_month": prev_day.month,
                    "can_go_next_day": next_day.year <= max_year,
                    "next_iso": next_day.isoformat(),
                    "next_year": next_day.year,
                    "next_month": next_day.month,
                }
        except ValueError:
            selected_day_info = None

    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)

    return {
        "year": year,
        "month": month,
        "month_name": POLISH_MONTHS[month],
        "can_go_prev": can_go_prev,
        "can_go_next": can_go_next,
        "prev_year": prev_year,
        "prev_month": prev_month,
        "next_year": next_year,
        "next_month": next_month,
        "weeks": weeks_data,
        "selected_day": selected_day_info,
    }


# ==============================================================================
# 1. GŁÓWNY PANEL TERAPEUTY (NADCHODZĄCE / ZAKOŃCZONE WIZYTY / MÓJ GRAFIK)
# ==============================================================================
@therapist_bp.route("/")
@login_required
@role_required("therapist")
def dashboard():
    """Główny widok panelu terapeuty z zakładkami wizyt oraz grafiku pracy."""
    therapist = current_user.therapist
    if therapist is None:
        flash("Nie znaleziono przypisanego profilu terapeuty.", "warning")
        return redirect(url_for("auth.login"))

    active_tab = request.args.get("tab", "visits").strip()
    if active_tab not in ("visits", "completed", "schedule"):
        active_tab = "visits"

    today = date.today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month
    selected_day = request.args.get("day", default=None, type=str)

    completed_search_query = request.args.get("q", default="", type=str).strip()
    completed_page = request.args.get("page", default=1, type=int)

    upcoming_week = []
    completed_visits = []
    completed_pagination = None
    calendar_data = None

    if active_tab == "visits":
        upcoming_week = _build_upcoming_two_weeks(therapist.therapist_id)
    elif active_tab == "completed":
        completed_visits, completed_pagination = _build_completed_visits(
            therapist_id=therapist.therapist_id,
            search_query=completed_search_query,
            page=completed_page,
        )
    else:
        calendar_data = _build_therapist_schedule_calendar(
            therapist=therapist,
            year=year,
            month=month,
            selected_day_str=selected_day,
        )

    return render_template(
        "therapist/dashboard.html",
        therapist=therapist,
        active_tab=active_tab,
        upcoming_week=upcoming_week,
        completed_visits=completed_visits,
        completed_pagination=completed_pagination,
        completed_search_query=completed_search_query,
        calendar_data=calendar_data,
        is_admin_preview=False,
    )


@therapist_bp.route("/completed-visits/suggestions", methods=["GET"])
@login_required
@role_required("therapist")
def completed_visits_suggestions():
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania dla zakończonych wizyt."""
    therapist = current_user.therapist
    if therapist is None:
        return jsonify({"suggestions": []}), 404

    q = request.args.get("q", default="", type=str)
    suggestions = _get_completed_visits_suggestions(
        therapist_id=therapist.therapist_id,
        raw_query=q,
        limit=3,
    )
    return jsonify({"suggestions": suggestions})


@therapist_bp.route("/completed-visits/search", methods=["GET"])
@login_required
@role_required("therapist")
def completed_visits_search():
    """Dynamicznie zwraca przefiltrowaną tabelę zakończonych wizyt oraz paginację (AJAX)."""
    therapist = current_user.therapist
    if therapist is None:
        return jsonify({"error": "Brak profilu terapeuty."}), 404

    q = request.args.get("q", default="", type=str).strip()
    page = request.args.get("page", default=1, type=int)

    payload = _render_completed_visits_ajax_payload(
        therapist=therapist,
        search_query=q,
        page=page,
        is_admin_preview=False,
    )
    return jsonify(payload)


# ==============================================================================
# 2. ZARZĄDZANIE GRAFIKIEM PRACY TERAPEUTY
# ==============================================================================
@therapist_bp.route("/schedule/manage", methods=["GET", "POST"])
@login_required
@role_required("therapist")
def manage_schedule():
    """Widok dodawania, wydłużania i czyszczenia godzin pracy terapeuty."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    today = date.today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month

    today_constraints = get_today_schedule_constraints()
    hour_choices = get_hour_choices()

    form = ManageScheduleForm()
    form.start_hour.choices = hour_choices[:-1]
    form.end_hour.choices = hour_choices[1:]

    if request.method == "GET":
        default_start = CLINIC_SCHEDULE_TABLE["default_shift_start_hour"]
        prefill_day = request.args.get("day", "").strip()
        if prefill_day:
            try:
                parsed_prefill = date.fromisoformat(prefill_day)
                if parsed_prefill > today or (
                    parsed_prefill == today and today_constraints["can_schedule_today"]
                ):
                    form.selected_dates.data = prefill_day
                    if parsed_prefill == today:
                        default_start = max(
                            default_start, today_constraints["earliest_today_start_hour"]
                        )
            except ValueError:
                pass

        form.start_hour.data = default_start
        form.end_hour.data = max(
            default_start + 1, CLINIC_SCHEDULE_TABLE["default_shift_end_hour"]
        )

    if form.validate_on_submit():
        parsed_dates = form.parse_selected_dates()
        action = request.form.get("action", "save").strip()

        try:
            if action == "clear":
                success, message = clear_therapist_schedule_for_days(
                    therapist_id=therapist.therapist_id,
                    selected_dates=parsed_dates,
                )
            else:
                success, message = save_therapist_schedule_for_days(
                    therapist_id=therapist.therapist_id,
                    selected_dates=parsed_dates,
                    start_hour=form.start_hour.data,
                    end_hour=form.end_hour.data,
                )

            if success:
                flash(message, "success")
                first_day = min(parsed_dates)
                return redirect(
                    url_for(
                        "therapist.dashboard",
                        tab="schedule",
                        year=first_day.year,
                        month=first_day.month,
                        day=first_day.isoformat(),
                    )
                )
            flash(message, "danger")
        except SQLAlchemyError:
            db.session.rollback()
            flash("Błąd bazy danych podczas zapisywania grafiku.", "danger")

    calendar_data = build_therapist_month_calendar(
        therapist=therapist,
        year=year,
        month=month,
    )

    return render_template(
        "therapist/manage_schedule.html",
        therapist=therapist,
        form=form,
        calendar_data=calendar_data,
        schedule_rules=CLINIC_SCHEDULE_TABLE,
        today_constraints=today_constraints,
        is_admin_preview=False,
    )


# ==============================================================================
# 3. ODWOŁANIE WIZYTY, ODWOŁANIE CAŁEGO DNIA I PRZEŁOŻENIE WIZYTY
# ==============================================================================
@therapist_bp.route("/reservations/<int:reservation_id>/cancel", methods=["POST"])
@login_required
@role_required("therapist")
def cancel_reservation_route(reservation_id: int):
    """Odwołuje pojedynczą wizytę pacjenta przez terapeutę (z pełnym zwrotem środków)."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    return_tab = request.form.get("return_tab", "visits").strip()
    work_date_str = request.form.get("work_date", "").strip()

    try:
        reservation = db.session.scalars(
            db.select(Reservation)
            .join(
                TherapistSpecialization,
                Reservation.therapist_specialization_id
                == TherapistSpecialization.therapist_specialization_id,
            )
            .where(
                Reservation.reservation_id == reservation_id,
                TherapistSpecialization.therapist_id == therapist.therapist_id,
                Reservation.is_active.is_(True),
                Reservation.status == "CONFIRMED",
            )
            .with_for_update()
        ).first()

        if reservation is None:
            flash("Nie znaleziono aktywnej wizyty do odwołania.", "warning")
        else:
            visit_label = (
                f"{reservation.start_at.strftime('%d.%m.%Y')} "
                f"({reservation.start_at.strftime('%H:%M')}–{reservation.end_at.strftime('%H:%M')})"
            )
            reason = (
                f"Odwołano przez terapeutę ({therapist.user.full_name}) — termin {visit_label}."
            )
            was_refunded, refund_amount = refund_reservation_if_paid(
                reservation=reservation,
                cancellation_reason=reason,
                force_refund=True,
            )
            spec_name = (
                reservation.therapist_specialization.specialization.name
                if reservation.therapist_specialization
                and reservation.therapist_specialization.specialization
                else "Konsultacja"
            )
            refund_note = (
                f" Na Twoje wirtualne konto zwrócono {refund_amount:.2f} PLN."
                if was_refunded
                else ""
            )
            if reservation.patient and reservation.patient.user_id:
                create_notification(
                    user_id=reservation.patient.user_id,
                    category="CANCELLED",
                    title=f"Wizyta odwołana przez terapeutę ({spec_name})",
                    message=(
                        f"Wizyta w dniu {visit_label} u specjalisty {therapist.user.full_name} "
                        f"została odwołana.{refund_note}"
                    ),
                )
            db.session.commit()

            if was_refunded:
                flash(
                    f"Odwołano wizytę ({visit_label}). Pacjent otrzymał pełny zwrot {refund_amount:.2f} PLN.",
                    "info",
                )
            else:
                flash(f"Odwołano wizytę ({visit_label}).", "info")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas odwoływania wizyty.", "danger")

    if return_tab == "schedule" and work_date_str:
        try:
            d_obj = date.fromisoformat(work_date_str)
            return redirect(
                url_for(
                    "therapist.dashboard",
                    tab="schedule",
                    year=d_obj.year,
                    month=d_obj.month,
                    day=work_date_str,
                )
            )
        except ValueError:
            pass

    return redirect(url_for("therapist.dashboard", tab="visits"))


@therapist_bp.route("/schedule/cancel-day", methods=["POST"])
@login_required
@role_required("therapist")
def cancel_day_route():
    """Odwołuje cały dzień pracy terapeuty wraz ze wszystkimi zaplanowanymi wizytami."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    work_date_str = request.form.get("work_date", "").strip()
    try:
        target_date = date.fromisoformat(work_date_str)
    except ValueError:
        flash("Nieprawidłowa data dnia do odwołania.", "danger")
        return redirect(url_for("therapist.dashboard", tab="schedule"))

    if target_date < date.today():
        flash("Nie można odwołać dnia, który już minął.", "danger")
        return redirect(
            url_for(
                "therapist.dashboard",
                tab="schedule",
                year=target_date.year,
                month=target_date.month,
                day=target_date.isoformat(),
            )
        )

    try:
        day_start = datetime.combine(target_date, time.min)
        day_end = datetime.combine(target_date, time.max)

        schedules = db.session.scalars(
            db.select(Schedule)
            .where(
                Schedule.therapist_id == therapist.therapist_id,
                Schedule.is_active.is_(True),
                Schedule.start_at >= day_start,
                Schedule.start_at <= day_end,
            )
            .with_for_update()
        ).all()

        reservations = db.session.scalars(
            db.select(Reservation)
            .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
            .where(
                Schedule.therapist_id == therapist.therapist_id,
                Reservation.is_active.is_(True),
                Reservation.status.in_(["CONFIRMED", "PENDING"]),
                Reservation.start_at >= day_start,
                Reservation.start_at <= day_end,
            )
            .with_for_update()
        ).all()

        cancelled_count = 0
        for res in reservations:
            if res.status == "PENDING":
                res.status = "CANCELLED"
                res.is_active = False
                res.hold_expires_at = None
                res.cancelled_at = datetime.now()
                res.cancellation_reason = (
                    f"Odwołano cały dzień pracy terapeuty ({target_date.strftime('%d.%m.%Y')})."
                )
            else:
                reason = (
                    f"Odwołano cały dzień pracy terapeuty ({therapist.user.full_name}) "
                    f"w dniu {target_date.strftime('%d.%m.%Y')}."
                )
                was_refunded, refund_amount = refund_reservation_if_paid(
                    reservation=res,
                    cancellation_reason=reason,
                    force_refund=True,
                )
                if res.patient and res.patient.user_id:
                    visit_time = f"{res.start_at.strftime('%H:%M')}–{res.end_at.strftime('%H:%M')}"
                    refund_note = (
                        f" Na saldo zwrócono {refund_amount:.2f} PLN."
                        if was_refunded
                        else ""
                    )
                    create_notification(
                        user_id=res.patient.user_id,
                        category="CANCELLED",
                        title="Odwołany dzień pracy terapeuty",
                        message=(
                            f"Twoja wizyta w dniu {target_date.strftime('%d.%m.%Y')} ({visit_time}) "
                            f"u specjalisty {therapist.user.full_name} została odwołana.{refund_note}"
                        ),
                    )
            cancelled_count += 1

        for sch in schedules:
            sch.is_active = False

        db.session.commit()
        flash(
            f"Odwołano dyżur w dniu {target_date.strftime('%d.%m.%Y')} "
            f"(anulowano wizyt: {cancelled_count}).",
            "info",
        )
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas odwoływania dnia pracy.", "danger")

    return redirect(
        url_for(
            "therapist.dashboard",
            tab="schedule",
            year=target_date.year,
            month=target_date.month,
            day=target_date.isoformat(),
        )
    )


@therapist_bp.route("/reservations/<int:reservation_id>/reschedule", methods=["GET", "POST"])
@login_required
@role_required("therapist")
def reschedule_reservation_route(reservation_id: int):
    """Podstrona przełożenia potwierdzonej wizyty pacjenta w panelu terapeuty."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        work_date_str = request.form.get("work_date", "").strip()
        start_time_str = request.form.get("start_time", "").strip()

        try:
            ok, msg = reschedule_confirmed_reservation(
                reservation_id=reservation_id,
                new_work_date_str=work_date_str,
                new_start_time_str=start_time_str,
                therapist_id=therapist.therapist_id,
            )
            if ok:
                flash(msg, "success")
                return redirect(url_for("therapist.dashboard", tab="visits"))
            flash(msg, "danger")
        except SQLAlchemyError:
            db.session.rollback()
            flash(
                "Wystąpił błąd bazy danych podczas przekładania wizyty. Dotychczasowy termin pozostał bez zmian.",
                "danger",
            )

        return redirect(
            url_for(
                "therapist.reschedule_reservation_route",
                reservation_id=reservation_id,
                day=work_date_str or None,
            )
        )

    now = datetime.now()
    reservation = (
        db.session.scalars(
            db.select(Reservation)
            .join(
                TherapistSpecialization,
                Reservation.therapist_specialization_id
                == TherapistSpecialization.therapist_specialization_id,
            )
            .where(
                Reservation.reservation_id == reservation_id,
                TherapistSpecialization.therapist_id == therapist.therapist_id,
                Reservation.is_active.is_(True),
                Reservation.status == "CONFIRMED",
            )
            .options(
                joinedload(Reservation.patient),
                joinedload(Reservation.therapist_specialization).joinedload(
                    TherapistSpecialization.specialization
                ),
                joinedload(Reservation.payments),
            )
        )
        .unique()
        .first()
    )

    if reservation is None or reservation.start_at <= now:
        flash("Nie znaleziono aktywnej nadchodzącej wizyty do przełożenia.", "warning")
        return redirect(url_for("therapist.dashboard", tab="visits"))

    specialization = reservation.therapist_specialization.specialization
    year = request.args.get("year", default=reservation.start_at.year, type=int)
    month = request.args.get("month", default=reservation.start_at.month, type=int)
    if not (1 <= month <= 12):
        month = reservation.start_at.month
    selected_day = request.args.get("day", default=None, type=str)

    calendar_data = build_patient_booking_calendar(
        therapist=therapist,
        specialization=specialization,
        year=year,
        month=month,
        selected_day_str=selected_day,
        exclude_reservation_id=reservation.reservation_id,
    )

    paid_online = any(p.status == "PAID" for p in reservation.payments)
    weekday_name = POLISH_WEEKDAYS[reservation.start_at.weekday()]
    patient_name = (
        reservation.patient.user.full_name
        if reservation.patient and reservation.patient.user
        else f"Pacjent #{reservation.patient_id}"
    )

    visit_info = {
        "reservation_id": reservation.reservation_id,
        "day_label": f"{weekday_name}, {reservation.start_at.strftime('%d.%m.%Y')}",
        "time_label": f"{reservation.start_at.strftime('%H:%M')} – {reservation.end_at.strftime('%H:%M')}",
        "current_date_iso": reservation.start_at.date().isoformat(),
        "current_start_str": reservation.start_at.strftime("%H:%M"),
        "patient_name": patient_name,
        "specialization_name": specialization.name,
        "price_formatted": f"{Decimal(reservation.price_at_booking):.2f} PLN",
        "payment_badge": "Opłacono online" if paid_online else "Płatność na miejscu",
    }

    return render_template(
        "therapist/reschedule.html",
        therapist=therapist,
        visit=visit_info,
        calendar_data=calendar_data,
        calendar_ui=CALENDAR_UI_TABLE,
        is_admin_preview=False,
    )


# ==============================================================================
# 4. ROZLICZANIE PŁATNOŚCI NA MIEJSCU PO ZAKOŃCZONEJ WIZYCIE
# ==============================================================================
@therapist_bp.route("/reservations/<int:reservation_id>/settle-onsite", methods=["POST"])
@login_required
@role_required("therapist")
def settle_onsite_route(reservation_id: int):
    """Potwierdza uregulowanie przez pacjenta płatności gotówką/kartą w gabinecie."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    now = datetime.now()
    try:
        reservation = db.session.scalars(
            db.select(Reservation)
            .join(
                TherapistSpecialization,
                Reservation.therapist_specialization_id
                == TherapistSpecialization.therapist_specialization_id,
            )
            .where(
                Reservation.reservation_id == reservation_id,
                TherapistSpecialization.therapist_id == therapist.therapist_id,
                Reservation.is_active.is_(True),
                Reservation.status == "CONFIRMED",
            )
            .with_for_update()
        ).first()

        if reservation is None or reservation.end_at >= now:
            flash("Nie znaleziono zakończonej wizyty do rozliczenia.", "warning")
            return redirect(url_for("therapist.dashboard", tab="completed"))

        already_paid = any(p.status == "PAID" for p in reservation.payments)
        if already_paid:
            flash("Ta wizyta została już wcześniej oznaczona jako opłacona.", "info")
            return redirect(url_for("therapist.dashboard", tab="completed"))

        amount = Decimal(reservation.price_at_booking or Decimal("0.00"))
        existing_onsite = next(
            (p for p in reservation.payments if p.method == "ON_SITE" and p.is_active),
            None,
        )
        if existing_onsite is not None:
            existing_onsite.status = "PAID"
            existing_onsite.paid_at = now
        else:
            db.session.add(
                Payment(
                    reservation_id=reservation.reservation_id,
                    amount=amount,
                    method="ON_SITE",
                    status="PAID",
                    paid_at=now,
                    is_active=True,
                )
            )

        if hasattr(therapist, "balance") and therapist.balance is not None:
            therapist.balance = Decimal(therapist.balance) + amount

        db.session.commit()
        flash(f"Potwierdzono przyjęcie wpłaty na miejscu ({amount:.2f} PLN).", "success")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas potwierdzania wpłaty.", "danger")

    return_q = request.form.get("q", "").strip()
    return_page = request.form.get("page", type=int)

    return redirect(
        url_for(
            "therapist.dashboard",
            tab="completed",
            q=return_q or None,
            page=return_page if return_page and return_page > 1 else None,
        )
    )


# ==============================================================================
# 5. PROFIL TERAPEUTY (PODGLĄD I EDYCJA DANYCH KONTAKTOWYCH ORAZ AVATARA)
# ==============================================================================
@therapist_bp.route("/profile", methods=["GET", "POST"])
@login_required
@role_required("therapist")
def profile():
    """Profil terapeuty z podglądem specjalizacji oraz edycją danych kontaktowych."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        raw_phone = request.form.get("phone_number", "").strip()
        raw_bio = request.form.get("bio", "").strip()

        if raw_phone:
            if not PHONE_PATTERN.match(raw_phone):
                flash(
                    "Nieprawidłowy format numeru telefonu (użyj 7–20 cyfr, opcjonalnie ze znakiem + lub spacjami).",
                    "danger",
                )
                return redirect(url_for("therapist.profile", edit="1"))
            cleaned_phone = raw_phone
        else:
            cleaned_phone = None

        try:
            if hasattr(therapist, "phone_number"):
                therapist.phone_number = cleaned_phone
            if hasattr(therapist, "bio"):
                therapist.bio = raw_bio or None
            db.session.commit()
            flash("Zapisano zmiany w profilu terapeuty.", "success")
            return redirect(url_for("therapist.profile"))
        except SQLAlchemyError:
            db.session.rollback()
            flash("Wystąpił błąd bazy danych podczas zapisywania profilu.", "danger")
            return redirect(url_for("therapist.profile", edit="1"))

    active_specializations = []
    for link in therapist.therapist_specializations:
        if link.is_active and link.specialization and link.specialization.is_active:
            cfg = get_specialization_config(link.specialization.name)
            active_specializations.append(
                {
                    "specialization_id": link.specialization.specialization_id,
                    "name": link.specialization.name,
                    "price": f"{Decimal(link.price):.2f} PLN",
                    "duration_minutes": cfg["duration_minutes"],
                }
            )

    wallet_balance = (
        f"{Decimal(therapist.balance):.2f}"
        if hasattr(therapist, "balance") and therapist.balance is not None
        else "0.00"
    )
    start_in_edit_mode = request.args.get("edit") == "1"
    avatar_version = _get_therapist_avatar_version(therapist.therapist_id)

    return render_template(
        "therapist/profile.html",
        therapist=therapist,
        user=therapist.user,
        active_specializations=active_specializations,
        wallet_balance=wallet_balance,
        start_in_edit_mode=start_in_edit_mode,
        avatar_version=avatar_version,
    )


@therapist_bp.route("/profile/avatar", methods=["POST"])
@login_required
@role_required("therapist")
def upload_avatar():
    """Wgrywa lub podmienia zdjęcie profilowe zalogowanego terapeuty."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    avatar_file = request.files.get("avatar_file")
    ok, message = _save_therapist_avatar_file(avatar_file, therapist.therapist_id)
    flash(message, "success" if ok else "danger")
    return redirect(url_for("therapist.profile"))


@therapist_bp.route("/profile/avatar/delete", methods=["POST"])
@login_required
@role_required("therapist")
def delete_avatar():
    """Usuwa zdjęcie profilowe zalogowanego terapeuty."""
    therapist = current_user.therapist
    if therapist is None:
        return redirect(url_for("auth.login"))

    target_path = _get_therapist_avatar_path(therapist.therapist_id)
    try:
        if os.path.isfile(target_path):
            os.remove(target_path)
            flash("Zdjęcie profilowe zostało usunięte.", "info")
        else:
            flash("Nie masz obecnie ustawionego zdjęcia profilowego.", "warning")
    except OSError:
        flash("Wystąpił błąd podczas usuwania zdjęcia z serwera.", "danger")

    return redirect(url_for("therapist.profile"))