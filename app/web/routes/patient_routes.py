from datetime import date, datetime
from decimal import Decimal
import inspect
import math
import os
import re

from flask import (
    Blueprint,
    current_app,
    flash,
    get_template_attribute,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from app.clinic_settings import (
    CLINIC_SCHEDULE_TABLE,
    PAYMENT_SIMULATION_TABLE,
    SPECIALIZATIONS_TABLE,
    get_specialization_config,
)
from app.database import db
from app.database.models import (
    Patient,
    Reservation,
    Schedule,
    Specialization,
    Therapist,
    TherapistSpecialization,
)
from app.web import role_required
from app.web.services import pagination_service
from app.web.services.booking_service import (
    build_patient_booking_calendar,
    cancel_own_pending_reservation,
    cancel_patient_confirmed_visit,
    create_pending_reservation_hold,
    get_patient_dashboard_data,
    get_therapists_for_specialization,
    reschedule_confirmed_reservation,
)
from app.web.services.notification_service import create_notification
from app.web.services.payment_service import (
    create_payment_verification_code,
    ensure_patient_wallet_ready,
    get_patient_wallet_transactions,
    process_reservation_payment,
)
from app.web.services.schedule_service import POLISH_WEEKDAYS
from app.web.services.staff_service import get_active_specializations, get_therapist_by_id

try:
    from app.clinic_settings import CALENDAR_UI_TABLE
except ImportError:
    CALENDAR_UI_TABLE = {}

patient_bp = Blueprint("patient", __name__, url_prefix="/patient")

PHONE_PATTERN = re.compile(r"^[+\d\s\-()]{7,20}$")

_POLISH_MONTHS: tuple[tuple[str, str, str], ...] = (
    ("01", "Styczeń", "stycznia"),
    ("02", "Luty", "lutego"),
    ("03", "Marzec", "marca"),
    ("04", "Kwiecień", "kwietnia"),
    ("05", "Maj", "maja"),
    ("06", "Czerwiec", "czerwca"),
    ("07", "Lipiec", "lipca"),
    ("08", "Sierpień", "sierpnia"),
    ("09", "Wrzesień", "września"),
    ("10", "Październik", "października"),
    ("11", "Listopad", "listopada"),
    ("12", "Grudzień", "grudnia"),
)


# ==============================================================================
# FUNKCJE POMOCNICZE (KONTEKST PACJENTA, POWIADOMIENIA, FILTROWANIE TRANSAKCJI)
# ==============================================================================
def _resolve_patient_for_view() -> Patient | None:
    """
    Zwraca profil zalogowanego pacjenta.
    W trybie podglądu administratora zwraca pacjenta wybranego na liście pacjentów
    (zapisanego w sesji lub przekazanego w parametrze ?patient_id=).
    """
    if not current_user.is_authenticated:
        return None

    if current_user.is_patient and current_user.patient is not None:
        return current_user.patient

    if current_user.is_admin:
        requested_id = request.args.get("patient_id", type=int)
        if requested_id:
            selected_patient = db.session.scalars(
                db.select(Patient)
                .where(Patient.patient_id == requested_id, Patient.is_active.is_(True))
                .options(joinedload(Patient.user))
            ).first()
            if selected_patient is not None:
                session["admin_preview_patient_id"] = selected_patient.patient_id
                return selected_patient

        session_patient_id = session.get("admin_preview_patient_id")
        if session_patient_id:
            session_patient = db.session.scalars(
                db.select(Patient)
                .where(Patient.patient_id == int(session_patient_id), Patient.is_active.is_(True))
                .options(joinedload(Patient.user))
            ).first()
            if session_patient is not None:
                return session_patient

        fallback_patient = db.session.scalars(
            db.select(Patient)
            .where(Patient.is_active.is_(True))
            .options(joinedload(Patient.user))
            .order_by(Patient.patient_id.asc())
        ).first()
        if fallback_patient is not None:
            session["admin_preview_patient_id"] = fallback_patient.patient_id
        return fallback_patient

    return None


def _guard_admin_readonly(redirect_endpoint: str, **redirect_kwargs):
    """Blokuje operacje zapisu (POST), gdy administrator przegląda panel pacjenta."""
    if current_user.is_authenticated and current_user.is_admin:
        flash("Tryb podglądu administratora jest tylko do odczytu.", "info")
        return redirect(url_for(redirect_endpoint, **redirect_kwargs))
    return None


def _notify_therapist_about_new_booking(patient: Patient, reservation_id: int) -> None:
    """Wysyła powiadomienie do terapeuty po potwierdzeniu nowej wizyty przez pacjenta."""
    try:
        res = (
            db.session.scalars(
                db.select(Reservation)
                .where(Reservation.reservation_id == reservation_id)
                .options(
                    joinedload(Reservation.therapist_specialization).joinedload(
                        TherapistSpecialization.specialization
                    ),
                    joinedload(Reservation.therapist_specialization).joinedload(
                        TherapistSpecialization.therapist
                    ),
                    joinedload(Reservation.payments),
                )
            )
            .unique()
            .first()
        )
        if res is None or res.status != "CONFIRMED" or not res.therapist_specialization:
            return

        therapist = res.therapist_specialization.therapist
        specialization = res.therapist_specialization.specialization
        if not therapist or not therapist.user_id:
            return

        paid_online = any(p.status == "PAID" for p in res.payments)
        payment_note = (
            f"opłacono online ({Decimal(res.price_at_booking):.2f} PLN)"
            if paid_online
            else "płatność na miejscu w gabinecie"
        )
        visit_label = (
            f"{res.start_at.strftime('%d.%m.%Y')} "
            f"({res.start_at.strftime('%H:%M')}–{res.end_at.strftime('%H:%M')})"
        )
        patient_name = (
            patient.user.full_name
            if patient.user
            else f"Pacjent #{patient.patient_id}"
        )
        spec_name = specialization.name if specialization else "Konsultacja"

        create_notification(
            user_id=therapist.user_id,
            category="NEW_BOOKING",
            title=f"Nowa wizyta: {spec_name}",
            message=(
                f"Pacjent {patient_name} umówił wizytę w dniu {visit_label} "
                f"({payment_note})."
            ),
            commit=True,
        )
    except SQLAlchemyError:
        db.session.rollback()


def _matches_word_prefix_ci(text: str, query_lower: str) -> bool:
    """Sprawdza bez rozróżniania wielkości liter, czy dowolne słowo w tekście zaczyna się od frazy."""
    if not text or not query_lower:
        return False
    lower_text = text.lower()
    if lower_text.startswith(query_lower):
        return True
    return any(word.startswith(query_lower) for word in lower_text.split())


def _extract_tx_date_str(created_at_label: str) -> str:
    """Wyciąga samą datę DD.MM.YYYY z etykiety 'DD.MM.YYYY HH:MM'."""
    if not created_at_label:
        return ""
    return created_at_label.split()[0].rstrip(",").strip()


def _tx_month_names(created_at_label: str) -> tuple[str, str] | None:
    """Zwraca polską nazwę miesiąca (mianownik, dopełniacz) na podstawie daty DD.MM.YYYY."""
    date_part = _extract_tx_date_str(created_at_label)
    parts = date_part.split(".")
    if len(parts) >= 2:
        month_code = parts[1].zfill(2)
        for code, nom, gen in _POLISH_MONTHS:
            if code == month_code:
                return nom, gen
    return None


def _paginate_sequence(items: list[dict], page: int, per_page: int | None = None):
    """Stronicuje listę słowników w sposób zgodny z szablonem table_pagination.html."""
    paginate_list_fn = getattr(pagination_service, "paginate_list", None)
    if callable(paginate_list_fn):
        return paginate_list_fn(items=items, page=page, per_page=per_page)

    if per_page is None:
        get_per_page_fn = getattr(pagination_service, "get_per_page", None)
        per_page = (
            int(get_per_page_fn())
            if callable(get_per_page_fn)
            else int(getattr(pagination_service, "DEFAULT_PER_PAGE", 10))
        )

    per_page = max(1, int(per_page))
    total_items = len(items)
    total_pages = max(1, math.ceil(total_items / per_page))
    safe_page = max(1, min(int(page or 1), total_pages))
    start_idx = (safe_page - 1) * per_page
    page_items = items[start_idx : start_idx + per_page]

    pagination_cls = pagination_service.PaginationResult
    sig_params = inspect.signature(pagination_cls).parameters
    candidate_kwargs: dict[str, object] = {
        "items": page_items,
        "page": safe_page,
        "per_page": per_page,
        "total_items": total_items,
        "total_pages": total_pages,
        "has_prev": safe_page > 1,
        "has_next": safe_page < total_pages,
        "prev_page": safe_page - 1 if safe_page > 1 else None,
        "next_page": safe_page + 1 if safe_page < total_pages else None,
    }
    return pagination_cls(**{k: v for k, v in candidate_kwargs.items() if k in sig_params})


def _filter_patient_transactions(transactions: list[dict], search_query: str) -> list[dict]:
    """Filtruje historię transakcji pacjenta po każdym wpisanym wyrazie."""
    clean_query = (search_query or "").strip()
    if not clean_query:
        return transactions

    tokens = [t.lower() for t in clean_query.split() if t.strip()]
    filtered: list[dict] = []

    for tx in transactions:
        created_label = str(tx.get("created_at_label") or "")
        visit_info = str(tx.get("visit_info") or "")
        amount_fmt = str(tx.get("amount_formatted") or "")
        month_pair = _tx_month_names(created_label)

        searchable_blob = " ".join(
            part
            for part in (
                created_label,
                f"{month_pair[0]} {month_pair[1]}" if month_pair else "",
                str(tx.get("type_label") or ""),
                "" if visit_info == "—" else visit_info,
                str(tx.get("description") or ""),
                str(tx.get("status_label") or ""),
                amount_fmt,
                amount_fmt.replace(".", ","),
                str(tx.get("balance_after_formatted") or ""),
            )
            if part
        ).lower()

        if all(token in searchable_blob for token in tokens):
            filtered.append(tx)

    return filtered


def _build_patient_transactions_page(
    patient_id: int,
    search_query: str = "",
    page: int = 1,
    per_page: int | None = None,
):
    """Pobiera przefiltrowaną i ostronicowaną historię transakcji pacjenta."""
    all_transactions = get_patient_wallet_transactions(patient_id)
    filtered_transactions = _filter_patient_transactions(all_transactions, search_query)
    pagination = _paginate_sequence(filtered_transactions, page=page, per_page=per_page)
    return list(pagination.items), pagination


def _get_patient_transactions_suggestions(
    patient_id: int,
    raw_query: str = "",
    limit: int = 3,
) -> list[dict[str, str]]:
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania w historii transakcji pacjenta."""
    transactions = get_patient_wallet_transactions(patient_id)
    if not transactions:
        return []

    clean_query = (raw_query or "").strip()
    suggestions: list[dict[str, str]] = []
    seen_values: set[str] = set()

    def _add_suggestion(value: str, category: str) -> None:
        clean_val = (value or "").strip()
        if not clean_val or clean_val == "—":
            return
        key = clean_val.lower()
        if key in seen_values or len(suggestions) >= limit:
            return
        seen_values.add(key)
        suggestions.append({"value": clean_val, "category": category})

    if not clean_query:
        for tx in transactions:
            _add_suggestion(str(tx.get("type_label") or ""), "Rodzaj operacji")
            if len(suggestions) >= 2:
                break
        for tx in transactions:
            visit_val = str(tx.get("visit_info") or "")
            if visit_val and visit_val != "—":
                _add_suggestion(visit_val, "Wizyta")
            if len(suggestions) >= limit:
                break
        if len(suggestions) < limit:
            for tx in transactions:
                date_val = _extract_tx_date_str(str(tx.get("created_at_label") or ""))
                if date_val:
                    _add_suggestion(date_val, "Data")
                if len(suggestions) >= limit:
                    break
        return suggestions[:limit]

    tokens = clean_query.split()
    prefix_str = " ".join(tokens[:-1]).strip()
    active_token = tokens[-1]
    active_lower = active_token.lower()
    active_norm_comma = active_lower.replace(",", ".")

    def _compose_value(completed_token: str) -> str:
        return f"{prefix_str} {completed_token}".strip() if prefix_str else completed_token

    for tx in transactions:
        type_val = str(tx.get("type_label") or "")
        if _matches_word_prefix_ci(type_val, active_lower):
            _add_suggestion(_compose_value(type_val), "Rodzaj operacji")
        if len(suggestions) >= limit:
            break

    if len(suggestions) < limit:
        for tx in transactions:
            visit_val = str(tx.get("visit_info") or "")
            if visit_val and visit_val != "—" and _matches_word_prefix_ci(visit_val, active_lower):
                _add_suggestion(_compose_value(visit_val), "Wizyta")
            if len(suggestions) >= limit:
                break

    if len(suggestions) < limit:
        for tx in transactions:
            status_val = str(tx.get("status_label") or "")
            if _matches_word_prefix_ci(status_val, active_lower):
                _add_suggestion(_compose_value(status_val), "Status")
            if len(suggestions) >= limit:
                break

    if len(suggestions) < limit:
        for tx in transactions:
            created_val = str(tx.get("created_at_label") or "")
            date_val = _extract_tx_date_str(created_val)
            if date_val and date_val.lower().startswith(active_lower):
                _add_suggestion(_compose_value(date_val), "Data")
            month_pair = _tx_month_names(created_val)
            if month_pair and (
                month_pair[0].lower().startswith(active_lower)
                or month_pair[1].lower().startswith(active_lower)
            ):
                _add_suggestion(_compose_value(month_pair[0]), "Miesiąc")
            if len(suggestions) >= limit:
                break

    if len(suggestions) < limit:
        for tx in transactions:
            amount_val = str(tx.get("amount_formatted") or "")
            stripped_amount = amount_val.lstrip("+-")
            if amount_val.lower().startswith(active_norm_comma) or stripped_amount.lower().startswith(
                active_norm_comma
            ):
                _add_suggestion(_compose_value(amount_val), "Kwota")
            if len(suggestions) >= limit:
                break

    return suggestions[:limit]


def _render_patient_transactions_ajax_payload(
    patient: Patient,
    search_query: str,
    page: int,
) -> dict[str, object]:
    """Renderuje fragmenty HTML tabeli transakcji pacjenta oraz paginacji dla AJAX."""
    transactions, tx_pagination = _build_patient_transactions_page(
        patient_id=patient.patient_id,
        search_query=search_query,
        page=page,
    )

    is_admin_view = bool(current_user.is_authenticated and current_user.is_admin)
    pagination_params = {
        "patient_id": patient.patient_id if is_admin_view else None,
        "q": search_query if search_query else None,
    }

    prev_html = ""
    next_html = ""
    if tx_pagination and tx_pagination.total_items > 0:
        render_prev = get_template_attribute("table_pagination.html", "render_prev_page_button")
        render_next = get_template_attribute("table_pagination.html", "render_next_page_button")
        prev_html = str(render_prev(tx_pagination, "patient.profile", pagination_params))
        next_html = str(render_next(tx_pagination, "patient.profile", pagination_params))

    results_html = render_template(
        "patient/transaction_history_results.html",
        patient=patient,
        transactions=transactions,
        tx_pagination=tx_pagination,
        tx_search_query=search_query,
    )

    return {
        "prev_html": prev_html,
        "next_html": next_html,
        "results_html": results_html,
        "page": tx_pagination.page if tx_pagination else 1,
        "total_items": tx_pagination.total_items if tx_pagination else 0,
    }


# ==============================================================================
# 1. GŁÓWNY PANEL PACJENTA (NADCHODZĄCE WIZYTY, BLOKADY 15 MIN)
# ==============================================================================
@patient_bp.route("/")
@login_required
@role_required("patient", "admin")
def dashboard():
    """Główny widok panelu pacjenta z listą nadchodzących wizyt i oczekujących płatności."""
    patient = _resolve_patient_for_view()
    if patient is None:
        flash("Nie znaleziono aktywnego profilu pacjenta w bazie danych.", "warning")
        return redirect(url_for("admin.dashboard" if current_user.is_admin else "auth.login"))

    ensure_patient_wallet_ready(patient.patient_id)
    dashboard_data = get_patient_dashboard_data(patient.patient_id)

    return render_template(
        "patient/dashboard.html",
        patient=patient,
        confirmed_visits=dashboard_data.get("confirmed_visits", []),
        pending_holds=dashboard_data.get("pending_holds", []),
        cancelled_by_clinic=dashboard_data.get("cancelled_by_clinic", []),
    )


# ==============================================================================
# 2. ZAPISY NA WIZYTĘ — WYBÓR SPECJALIZACJI I TERAPEUTY (RÓWNIEŻ DLA GOŚCI)
# ==============================================================================
@patient_bp.route("/book")
def book_select():
    """Krok 1 zapisów / sprawdzania terminów: wybór specjalizacji oraz dostępnego terapeuty."""
    patient = None
    if current_user.is_authenticated:
        if not (current_user.is_patient or current_user.is_admin):
            return redirect(url_for("therapist.dashboard" if current_user.is_therapist else "root_index"))

        patient = _resolve_patient_for_view()
        if patient is None:
            flash("Nie znaleziono aktywnego profilu pacjenta.", "warning")
            return redirect(url_for("admin.dashboard" if current_user.is_admin else "auth.login"))

        ensure_patient_wallet_ready(patient.patient_id)

    specializations = get_active_specializations()
    selected_spec_id = request.args.get("specialization_id", type=int)
    selected_specialization = None
    therapists_for_spec: list[dict] = []

    if selected_spec_id is not None:
        selected_specialization = db.session.get(Specialization, selected_spec_id)
        if selected_specialization is not None and selected_specialization.is_active:
            therapists_for_spec = get_therapists_for_specialization(selected_spec_id)
        else:
            selected_specialization = None

    return render_template(
        "patient/book_select.html",
        patient=patient,
        specializations=specializations,
        selected_specialization=selected_specialization,
        therapists_list=therapists_for_spec,
        specializations_table=SPECIALIZATIONS_TABLE,
    )


# ==============================================================================
# 3. ZAPISY NA WIZYTĘ — KALENDARZ DOSTĘPNYCH TERMINÓW (RÓWNIEŻ DLA GOŚCI)
# ==============================================================================
@patient_bp.route("/book/<int:therapist_id>")
def book_calendar(therapist_id: int):
    """Krok 2 zapisów / sprawdzania terminów: wybór dnia i godziny konsultacji."""
    patient = None
    if current_user.is_authenticated:
        if not (current_user.is_patient or current_user.is_admin):
            return redirect(url_for("therapist.dashboard" if current_user.is_therapist else "root_index"))

        patient = _resolve_patient_for_view()
        if patient is None:
            flash("Nie znaleziono aktywnego profilu pacjenta.", "warning")
            return redirect(url_for("admin.dashboard" if current_user.is_admin else "auth.login"))

    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Wybrany terapeuta nie jest obecnie dostępny.", "warning")
        return redirect(url_for("patient.book_select"))

    specialization_id = request.args.get("specialization_id", type=int)
    if specialization_id is None:
        active_links = [
            lnk
            for lnk in therapist.therapist_specializations
            if lnk.is_active and lnk.specialization and lnk.specialization.is_active
        ]
        if active_links:
            specialization_id = active_links[0].specialization_id

    specialization = db.session.get(Specialization, specialization_id) if specialization_id else None
    if specialization is None or not specialization.is_active:
        flash("Wybierz poprawną specjalizację konsultacji.", "warning")
        return redirect(url_for("patient.book_select"))

    today = date.today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month
    selected_day = request.args.get("day", default=None, type=str)

    calendar_data = build_patient_booking_calendar(
        therapist=therapist,
        specialization=specialization,
        year=year,
        month=month,
        selected_day_str=selected_day,
    )

    return render_template(
        "patient/book_calendar.html",
        patient=patient,
        therapist=therapist,
        specialization=specialization,
        calendar_data=calendar_data,
        schedule_rules=CLINIC_SCHEDULE_TABLE,
        calendar_ui=CALENDAR_UI_TABLE,
    )


@patient_bp.route("/book/login-redirect")
def guest_login_redirect():
    """Przekierowuje niezalogowanego użytkownika do logowania lub rejestracji bez blokowania terminu."""
    target = request.args.get("target", "login").strip().lower()

    if current_user.is_authenticated:
        if current_user.is_patient or current_user.is_admin:
            return redirect(url_for("patient.book_select"))
        return redirect(url_for("root_index"))

    therapist_id = request.args.get("therapist_id", type=int)
    specialization_id = request.args.get("specialization_id", type=int)
    day_iso = request.args.get("day", "").strip()

    if therapist_id and specialization_id:
        redirect_payload: dict[str, object] = {
            "therapist_id": therapist_id,
            "specialization_id": specialization_id,
        }
        if day_iso:
            redirect_payload["day"] = day_iso
        session["guest_booking_redirect"] = redirect_payload

    if target == "register":
        flash("Utwórz darmowe konto pacjenta, a następnie zaloguj się, aby zarezerwować wybrany termin.", "info")
        return redirect(url_for("auth.register"))

    flash("Zaloguj się na konto pacjenta, aby zarezerwować wybrany termin wizyty.", "info")
    return redirect(url_for("auth.login"))


@patient_bp.route("/book/confirm", methods=["POST"])
@login_required
@role_required("patient", "admin")
def confirm_booking():
    """Tworzy tymczasową 15-minutową blokadę terminu (PENDING) i przekierowuje do płatności."""
    readonly_resp = _guard_admin_readonly("patient.dashboard")
    if readonly_resp is not None:
        return readonly_resp

    patient = _resolve_patient_for_view()
    if patient is None:
        return redirect(url_for("auth.login"))

    therapist_id = request.form.get("therapist_id", type=int)
    specialization_id = request.form.get("specialization_id", type=int)
    work_date_str = request.form.get("work_date", "").strip()
    start_time_str = request.form.get("start_time", "").strip()

    if not therapist_id or not specialization_id or not work_date_str or not start_time_str:
        flash("Brak wymaganych danych terminu do utworzenia rezerwacji.", "danger")
        return redirect(url_for("patient.book_select"))

    try:
        ok, msg, reservation_id = create_pending_reservation_hold(
            patient_id=patient.patient_id,
            therapist_id=therapist_id,
            specialization_id=specialization_id,
            work_date_str=work_date_str,
            start_time_str=start_time_str,
        )
        if ok and reservation_id is not None:
            flash(msg, "info")
            return redirect(url_for("patient.payment_page", reservation_id=reservation_id))

        flash(msg, "danger")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas rezerwacji terminu.", "danger")

    return redirect(
        url_for(
            "patient.book_calendar",
            therapist_id=therapist_id,
            specialization_id=specialization_id,
            day=work_date_str,
        )
    )


# ==============================================================================
# 4. PŁATNOŚĆ ZA WIZYTĘ (BLIK / KARTA / PŁATNOŚĆ NA MIEJSCU)
# ==============================================================================
@patient_bp.route("/payment/<int:reservation_id>")
@login_required
@role_required("patient", "admin")
def payment_page(reservation_id: int):
    """Widok finalizacji płatności za tymczasowo zablokowany termin (15 min)."""
    patient = _resolve_patient_for_view()
    if patient is None:
        return redirect(url_for("admin.dashboard" if current_user.is_admin else "auth.login"))

    ensure_patient_wallet_ready(patient.patient_id)
    get_patient_dashboard_data(patient.patient_id)

    reservation = db.session.scalars(
        db.select(Reservation)
        .where(
            Reservation.reservation_id == reservation_id,
            Reservation.patient_id == patient.patient_id,
            Reservation.is_active.is_(True),
        )
        .options(
            joinedload(Reservation.schedule)
            .joinedload(Schedule.therapist)
            .joinedload(Therapist.user),
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
            joinedload(Reservation.payments),
        )
    ).unique().first()

    if reservation is None or reservation.status != "PENDING":
        flash("Rezerwacja wygasła lub została już opłacona.", "warning")
        return redirect(url_for("patient.dashboard"))

    now = datetime.now()
    remaining_seconds = (
        int((reservation.hold_expires_at - now).total_seconds())
        if reservation.hold_expires_at and reservation.hold_expires_at > now
        else 0
    )

    amount = Decimal(reservation.price_at_booking or Decimal("0.00"))
    can_pay_online = Decimal(patient.balance) >= amount
    initial_payment_id = reservation.payments[0].payment_id if reservation.payments else None

    therapist_name = ""
    if (
        reservation.therapist_specialization
        and reservation.therapist_specialization.therapist
        and reservation.therapist_specialization.therapist.user
    ):
        therapist_name = reservation.therapist_specialization.therapist.user.full_name
    elif reservation.schedule and reservation.schedule.therapist and reservation.schedule.therapist.user:
        therapist_name = reservation.schedule.therapist.user.full_name

    specialization_name = (
        reservation.therapist_specialization.specialization.name
        if reservation.therapist_specialization and reservation.therapist_specialization.specialization
        else ""
    )

    weekday_name = POLISH_WEEKDAYS[reservation.start_at.weekday()]
    date_str = reservation.start_at.strftime("%d.%m.%Y")
    time_range = f"{reservation.start_at.strftime('%H:%M')} – {reservation.end_at.strftime('%H:%M')}"
    duration_minutes = int((reservation.end_at - reservation.start_at).total_seconds() // 60)

    booking = {
        "reservation_id": reservation.reservation_id,
        "payment_id": initial_payment_id,
        "hold_expires_at_str": (
            reservation.hold_expires_at.strftime("%H:%M") if reservation.hold_expires_at else "--:--"
        ),
        "remaining_seconds": remaining_seconds,
        "weekday": weekday_name,
        "date_str": date_str,
        "time_range": time_range,
        "day_label": f"{weekday_name}, {date_str}",
        "date_label": date_str,
        "time_label": time_range,
        "duration_minutes": duration_minutes,
        "specialization_name": specialization_name,
        "therapist_name": therapist_name,
        "price": f"{amount:.2f}",
        "amount": f"{amount:.2f}",
        "price_formatted": f"{amount:.2f} PLN",
        "amount_formatted": f"{amount:.2f} PLN",
        "can_pay_online": can_pay_online,
    }

    return render_template(
        "patient/payment.html",
        patient=patient,
        booking=booking,
        reservation=reservation,
        sim_config=PAYMENT_SIMULATION_TABLE,
        can_pay_online=can_pay_online,
        amount_formatted=f"{amount:.2f} PLN",
        wallet_balance=f"{Decimal(patient.balance):.2f}",
        remaining_seconds=remaining_seconds,
    )


@patient_bp.route("/payment/<int:reservation_id>/generate-code", methods=["POST"])
@login_required
@role_required("patient", "admin")
def generate_payment_code(reservation_id: int):
    """Generuje jednorazowy kod weryfikacyjny dla płatności BLIK lub kartą."""
    if current_user.is_admin:
        return jsonify({"ok": False, "message": "Tryb podglądu administratora jest tylko do odczytu."}), 403

    patient = _resolve_patient_for_view()
    if patient is None:
        return jsonify({"ok": False, "message": "Brak aktywnego profilu pacjenta."}), 401

    payload = request.get_json(silent=True) or request.form
    method = (payload.get("method") or "BLIK").strip().upper()

    try:
        ok, result = create_payment_verification_code(
            patient_id=patient.patient_id,
            reservation_id=reservation_id,
            method=method,
        )
        return jsonify({"ok": ok, **result}), (200 if ok else 400)
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"ok": False, "message": "Błąd bazy danych podczas generowania kodu."}), 500


@patient_bp.route("/payment/<int:reservation_id>/process", methods=["POST"])
@login_required
@role_required("patient", "admin")
def process_payment(reservation_id: int):
    """Finalizuje płatność elektroniczną (BLIK/KARTA) lub potwierdza płatność na miejscu (ON_SITE)."""
    if current_user.is_admin:
        if request.is_json:
            return jsonify({"ok": False, "message": "Tryb podglądu administratora jest tylko do odczytu."}), 403
        flash("Tryb podglądu administratora jest tylko do odczytu.", "info")
        return redirect(url_for("patient.dashboard"))

    patient = _resolve_patient_for_view()
    if patient is None:
        if request.is_json:
            return jsonify({"ok": False, "message": "Brak aktywnego profilu pacjenta."}), 401
        return redirect(url_for("auth.login"))

    payload = request.get_json(silent=True) or request.form
    method = (payload.get("method") or "ON_SITE").strip().upper()
    submitted_code = (payload.get("code") or payload.get("submitted_code") or "").strip()
    raw_payment_id = payload.get("payment_id")
    try:
        payment_id = int(raw_payment_id) if raw_payment_id not in (None, "") else None
    except (TypeError, ValueError):
        payment_id = None

    try:
        ok, result = process_reservation_payment(
            patient_id=patient.patient_id,
            reservation_id=reservation_id,
            method=method,
            payment_id=payment_id,
            submitted_code=submitted_code,
        )
        if ok:
            _notify_therapist_about_new_booking(patient, reservation_id)

        if request.is_json:
            return jsonify(
                {
                    "ok": ok,
                    "redirect_url": url_for("patient.dashboard"),
                    **result,
                }
            ), (200 if ok else 400)

        flash(result.get("message", "Zaktualizowano status płatności."), "success" if ok else "danger")
        return redirect(url_for("patient.dashboard" if ok else "patient.payment_page", reservation_id=reservation_id))
    except SQLAlchemyError:
        db.session.rollback()
        if request.is_json:
            return jsonify({"ok": False, "message": "Wystąpił błąd bazy danych podczas płatności."}), 500
        flash("Wystąpił błąd bazy danych podczas płatności.", "danger")
        return redirect(url_for("patient.payment_page", reservation_id=reservation_id))


# ==============================================================================
# 5. REZYGNACJA Z BLOKADY, ODWOŁANIE ORAZ PRZEŁOŻENIE POTWIERDZONEJ WIZYTY
# ==============================================================================
@patient_bp.route("/reservations/<int:reservation_id>/cancel-hold", methods=["POST"])
@login_required
@role_required("patient", "admin")
def cancel_pending_hold(reservation_id: int):
    """Zwalnia tymczasową 15-minutową blokadę terminu przed dokonaniem płatności."""
    readonly_resp = _guard_admin_readonly("patient.dashboard")
    if readonly_resp is not None:
        return readonly_resp

    patient = _resolve_patient_for_view()
    if patient is None:
        return redirect(url_for("auth.login"))

    try:
        ok, msg = cancel_own_pending_reservation(patient.patient_id, reservation_id)
        flash(msg, "info" if ok else "warning")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd podczas zwalniania rezerwacji.", "danger")

    return redirect(url_for("patient.dashboard"))


@patient_bp.route("/reservations/<int:reservation_id>/cancel", methods=["POST"])
@login_required
@role_required("patient", "admin")
def cancel_confirmed_visit(reservation_id: int):
    """Odwołuje potwierdzoną wizytę pacjenta zgodnie z zasadą 24 godzin."""
    readonly_resp = _guard_admin_readonly("patient.dashboard")
    if readonly_resp is not None:
        return readonly_resp

    patient = _resolve_patient_for_view()
    if patient is None:
        return redirect(url_for("auth.login"))

    try:
        ok, msg = cancel_patient_confirmed_visit(patient.patient_id, reservation_id)
        flash(msg, "info" if ok else "warning")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas odwoływania wizyty.", "danger")

    return redirect(url_for("patient.dashboard"))


@patient_bp.route("/reservations/<int:reservation_id>/reschedule", methods=["GET", "POST"])
@login_required
@role_required("patient", "admin")
def reschedule_confirmed_visit(reservation_id: int):
    """Podstrona przełożenia potwierdzonej wizyty pacjenta."""
    patient = _resolve_patient_for_view()
    if patient is None:
        return redirect(url_for("admin.dashboard" if current_user.is_admin else "auth.login"))

    if request.method == "POST":
        readonly_resp = _guard_admin_readonly("patient.dashboard")
        if readonly_resp is not None:
            return readonly_resp

        work_date_str = request.form.get("work_date", "").strip()
        start_time_str = request.form.get("start_time", "").strip()

        try:
            ok, msg = reschedule_confirmed_reservation(
                reservation_id=reservation_id,
                new_work_date_str=work_date_str,
                new_start_time_str=start_time_str,
                patient_id=patient.patient_id,
            )
            if ok:
                flash(msg, "success")
                return redirect(url_for("patient.dashboard"))
            flash(msg, "danger")
        except SQLAlchemyError:
            db.session.rollback()
            flash(
                "Wystąpił błąd bazy danych podczas przekładania wizyty. Dotychczasowy termin pozostał bez zmian.",
                "danger",
            )

        return redirect(
            url_for(
                "patient.reschedule_confirmed_visit",
                reservation_id=reservation_id,
                day=work_date_str or None,
            )
        )

    now = datetime.now()
    reservation = db.session.scalars(
        db.select(Reservation)
        .where(
            Reservation.reservation_id == reservation_id,
            Reservation.patient_id == patient.patient_id,
            Reservation.is_active.is_(True),
            Reservation.status == "CONFIRMED",
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
            joinedload(Reservation.payments),
        )
    ).unique().first()

    if reservation is None or reservation.start_at <= now:
        flash("Nie znaleziono aktywnej nadchodzącej wizyty do przełożenia.", "warning")
        return redirect(url_for("patient.dashboard"))

    therapist = reservation.therapist_specialization.therapist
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
    current_visit_info = {
        "reservation_id": reservation.reservation_id,
        "day_label": f"{weekday_name}, {reservation.start_at.strftime('%d.%m.%Y')}",
        "time_label": f"{reservation.start_at.strftime('%H:%M')} – {reservation.end_at.strftime('%H:%M')}",
        "current_date_iso": reservation.start_at.date().isoformat(),
        "current_start_str": reservation.start_at.strftime("%H:%M"),
        "specialization_name": specialization.name,
        "therapist_name": therapist.user.full_name,
        "price_formatted": f"{Decimal(reservation.price_at_booking):.2f} PLN",
        "payment_badge": "Opłacono online" if paid_online else "Płatność na miejscu",
        "paid_online": paid_online,
    }

    return render_template(
        "patient/reschedule.html",
        patient=patient,
        therapist=therapist,
        specialization=specialization,
        visit=current_visit_info,
        calendar_data=calendar_data,
        calendar_ui=CALENDAR_UI_TABLE,
    )


# ==============================================================================
# 6. PROFIL PACJENTA (EDYCJA DANYCH KONTAKTOWYCH + HISTORIA TRANSAKCJI AJAX)
# ==============================================================================
@patient_bp.route("/profile", methods=["GET", "POST"])
@login_required
@role_required("patient", "admin")
def profile():
    """Profil pacjenta wraz z edycją danych kontaktowych oraz stronicowaną historią transakcji."""
    patient = _resolve_patient_for_view()
    if patient is None:
        flash("Nie znaleziono aktywnego profilu pacjenta.", "warning")
        return redirect(url_for("admin.dashboard" if current_user.is_admin else "auth.login"))

    ensure_patient_wallet_ready(patient.patient_id)

    if request.method == "POST":
        readonly_resp = _guard_admin_readonly("patient.profile")
        if readonly_resp is not None:
            return readonly_resp

        raw_phone = request.form.get("phone_number", "").strip()
        raw_birth_date = request.form.get("birth_date", "").strip()

        if raw_phone:
            if not PHONE_PATTERN.match(raw_phone):
                flash(
                    "Nieprawidłowy format numeru telefonu (użyj 7–20 cyfr, opcjonalnie ze znakiem + lub spacjami).",
                    "danger",
                )
                return redirect(url_for("patient.profile", edit="1"))
            cleaned_phone = raw_phone
        else:
            cleaned_phone = None

        if raw_birth_date:
            try:
                parsed_birth_date = date.fromisoformat(raw_birth_date)
                today = date.today()
                if parsed_birth_date > today or parsed_birth_date.year < 1900:
                    flash("Podaj poprawną datę urodzenia (od 1900 roku do dzisiaj).", "danger")
                    return redirect(url_for("patient.profile", edit="1"))
            except ValueError:
                flash("Nieprawidłowy format daty urodzenia.", "danger")
                return redirect(url_for("patient.profile", edit="1"))
        else:
            parsed_birth_date = None

        try:
            patient.phone_number = cleaned_phone
            patient.birth_date = parsed_birth_date
            db.session.commit()
            flash("Zapisano zmiany w danych profilu pacjenta.", "success")
            return redirect(url_for("patient.profile"))
        except SQLAlchemyError:
            db.session.rollback()
            flash("Wystąpił błąd bazy danych podczas zapisywania zmian profilu.", "danger")
            return redirect(url_for("patient.profile", edit="1"))

    tx_search_query = request.args.get("q", default="", type=str).strip()
    tx_page = request.args.get("page", default=1, type=int)
    transactions, tx_pagination = _build_patient_transactions_page(
        patient_id=patient.patient_id,
        search_query=tx_search_query,
        page=tx_page,
    )
    start_in_edit_mode = (request.args.get("edit") == "1") and not current_user.is_admin

    return render_template(
        "patient/profile.html",
        patient=patient,
        user=patient.user,
        wallet_balance=f"{Decimal(patient.balance):.2f}",
        transactions=transactions,
        tx_pagination=tx_pagination,
        tx_search_query=tx_search_query,
        start_in_edit_mode=start_in_edit_mode,
    )


@patient_bp.route("/profile/transactions/suggestions", methods=["GET"])
@login_required
@role_required("patient", "admin")
def profile_transactions_suggestions():
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania w historii transakcji pacjenta."""
    patient = _resolve_patient_for_view()
    if patient is None:
        return jsonify({"suggestions": []}), 404

    q = request.args.get("q", default="", type=str)
    suggestions = _get_patient_transactions_suggestions(
        patient_id=patient.patient_id,
        raw_query=q,
        limit=3,
    )
    return jsonify({"suggestions": suggestions})


@patient_bp.route("/profile/transactions/search", methods=["GET"])
@login_required
@role_required("patient", "admin")
def profile_transactions_search():
    """Dynamicznie zwraca przefiltrowaną historię transakcji pacjenta oraz paginację (AJAX)."""
    patient = _resolve_patient_for_view()
    if patient is None:
        return jsonify({"error": "Nie znaleziono aktywnego profilu pacjenta."}), 404

    q = request.args.get("q", default="", type=str).strip()
    page = request.args.get("page", default=1, type=int)

    payload = _render_patient_transactions_ajax_payload(
        patient=patient,
        search_query=q,
        page=page,
    )
    return jsonify(payload)


# ==============================================================================
# 7. PUBLICZNY PROFIL TERAPEUTY (PODGLĄD DLA PACJENTA)
# ==============================================================================
@patient_bp.route("/therapist/<int:therapist_id>")
@login_required
@role_required("patient", "admin")
def therapist_public_profile(therapist_id: int):
    """Publiczny profil terapeuty (tylko do odczytu) dostępny dla pacjentów."""
    patient = _resolve_patient_for_view()
    if patient is None:
        flash("Nie znaleziono aktywnego profilu pacjenta.", "warning")
        return redirect(url_for("admin.dashboard" if current_user.is_admin else "auth.login"))

    therapist = get_therapist_by_id(therapist_id)
    if therapist is None or not therapist.is_active:
        flash("Wybrany terapeuta nie jest obecnie dostępny.", "warning")
        return redirect(url_for("patient.book_select"))

    specialization_id = request.args.get("specialization_id", type=int)
    back_source = request.args.get("from", "select").strip()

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

    if back_source == "dashboard":
        back_url = url_for("patient.dashboard")
        back_label = "← Wróć do moich rezerwacji"
    elif back_source == "calendar":
        back_url = url_for(
            "patient.book_calendar",
            therapist_id=therapist.therapist_id,
            specialization_id=specialization_id,
        )
        back_label = "← Wróć do kalendarza terminów"
    else:
        back_url = url_for(
            "patient.book_select",
            specialization_id=specialization_id,
        )
        back_label = "← Wróć do listy terapeutów"

    avatar_path = os.path.join(
        current_app.static_folder,
        "img",
        "therapists",
        f"therapist_{therapist.therapist_id}.jpg",
    )
    avatar_version = int(os.path.getmtime(avatar_path)) if os.path.isfile(avatar_path) else None

    return render_template(
        "patient/therapist_profile.html",
        patient=patient,
        therapist=therapist,
        user=therapist.user,
        active_specializations=active_specializations,
        selected_specialization_id=specialization_id,
        back_url=back_url,
        back_label=back_label,
        avatar_version=avatar_version,
    )