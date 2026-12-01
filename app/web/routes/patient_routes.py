from datetime import date, datetime
from decimal import Decimal

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from app.clinic_settings import CALENDAR_UI_TABLE, PAYMENT_SIMULATION_TABLE
from app.database import db
from app.database.models import (
    Reservation,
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
)
from app.web.services.payment_service import (
    create_payment_verification_code,
    ensure_patient_wallet_ready,
    get_patient_wallet_transactions,
    process_reservation_payment,
)
from app.web.services.schedule_service import POLISH_WEEKDAYS
from app.web.services.staff_service import (
    get_active_specializations,
    get_therapist_by_id,
)

patient_bp = Blueprint("patient", __name__, url_prefix="/patient")


@patient_bp.route("/")
@login_required
@role_required("patient", "admin")
def dashboard():
    """Panel główny pacjenta: oczekujące płatności, nadchodzące wizyty oraz wizyty odwołane."""
    dashboard_data = {
        "pending_holds": [],
        "confirmed_visits": [],
        "cancelled_by_clinic": [],
    }

    if current_user.is_patient and current_user.patient is not None:
        patient = ensure_patient_wallet_ready(current_user.patient.patient_id)
        if patient is not None:
            dashboard_data = get_patient_dashboard_data(patient.patient_id)

    return render_template(
        "patient/dashboard.html",
        pending_holds=dashboard_data["pending_holds"],
        confirmed_visits=dashboard_data["confirmed_visits"],
        cancelled_by_clinic=dashboard_data["cancelled_by_clinic"],
    )


@patient_bp.route("/profile", methods=["GET", "POST"])
@login_required
@role_required("patient")
def profile():
    """
    Profil pacjenta:
    - Adres e-mail (stały, nieedytowalny)
    - Aktualne saldo wirtualnego konta
    - Numer telefonu oraz data urodzenia (przełączane między trybem podglądu i edycji)
    - Pełna historia płatności, zwrotów i nieudanych prób
    """
    if current_user.patient is None:
        return redirect(url_for("patient.dashboard"))

    patient = ensure_patient_wallet_ready(current_user.patient.patient_id)

    if request.method == "POST":
        raw_phone = request.form.get("phone_number", "").strip()
        raw_birth_date = request.form.get("birth_date", "").strip()

        if len(raw_phone) > 20:
            flash("Numer telefonu może zawierać maksymalnie 20 znaków.", "danger")
            return redirect(url_for("patient.profile", edit="1"))

        parsed_birth_date = None
        if raw_birth_date:
            try:
                parsed_birth_date = date.fromisoformat(raw_birth_date)
                if parsed_birth_date > date.today():
                    flash("Data urodzenia nie może być datą z przyszłości.", "danger")
                    return redirect(url_for("patient.profile", edit="1"))
            except ValueError:
                flash("Nieprawidłowy format daty urodzenia.", "danger")
                return redirect(url_for("patient.profile", edit="1"))

        try:
            patient.phone_number = raw_phone if raw_phone else None
            patient.birth_date = parsed_birth_date
            db.session.commit()
            flash("Zapisano zmiany w danych profilu pacjenta.", "success")
            return redirect(url_for("patient.profile"))
        except SQLAlchemyError:
            db.session.rollback()
            flash("Wystąpił błąd bazy danych podczas zapisywania danych.", "danger")
            return redirect(url_for("patient.profile", edit="1"))

    transactions = get_patient_wallet_transactions(patient.patient_id)
    start_in_edit_mode = request.args.get("edit") == "1"

    return render_template(
        "patient/profile.html",
        patient=patient,
        user=current_user,
        wallet_balance=f"{Decimal(patient.balance):.2f}",
        transactions=transactions,
        start_in_edit_mode=start_in_edit_mode,
    )


@patient_bp.route("/visits/<int:reservation_id>/cancel", methods=["POST"])
@login_required
@role_required("patient")
def cancel_confirmed_visit(reservation_id: int):
    """Samodzielne odwołanie potwierdzonej wizyty przez pacjenta (>24h zwrot / <24h brak zwrotu)."""
    if current_user.patient is None:
        return redirect(url_for("patient.dashboard"))

    try:
        ok, message = cancel_patient_confirmed_visit(
            patient_id=current_user.patient.patient_id,
            reservation_id=reservation_id,
        )
        flash(message, "success" if ok else "danger")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas odwoływania wizyty.", "danger")

    return redirect(url_for("patient.dashboard"))


@patient_bp.route("/book")
@login_required
@role_required("patient", "admin")
def book_select():
    specializations = get_active_specializations()
    selected_spec_id = request.args.get("specialization_id", type=int)

    selected_specialization = None
    therapists_list = []

    if selected_spec_id:
        selected_specialization = db.session.get(Specialization, selected_spec_id)
        if selected_specialization and selected_specialization.is_active:
            therapists_list = get_therapists_for_specialization(selected_spec_id)
        else:
            selected_specialization = None

    return render_template(
        "patient/book_select.html",
        specializations=specializations,
        selected_specialization=selected_specialization,
        therapists_list=therapists_list,
    )


@patient_bp.route("/book/<int:therapist_id>/<int:specialization_id>")
@login_required
@role_required("patient", "admin")
def book_calendar(therapist_id: int, specialization_id: int):
    therapist = get_therapist_by_id(therapist_id)
    specialization = db.session.get(Specialization, specialization_id)

    if therapist is None or specialization is None or not specialization.is_active:
        flash("Nie znaleziono wybranego terapeuty lub specjalizacji.", "warning")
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
        therapist=therapist,
        specialization=specialization,
        calendar_data=calendar_data,
        calendar_ui=CALENDAR_UI_TABLE,
    )


@patient_bp.route("/book/confirm", methods=["POST"])
@login_required
@role_required("patient", "admin")
def confirm_booking():
    therapist_id = request.form.get("therapist_id", type=int)
    specialization_id = request.form.get("specialization_id", type=int)
    work_date_str = request.form.get("work_date", "")
    start_time_str = request.form.get("start_time", "")

    if not current_user.is_patient or current_user.patient is None:
        flash(
            "Jesteś zalogowany jako administrator (tryb podglądu). "
            "Zaloguj się na konto pacjenta, aby zarezerwować i opłacić wizytę.",
            "warning",
        )
        if therapist_id and specialization_id:
            return redirect(
                url_for(
                    "patient.book_calendar",
                    therapist_id=therapist_id,
                    specialization_id=specialization_id,
                    day=work_date_str,
                )
            )
        return redirect(url_for("patient.book_select"))

    if not therapist_id or not specialization_id or not work_date_str or not start_time_str:
        flash("Brakuje danych wybranego terminu.", "danger")
        return redirect(url_for("patient.book_select"))

    try:
        ensure_patient_wallet_ready(current_user.patient.patient_id)
        success, message, reservation_id = create_pending_reservation_hold(
            patient_id=current_user.patient.patient_id,
            therapist_id=therapist_id,
            specialization_id=specialization_id,
            work_date_str=work_date_str,
            start_time_str=start_time_str,
        )
        if success and reservation_id is not None:
            flash(message, "info")
            return redirect(url_for("patient.payment_page", reservation_id=reservation_id))

        flash(message, "danger")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas blokowania terminu.", "danger")

    return redirect(
        url_for(
            "patient.book_calendar",
            therapist_id=therapist_id,
            specialization_id=specialization_id,
            day=work_date_str,
        )
    )


@patient_bp.route("/payment/<int:reservation_id>", methods=["GET"])
@login_required
@role_required("patient")
def payment_page(reservation_id: int):
    if current_user.patient is None:
        return redirect(url_for("patient.dashboard"))

    patient = ensure_patient_wallet_ready(current_user.patient.patient_id)
    now = datetime.now()

    reservation = db.session.scalars(
        db.select(Reservation)
        .where(Reservation.reservation_id == reservation_id)
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
        )
    ).first()

    if reservation is None or reservation.patient_id != patient.patient_id:
        flash("Nie znaleziono wskazanej rezerwacji.", "danger")
        return redirect(url_for("patient.dashboard"))

    if reservation.status == "CONFIRMED":
        flash("Ta wizyta jest już opłacona i potwierdzona.", "success")
        return redirect(url_for("patient.dashboard"))

    if (
        reservation.status != "PENDING"
        or not reservation.is_active
        or reservation.hold_expires_at is None
        or reservation.hold_expires_at <= now
    ):
        if reservation.status == "PENDING":
            reservation.status = "CANCELLED"
            reservation.is_active = False
            reservation.cancelled_at = now
            reservation.cancellation_reason = "Czas 15 minut na opłacenie rezerwacji upłynął."
            db.session.commit()

        flash(
            reservation.cancellation_reason
            or "Czas na opłacenie tej rezerwacji upłynął. Termin został ponownie udostępniony.",
            "warning",
        )
        return redirect(url_for("patient.dashboard"))

    remaining_seconds = max(0, int((reservation.hold_expires_at - now).total_seconds()))
    day_obj = reservation.start_at.date()
    weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]

    booking_details = {
        "reservation_id": reservation.reservation_id,
        "therapist_name": reservation.therapist_specialization.therapist.user.full_name,
        "specialization_name": reservation.therapist_specialization.specialization.name,
        "date_str": day_obj.strftime("%d.%m.%Y"),
        "weekday": weekday_name,
        "time_range": f"{reservation.start_at.strftime('%H:%M')} – {reservation.end_at.strftime('%H:%M')}",
        "price_formatted": f"{Decimal(reservation.price_at_booking):.2f}",
        "hold_expires_at_str": reservation.hold_expires_at.strftime("%H:%M:%S"),
        "remaining_seconds": remaining_seconds,
    }

    return render_template(
        "patient/payment.html",
        booking=booking_details,
        wallet_balance=f"{Decimal(patient.balance):.2f}",
        sim_config=PAYMENT_SIMULATION_TABLE,
    )


@patient_bp.route("/payment/<int:reservation_id>/generate-code", methods=["POST"])
@login_required
@role_required("patient")
def generate_payment_code(reservation_id: int):
    if current_user.patient is None:
        return jsonify({"ok": False, "message": "Brak profilu pacjenta."}), 403

    payload = request.get_json(silent=True) or {}
    method = str(payload.get("method", ""))

    try:
        ok, data = create_payment_verification_code(
            patient_id=current_user.patient.patient_id,
            reservation_id=reservation_id,
            method=method,
        )
        status_code = 200 if ok else 400
        return jsonify({"ok": ok, **data}), status_code
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"ok": False, "message": "Błąd bazy danych podczas generowania kodu."}), 500


@patient_bp.route("/payment/<int:reservation_id>/process", methods=["POST"])
@login_required
@role_required("patient")
def process_payment(reservation_id: int):
    if current_user.patient is None:
        return jsonify({"ok": False, "message": "Brak profilu pacjenta."}), 403

    payload = request.get_json(silent=True) or {}
    method = str(payload.get("method", ""))
    payment_id = payload.get("payment_id")
    code = str(payload.get("code", ""))

    try:
        parsed_payment_id = int(payment_id) if payment_id is not None else None
    except (ValueError, TypeError):
        parsed_payment_id = None

    try:
        ok, data = process_reservation_payment(
            patient_id=current_user.patient.patient_id,
            reservation_id=reservation_id,
            method=method,
            payment_id=parsed_payment_id,
            submitted_code=code,
        )
        status_code = 200 if ok else 400
        return jsonify({"ok": ok, **data}), status_code
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"ok": False, "message": "Wystąpił błąd bazy danych podczas przetwarzania płatności."}), 500


@patient_bp.route("/payment/<int:reservation_id>/cancel-hold", methods=["POST"])
@login_required
@role_required("patient")
def cancel_pending_hold(reservation_id: int):
    if current_user.patient is None:
        return redirect(url_for("patient.dashboard"))

    try:
        ok, msg = cancel_own_pending_reservation(
            patient_id=current_user.patient.patient_id,
            reservation_id=reservation_id,
        )
        flash(msg, "info" if ok else "warning")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd podczas anulowania rezerwacji tymczasowej.", "danger")

    return redirect(url_for("patient.dashboard"))