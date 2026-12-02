from datetime import date, datetime
from decimal import Decimal

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from app.clinic_settings import CLINIC_SCHEDULE_TABLE, SPECIALIZATIONS_TABLE
from app.database import db
from app.database.models import Patient, Reservation, Schedule
from app.web import role_required
from app.web.forms.admin_forms import (
    AddTherapistStep1Form,
    AddTherapistStep2Form,
    BalanceAdjustmentForm,
    ManageScheduleForm,
)
from app.web.services.payment_service import (
    adjust_wallet_balance_for_testing,
    ensure_patient_wallet_ready,
    ensure_therapist_wallet_ready,
    get_therapist_wallet_transactions,
    settle_on_site_payment,
)
from app.web.services.schedule_service import (
    build_therapist_dashboard_context,
    build_therapist_month_calendar,
    cancel_single_reservation,
    cancel_therapist_day,
    get_hour_choices,
    get_today_schedule_constraints,
    save_therapist_schedule_for_days,
)
from app.web.services.staff_service import (
    create_therapist_with_account,
    deactivate_therapist,
    find_therapists_by_full_name,
    get_active_specializations,
    get_all_therapists,
    get_therapist_by_id,
    reactivate_therapist,
)
from app.web.services.system_service import get_system_diagnostics

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


# ==============================================================================
# 1. DIAGNOSTYKA SYSTEMU I STATUS BAZY DANYCH
# ==============================================================================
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

    # 1. Tworzymy obiekt odpowiedzi Flask (zamiast od razu robić return)
    response = jsonify(
        {
            "status": "ok" if http_code == 200 else "degraded",
            "database": diagnostics["db_name"],
            "connected": db_status["connected"],
            "mysql_version": db_status["mysql_version"],
            "all_tables_ready": db_status["all_tables_ready"],
            "tables": db_status["tables"],
            "checked_at": db_status.get("checked_at"),
            "error": db_status["error"],
        }
    )

    # 2. Ustawiamy kod statusu HTTP oraz nagłówek odpowiedzi
    response.status_code = http_code
    response.headers["Cache-Control"] = "no-store"

    # 3. Zwracamy gotowy obiekt odpowiedzi
    return response


# ==============================================================================
# 2. ZARZĄDZANIE PRACOWNIKAMI (LISTA, PANEL TERAPEUTY, PODGLĄD PROFILU)
# ==============================================================================
@admin_bp.route("/staff")
@login_required
@role_required("admin")
def manage_staff():
    """Zakładka zarządzania pracownikami z tabelą aktywnych terapeutów."""
    therapists = get_all_therapists(include_inactive=False)
    return render_template("admin/staff.html", therapists=therapists)


@admin_bp.route("/staff/<int:therapist_id>")
@login_required
@role_required("admin")
def therapist_details(therapist_id: int):
    """
    Wyświetla administratorowi dokładny widok panelu wybranego terapeuty
    (identyczny z widokiem po zalogowaniu na konto terapeuty) wraz z dostępem do podglądu profilu.
    """
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono aktywnego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    return render_template(
        "therapist/dashboard.html",
        **build_therapist_dashboard_context(therapist, is_admin_preview=True),
    )


@admin_bp.route("/staff/<int:therapist_id>/profile")
@login_required
@role_required("admin")
def therapist_profile(therapist_id: int):
    """Podgląd profilu wybranego terapeuty dostępny dla administratora (tylko do odczytu)."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono wybranego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    ensure_therapist_wallet_ready(therapist.therapist_id)
    now = datetime.now()

    upcoming_count = db.session.scalar(
        db.select(db.func.count(Reservation.reservation_id))
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist.therapist_id,
            Reservation.is_active.is_(True),
            Reservation.status == "CONFIRMED",
            Reservation.end_at >= now,
        )
    ) or 0

    completed_count = db.session.scalar(
        db.select(db.func.count(Reservation.reservation_id))
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist.therapist_id,
            Reservation.is_active.is_(True),
            Reservation.status == "CONFIRMED",
            Reservation.end_at < now,
        )
    ) or 0

    active_schedules_count = db.session.scalar(
        db.select(db.func.count(Schedule.schedule_id)).where(
            Schedule.therapist_id == therapist.therapist_id,
            Schedule.is_active.is_(True),
            Schedule.end_at >= now,
        )
    ) or 0

    active_specializations = [
        {
            "name": link.specialization.name,
            "price": f"{Decimal(link.price):.2f} PLN",
        }
        for link in therapist.therapist_specializations
        if link.is_active and link.specialization and link.specialization.is_active
    ]

    transactions = get_therapist_wallet_transactions(therapist.therapist_id)

    return render_template(
        "admin/therapist_profile.html",
        therapist=therapist,
        user=therapist.user,
        wallet_balance=f"{Decimal(therapist.balance):.2f}",
        active_specializations=active_specializations,
        transactions=transactions,
        stats={
            "upcoming_visits": upcoming_count,
            "completed_visits": completed_count,
            "active_schedules": active_schedules_count,
        },
    )


@admin_bp.route("/staff/add", methods=["GET", "POST"])
@login_required
@role_required("admin")
def add_therapist():
    """Dwuetapowe dodawanie lub reaktywacja terapeuty."""
    step = request.form.get("wizard_step", "1")
    step1_form = AddTherapistStep1Form()
    step2_form = AddTherapistStep2Form()

    specializations = get_active_specializations()
    step2_form.specialization_ids.choices = [
        (spec.specialization_id, spec.name) for spec in specializations
    ]

    active_duplicate_warning = None

    if request.method == "POST":
        if step == "1" and step1_form.validate_on_submit():
            first_name = step1_form.first_name.data.strip()
            last_name = step1_form.last_name.data.strip()
            force_new = request.form.get("force_new") == "1"

            lookup = find_therapists_by_full_name(first_name, last_name)
            inactive_match = lookup["inactive_therapist"]
            active_match = lookup["active_therapist"]

            if inactive_match is not None and not force_new:
                try:
                    ok, message = reactivate_therapist(inactive_match.therapist_id)
                    flash(message, "success" if ok else "danger")
                    return redirect(url_for("admin.manage_staff"))
                except SQLAlchemyError:
                    db.session.rollback()
                    flash("Wystąpił błąd podczas reaktywacji konta terapeuty.", "danger")
                    return redirect(url_for("admin.manage_staff"))

            if active_match is not None and not force_new:
                active_duplicate_warning = active_match
                return render_template(
                    "admin/add_therapist.html",
                    wizard_step=1,
                    step1_form=step1_form,
                    step2_form=step2_form,
                    active_duplicate_warning=active_duplicate_warning,
                )

            step2_form.first_name.data = first_name
            step2_form.last_name.data = last_name
            step2_form.login_identifier.data = f"{first_name.lower()}.{last_name.lower()}@KlinikaMed.pl"

            return render_template(
                "admin/add_therapist.html",
                wizard_step=2,
                step1_form=step1_form,
                step2_form=step2_form,
                active_duplicate_warning=None,
            )

        if step == "2":
            if step2_form.validate_on_submit():
                try:
                    ok, message = create_therapist_with_account(
                        first_name=step2_form.first_name.data,
                        last_name=step2_form.last_name.data,
                        login_identifier=step2_form.login_identifier.data,
                        raw_password=step2_form.password.data,
                        specialization_ids=step2_form.specialization_ids.data,
                        license_number=step2_form.license_number.data or "",
                    )
                    if ok:
                        flash(message, "success")
                        return redirect(url_for("admin.manage_staff"))
                    flash(message, "danger")
                except SQLAlchemyError:
                    db.session.rollback()
                    flash("Wystąpił błąd bazy danych podczas tworzenia konta terapeuty.", "danger")

            return render_template(
                "admin/add_therapist.html",
                wizard_step=2,
                step1_form=step1_form,
                step2_form=step2_form,
                active_duplicate_warning=None,
            )

    return render_template(
        "admin/add_therapist.html",
        wizard_step=1,
        step1_form=step1_form,
        step2_form=step2_form,
        active_duplicate_warning=None,
    )


@admin_bp.route("/staff/<int:therapist_id>/deactivate", methods=["POST"])
@login_required
@role_required("admin")
def deactivate_therapist_route(therapist_id: int):
    """Ustawia status terapeuty na nieaktywny (bez usuwania rekordu z bazy danych)."""
    try:
        ok, message = deactivate_therapist(therapist_id)
        flash(message, "info" if ok else "warning")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Błąd bazy danych podczas zmiany statusu terapeuty.", "danger")

    return redirect(url_for("admin.manage_staff"))


# ==============================================================================
# 3. GRAFIK, ODWOŁYWANIE WIZYT I ROZLICZENIA Z POZIOMU PODGLĄDU TERAPEUTY
# ==============================================================================
@admin_bp.route("/staff/<int:therapist_id>/schedule/manage", methods=["GET", "POST"])
@login_required
@role_required("admin")
def manage_therapist_schedule(therapist_id: int):
    """Interaktywny kalendarz wyboru dni i godzin pracy terapeuty."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono aktywnego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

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
            db.session.rollback()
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
        today_constraints=today_constraints,
    )


@admin_bp.route("/staff/<int:therapist_id>/schedule/cancel-day", methods=["POST"])
@login_required
@role_required("admin")
def cancel_therapist_day_route(therapist_id: int):
    """Odwołuje cały dzień pracy terapeuty wraz ze zwrotem środków pacjentom."""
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
        db.session.rollback()
        flash("Nie udało się odwołać wybranego dnia pracy.", "danger")
        return redirect(
            url_for("admin.therapist_details", therapist_id=therapist_id, tab="schedule")
        )


@admin_bp.route("/staff/<int:therapist_id>/reservations/<int:reservation_id>/cancel", methods=["POST"])
@login_required
@role_required("admin")
def cancel_therapist_reservation_route(therapist_id: int, reservation_id: int):
    """Odwołuje pojedynczą wizytę."""
    return_tab = request.form.get("return_tab", "schedule")
    day_str = request.form.get("work_date", "")

    try:
        success, message = cancel_single_reservation(therapist_id, reservation_id)
        flash(message, "info" if success else "warning")
    except SQLAlchemyError:
        db.session.rollback()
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


@admin_bp.route("/staff/<int:therapist_id>/reservations/<int:reservation_id>/settle-onsite", methods=["POST"])
@login_required
@role_required("admin")
def settle_therapist_onsite_route(therapist_id: int, reservation_id: int):
    """Potwierdza uregulowanie płatności na miejscu z poziomu podglądu panelu terapeuty."""
    try:
        ok, msg = settle_on_site_payment(therapist_id, reservation_id)
        flash(msg, "success" if ok else "danger")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd podczas rozliczania płatności na miejscu.", "danger")

    return redirect(
        url_for("admin.therapist_details", therapist_id=therapist_id, tab="completed")
    )


# ==============================================================================
# 4. NARZĘDZIE TESTOWE SALD
# ==============================================================================
@admin_bp.route("/balance-tester", methods=["GET", "POST"])
@login_required
@role_required("admin")
def balance_tester():
    """Narzędzie testowe administratora do dodawania i odejmowania środków z sald."""
    patients = list(
        db.session.scalars(
            db.select(Patient)
            .where(Patient.is_active.is_(True))
            .options(joinedload(Patient.user))
            .order_by(Patient.patient_id.asc())
        ).unique().all()
    )
    therapists = get_all_therapists(include_inactive=False)

    for p in patients:
        ensure_patient_wallet_ready(p.patient_id)
    for t in therapists:
        ensure_therapist_wallet_ready(t.therapist_id)

    form = BalanceAdjustmentForm()
    choices: list[tuple[str, str]] = []
    for p in patients:
        choices.append(
            (
                f"patient:{p.patient_id}",
                f"[PACJENT] {p.user.full_name} ({p.user.email}) — {Decimal(p.balance):.2f} PLN",
            )
        )
    for t in therapists:
        choices.append(
            (
                f"therapist:{t.therapist_id}",
                f"[TERAPEUTA] {t.user.full_name} ({t.user.email}) — {Decimal(t.balance):.2f} PLN",
            )
        )

    form.target_account.choices = choices

    if form.validate_on_submit():
        raw_target = form.target_account.data
        try:
            acc_type, raw_id = raw_target.split(":", 1)
            profile_id = int(raw_id)
            ok, message = adjust_wallet_balance_for_testing(
                account_type=acc_type,
                profile_id=profile_id,
                operation=form.operation.data,
                amount=Decimal(form.amount.data),
                note=form.note.data or "",
            )
            flash(message, "success" if ok else "danger")
            return redirect(url_for("admin.balance_tester"))
        except (ValueError, SQLAlchemyError):
            db.session.rollback()
            flash("Wystąpił błąd podczas wykonywania operacji testowej na saldzie.", "danger")

    return render_template(
        "admin/balance_tester.html",
        form=form,
        patients=patients,
        therapists=therapists,
    )