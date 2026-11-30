from datetime import date

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required
from sqlalchemy.exc import SQLAlchemyError

from app.clinic_settings import CLINIC_SCHEDULE_TABLE, SPECIALIZATIONS_TABLE
from app.web import role_required
from app.web.forms.admin_forms import AddTherapistForm, ManageScheduleForm
from app.web.services.schedule_service import (
    build_therapist_month_calendar,
    cancel_single_reservation,
    cancel_therapist_day,
    get_upcoming_week_grouped,
    save_therapist_schedule_for_days,
)
from app.web.services.staff_service import (
    create_or_reactivate_therapist,
    deactivate_therapist,
    get_active_specializations,
    get_active_therapists,
    get_therapist_by_id,
)
from app.web.services.system_service import get_system_diagnostics

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/")
@login_required
@role_required("admin")
def dashboard():
    """Główny widok panelu administratora wraz ze statusem bazy danych."""
    diagnostics = get_system_diagnostics()
    return render_template("admin/dashboard.html", diagnostics=diagnostics)


@admin_bp.route("/health")
@login_required
@role_required("admin")
def health_check():
    """Endpoint diagnostyczny JSON dostępny wyłącznie dla administratora."""
    diagnostics = get_system_diagnostics()
    db_status = diagnostics["db_status"]
    http_code = 200 if db_status["connected"] and db_status["all_tables_ready"] else 503
    return jsonify(
        {
            "status": "ok" if http_code == 200 else "degraded",
            "database": diagnostics["db_name"],
            "connected": db_status["connected"],
            "mysql_version": db_status["mysql_version"],
            "all_tables_ready": db_status["all_tables_ready"],
            "tables": db_status["tables"],
            "error": db_status["error"],
        }
    ), http_code


@admin_bp.route("/staff")
@login_required
@role_required("admin")
def manage_staff():
    """Zakładka zarządzania pracownikami z tabelą aktywnych terapeutów."""
    therapists = get_active_therapists()
    return render_template("admin/staff.html", therapists=therapists)


@admin_bp.route("/staff/add", methods=["GET", "POST"])
@login_required
@role_required("admin")
def add_therapist():
    """Okno dodawania nowego terapeuty (lub reaktywacji nieaktywnego)."""
    form = AddTherapistForm()
    specializations = get_active_specializations()
    form.specializations.choices = [
        (spec.specialization_id, spec.name) for spec in specializations
    ]

    if form.validate_on_submit():
        try:
            therapist, message = create_or_reactivate_therapist(
                first_name=form.first_name.data,
                last_name=form.last_name.data,
                specialization_ids=form.specializations.data,
            )
            if therapist is not None:
                flash(message, "success")
                return redirect(url_for("admin.manage_staff"))

            flash(message, "warning")
        except SQLAlchemyError:
            flash("Wystąpił błąd bazy danych podczas zapisywania terapeuty.", "danger")

    return render_template("admin/add_therapist.html", form=form)


@admin_bp.route("/staff/<int:therapist_id>/deactivate", methods=["POST"])
@login_required
@role_required("admin")
def deactivate_therapist_route(therapist_id: int):
    """Ustawia status terapeuty na nieaktywny (bez usuwania rekordu z bazy danych)."""
    try:
        if deactivate_therapist(therapist_id):
            flash("Status terapeuty został zmieniony na nieaktywny.", "info")
        else:
            flash("Nie znaleziono aktywnego terapeuty.", "warning")
    except SQLAlchemyError:
        flash("Błąd bazy danych podczas zmiany statusu terapeuty.", "danger")

    return redirect(url_for("admin.manage_staff"))


@admin_bp.route("/staff/<int:therapist_id>")
@login_required
@role_required("admin")
def therapist_details(therapist_id: int):
    """
    Okno szczegółów terapeuty z dwiema zakładkami:
    - 'visits': Nadchodzące wizyty (najbliższe 7 dni od dzisiaj)
    - 'schedule': Grafik (interaktywny kalendarz + zarządzanie dniami/wizytami)
    """
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono aktywnego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    active_tab = request.args.get("tab", "visits")
    if active_tab not in ("visits", "schedule"):
        active_tab = "visits"

    today = date.today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month

    selected_day = request.args.get("day", default=None, type=str)

    upcoming_week = get_upcoming_week_grouped(therapist_id)
    calendar_data = build_therapist_month_calendar(
        therapist=therapist,
        year=year,
        month=month,
        selected_day_str=selected_day,
    )

    return render_template(
        "admin/therapist_details.html",
        therapist=therapist,
        active_tab=active_tab,
        upcoming_week=upcoming_week,
        calendar_data=calendar_data,
        schedule_rules=CLINIC_SCHEDULE_TABLE,
        specializations_table=SPECIALIZATIONS_TABLE,
    )


@admin_bp.route("/staff/<int:therapist_id>/schedule/manage", methods=["GET", "POST"])
@login_required
@role_required("admin")
def manage_therapist_schedule(therapist_id: int):
    """Interaktywny kalendarz wyboru wielu dni pracy i godzin (domyślnie 06:00–14:00)."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono aktywnego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    today = date.today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month

    form = ManageScheduleForm()

    if request.method == "GET":
        form.start_hour.data = CLINIC_SCHEDULE_TABLE["default_shift_start_hour"]
        form.end_hour.data = CLINIC_SCHEDULE_TABLE["default_shift_end_hour"]
        prefill_day = request.args.get("day", "").strip()
        if prefill_day:
            try:
                if date.fromisoformat(prefill_day) >= date.today():
                    form.selected_dates.data = prefill_day
            except ValueError:
                pass

    if form.validate_on_submit():
        raw_dates = [d.strip() for d in form.selected_dates.data.split(",") if d.strip()]
        parsed_dates: list[date] = []
        for item in raw_dates:
            try:
                parsed_dates.append(date.fromisoformat(item))
            except ValueError:
                pass

        try:
            success, message = save_therapist_schedule_for_days(
                therapist_id=therapist_id,
                selected_dates=parsed_dates,
                start_hour=form.start_hour.data,
                end_hour=form.end_hour.data,
            )
            if success:
                flash(message, "success")
                first_day = min(parsed_dates)
                return redirect(
                    url_for(
                        "admin.therapist_details",
                        therapist_id=therapist_id,
                        tab="schedule",
                        year=first_day.year,
                        month=first_day.month,
                        day=first_day.isoformat(),
                    )
                )
            flash(message, "danger")
        except SQLAlchemyError:
            flash("Błąd bazy danych podczas zapisywania grafiku.", "danger")

    calendar_data = build_therapist_month_calendar(
        therapist=therapist,
        year=year,
        month=month,
    )

    return render_template(
        "admin/manage_schedule.html",
        therapist=therapist,
        form=form,
        calendar_data=calendar_data,
        schedule_rules=CLINIC_SCHEDULE_TABLE,
        specializations_table=SPECIALIZATIONS_TABLE,
    )


@admin_bp.route("/staff/<int:therapist_id>/schedule/cancel-day", methods=["POST"])
@login_required
@role_required("admin")
def cancel_therapist_day_route(therapist_id: int):
    """Odwołuje cały dzień pracy terapeuty (wraz z ewentualnymi wizytami w tym dniu)."""
    day_str = request.form.get("work_date", "")
    try:
        work_date = date.fromisoformat(day_str)
        success, message = cancel_therapist_day(therapist_id, work_date)
        flash(message, "info" if success else "warning")
        return redirect(
            url_for(
                "admin.therapist_details",
                therapist_id=therapist_id,
                tab="schedule",
                year=work_date.year,
                month=work_date.month,
                day=work_date.isoformat(),
            )
        )
    except (ValueError, SQLAlchemyError):
        flash("Nie udało się odwołać wybranego dnia pracy.", "danger")
        return redirect(
            url_for("admin.therapist_details", therapist_id=therapist_id, tab="schedule")
        )


@admin_bp.route("/staff/<int:therapist_id>/reservations/<int:reservation_id>/cancel", methods=["POST"])
@login_required
@role_required("admin")
def cancel_therapist_reservation_route(therapist_id: int, reservation_id: int):
    """Odwołuje pojedynczą wizytę z poziomu grafiku lub zakładki nadchodzących wizyt."""
    return_tab = request.form.get("return_tab", "schedule")
    day_str = request.form.get("work_date", "")

    try:
        success, message = cancel_single_reservation(therapist_id, reservation_id)
        flash(message, "info" if success else "warning")
    except SQLAlchemyError:
        flash("Błąd bazy danych podczas odwoływania wizyty.", "danger")

    if return_tab == "visits":
        return redirect(
            url_for("admin.therapist_details", therapist_id=therapist_id, tab="visits")
        )

    if day_str:
        try:
            d = date.fromisoformat(day_str)
            return redirect(
                url_for(
                    "admin.therapist_details",
                    therapist_id=therapist_id,
                    tab="schedule",
                    year=d.year,
                    month=d.month,
                    day=d.isoformat(),
                )
            )
        except ValueError:
            pass

    return redirect(
        url_for("admin.therapist_details", therapist_id=therapist_id, tab="schedule")
    )