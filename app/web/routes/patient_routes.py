from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError

from app.database import db
from app.database.models import Specialization
from app.web import role_required
from app.web.services.booking_service import (
    book_patient_appointment,
    build_patient_booking_calendar,
    get_patient_upcoming_visits,
    get_therapists_for_specialization,
)
from app.web.services.staff_service import (
    get_active_specializations,
    get_therapist_by_id,
)
from app.clinic_settings import CALENDAR_UI_TABLE

patient_bp = Blueprint("patient", __name__, url_prefix="/patient")


@patient_bp.route("/")
@login_required
@role_required("patient", "admin")
def dashboard():
    """Zakładka 'Nadchodzące wizyty' w panelu pacjenta."""
    upcoming_visits = []
    if current_user.is_patient and current_user.patient is not None:
        upcoming_visits = get_patient_upcoming_visits(current_user.patient.patient_id)

    return render_template(
        "patient/dashboard.html",
        upcoming_visits=upcoming_visits,
    )


@patient_bp.route("/book")
@login_required
@role_required("patient", "admin")
def book_select():
    """
    Zakładka 'Zapisy' — krok 1:
    Pacjent wybiera specjalizację, a następnie otrzymuje listę terapeutów
    wraz z najbliższym dostępnym dniem wizyty.
    """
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
    """
    Zakładka 'Zapisy' — krok 2:
    Interaktywny kalendarz wybranego terapeuty z wyborem dnia, godziny i okienkiem pop-up.
    """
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
    """Zapisuje wybraną wizytę w bazie danych po zatwierdzeniu w okienku pop-up."""
    therapist_id = request.form.get("therapist_id", type=int)
    specialization_id = request.form.get("specialization_id", type=int)
    work_date_str = request.form.get("work_date", "")
    start_time_str = request.form.get("start_time", "")

    if not current_user.is_patient or current_user.patient is None:
        flash(
            "Jesteś zalogowany jako administrator (tryb podglądu). "
            "Zaloguj się na konto pacjenta, aby zapisać się na wizytę.",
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
        success, message = book_patient_appointment(
            patient_id=current_user.patient.patient_id,
            therapist_id=therapist_id,
            specialization_id=specialization_id,
            work_date_str=work_date_str,
            start_time_str=start_time_str,
        )
        if success:
            flash(message, "success")
            return redirect(url_for("patient.dashboard"))

        flash(message, "danger")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas zapisywania wizyty.", "danger")

    return redirect(
        url_for(
            "patient.book_calendar",
            therapist_id=therapist_id,
            specialization_id=specialization_id,
            day=work_date_str,
        )
    )