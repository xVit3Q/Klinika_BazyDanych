from datetime import date, datetime
from decimal import Decimal
import os
import re

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, session, url_for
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
    """Przekierowuje niezalogowanego użytkownika do logowania lub rejestracji bez blokowania żadnego terminu."""
    target = request.args.get("target", "login").strip().lower()

    if current_user.is_authenticated:
        if current_user.is_patient or current_user.is_admin:
            return redirect(url_for("patient.book_select"))
        return redirect(url_for("root_index"))

    therapist_id = request.args.get("therapist_id", type=int)
    specialization_id = request.args.get("specialization_id", type=int)
    day_iso = request.args.get("day", "").strip()

    if therapist_id and specialization_id:
        redirect_payload = {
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
    therapist_id = request.form.get("therapist_id", type=int)
    specialization_id = request.form.get("specialization_id", type=int)
    work_date_str = request.form.get("work_date", "").strip()
    start_time_str = request.form.get("start_time", "").strip()

    readonly_resp = _guard_admin_readonly("patient.dashboard")
    if readonly_resp is not None:
        return readonly_resp

    patient = _resolve_patient_for_view()
    if patient is None:
        return redirect(url_for("auth.login"))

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
    remaining_seconds = 0
    if reservation.hold_expires_at and reservation.hold_expires_at > now:
        remaining_seconds = int((reservation.hold_expires_at - now).total_seconds())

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

    specialization_name = ""
    if (
        reservation.therapist_specialization
        and reservation.therapist_specialization.specialization
    ):
        specialization_name = reservation.therapist_specialization.specialization.name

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
    """
    Odwołuje potwierdzoną wizytę pacjenta zgodnie z zasadą 24 godzin:
    - > 24h przed wizytą: pełny zwrot opłaty na saldo pacjenta (i obciążenie terapeuty)
    - < 24h przed wizytą: brak zwrotu środków
    """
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
    """
    Podstrona przełożenia potwierdzonej wizyty pacjenta (analogiczna do okna płatności):
    - GET: wyświetla kalendarz dostępnych dni i godzin u danego terapeuty.
    - POST: sprawdza nowy termin i atomowo przepisuje wizytę (lub zostawia stary termin bez zmian).
    """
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
# 6. PROFIL PACJENTA (PODGLĄD / EDYCJA DANYCH KONTAKTOWYCH + HISTORIA TRANSAKCJI)
# ==============================================================================
@patient_bp.route("/profile", methods=["GET", "POST"])
@login_required
@role_required("patient", "admin")
def profile():
    """
    Profil pacjenta:
    - Adres e-mail i saldo konta (tylko do odczytu)
    - Numer telefonu i data urodzenia (edytowalne po kliknięciu 'Zmień dane' i zatwierdzeniu)
    - Historia płatności, zwrotów i nieudanych prób autoryzacji
    """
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

    transactions = get_patient_wallet_transactions(patient.patient_id)
    start_in_edit_mode = (request.args.get("edit") == "1") and not current_user.is_admin

    return render_template(
        "patient/profile.html",
        patient=patient,
        user=patient.user,
        wallet_balance=f"{Decimal(patient.balance):.2f}",
        transactions=transactions,
        start_in_edit_mode=start_in_edit_mode,
    )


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