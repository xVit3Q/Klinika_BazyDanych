from datetime import date
from decimal import Decimal
import re

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError

from app.clinic_settings import CLINIC_SCHEDULE_TABLE, SPECIALIZATIONS_TABLE
from app.database import db
from app.web import role_required
from app.web.forms.admin_forms import ManageScheduleForm
from app.web.services.holiday_service import get_day_off_entry
from app.web.services.payment_service import (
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
from app.web.services.staff_service import get_therapist_by_id

PHONE_PATTERN = re.compile(r"^[+\d\s\-()]{7,20}$")

therapist_bp = Blueprint("therapist", __name__, url_prefix="/therapist")


def _get_logged_in_therapist():
    if current_user.therapist is None:
        return None
    return get_therapist_by_id(current_user.therapist.therapist_id)


@therapist_bp.route("/")
@login_required
@role_required("therapist")
def dashboard():
    """
    Główny panel terapeuty:
    - 'visits': nadchodzące wizyty (14 dni) z opcją odwołania (pełny zwrot pacjentowi)
    - 'completed': zakończone wizyty + rozliczanie płatności na miejscu
    - 'schedule': interaktywny kalendarz grafiku i zarządzanie dniami
    """
    therapist = _get_logged_in_therapist()
    if therapist is None:
        flash("Nie znaleziono aktywnego profilu terapeuty.", "danger")
        return redirect(url_for("auth.login"))

    return render_template(
        "therapist/dashboard.html",
        **build_therapist_dashboard_context(therapist, is_admin_preview=False),
    )


@therapist_bp.route("/profile", methods=["GET", "POST"])
@login_required
@role_required("therapist")
def profile():
    """
    Profil terapeuty:
    - Imię, nazwisko oraz telefon kontaktowy (edytowalne przez terapeutę)
    - E-mail/login konta, numer licencji PWZ, specjalizacje i saldo (tylko do odczytu)
    - Historia transakcji związanych z wizytami
    """
    therapist = _get_logged_in_therapist()
    if therapist is None:
        flash("Nie znaleziono aktywnego profilu terapeuty.", "danger")
        return redirect(url_for("auth.login"))

    ensure_therapist_wallet_ready(therapist.therapist_id)

    if request.method == "POST":
        raw_first = request.form.get("first_name", "").strip()
        raw_last = request.form.get("last_name", "").strip()
        raw_phone = request.form.get("phone_number", "").strip()

        if not raw_first or not raw_last:
            flash("Imię oraz nazwisko terapeuty nie mogą być puste.", "danger")
            return redirect(url_for("therapist.profile", edit="1"))

        if len(raw_first) > 100 or len(raw_last) > 100:
            flash("Imię i nazwisko mogą zawierać maksymalnie 100 znaków.", "danger")
            return redirect(url_for("therapist.profile", edit="1"))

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
            therapist.user.first_name = raw_first
            therapist.user.last_name = raw_last
            therapist.phone_number = cleaned_phone
            db.session.commit()
            flash("Zapisano zmiany w danych profilu terapeuty.", "success")
            return redirect(url_for("therapist.profile"))
        except SQLAlchemyError:
            db.session.rollback()
            flash("Wystąpił błąd bazy danych podczas zapisywania zmian.", "danger")
            return redirect(url_for("therapist.profile", edit="1"))

    active_specializations = [
        {
            "name": link.specialization.name,
            "price": f"{Decimal(link.price):.2f} PLN",
        }
        for link in therapist.therapist_specializations
        if link.is_active and link.specialization and link.specialization.is_active
    ]

    transactions = get_therapist_wallet_transactions(therapist.therapist_id)
    start_in_edit_mode = request.args.get("edit") == "1"

    return render_template(
        "therapist/profile.html",
        therapist=therapist,
        user=therapist.user,
        wallet_balance=f"{Decimal(therapist.balance):.2f}",
        active_specializations=active_specializations,
        transactions=transactions,
        start_in_edit_mode=start_in_edit_mode,
    )


@therapist_bp.route("/schedule/manage", methods=["GET", "POST"])
@login_required
@role_required("therapist")
def manage_schedule():
    """Ustawianie dostępnych godzin pracy terapeuty z blokadą minionych godzin i świąt."""
    therapist = _get_logged_in_therapist()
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
                is_day_off = (
                    get_day_off_entry(parsed_prefill, therapist_id=therapist.therapist_id)
                    is not None
                )
                if not is_day_off and (
                    parsed_prefill > today
                    or (parsed_prefill == today and today_constraints["can_schedule_today"])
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
        selected_dates = form.parse_selected_dates()
        try:
            ok, msg = save_therapist_schedule_for_days(
                therapist_id=therapist.therapist_id,
                selected_dates=selected_dates,
                start_hour=form.start_hour.data,
                end_hour=form.end_hour.data,
            )
            if ok:
                flash(msg, "success")
                first_date = min(selected_dates)
                return redirect(
                    url_for(
                        "therapist.dashboard",
                        tab="schedule",
                        year=first_date.year,
                        month=first_date.month,
                        day=first_date.isoformat(),
                    )
                )
            flash(msg, "danger")
        except SQLAlchemyError:
            db.session.rollback()
            flash("Błąd bazy danych podczas zapisywania grafiku.", "danger")

    calendar_data = build_therapist_month_calendar(
        therapist=therapist,
        year=year,
        month=month,
        selected_day_str=None,
    )

    return render_template(
        "therapist/manage_schedule.html",
        therapist=therapist,
        form=form,
        calendar_data=calendar_data,
        schedule_rules=CLINIC_SCHEDULE_TABLE,
        specializations_table=SPECIALIZATIONS_TABLE,
        today_constraints=today_constraints,
    )


@therapist_bp.route("/schedule/cancel-day", methods=["POST"])
@login_required
@role_required("therapist")
def cancel_day_route():
    """Odwołuje cały dzień pracy terapeuty i automatycznie zwraca środki opłaconym pacjentom."""
    therapist = _get_logged_in_therapist()
    if therapist is None:
        return redirect(url_for("auth.login"))

    work_date_str = request.form.get("work_date", "").strip()
    try:
        work_date = date.fromisoformat(work_date_str)
    except ValueError:
        flash("Nieprawidłowa data dnia do odwołania.", "danger")
        return redirect(url_for("therapist.dashboard", tab="schedule"))

    try:
        ok, msg = cancel_therapist_day(therapist.therapist_id, work_date)
        flash(msg, "success" if ok else "warning")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd podczas odwoływania dnia pracy.", "danger")

    return redirect(
        url_for(
            "therapist.dashboard",
            tab="schedule",
            year=work_date.year,
            month=work_date.month,
            day=work_date.isoformat(),
        )
    )


@therapist_bp.route("/reservations/<int:reservation_id>/cancel", methods=["POST"])
@login_required
@role_required("therapist")
def cancel_reservation_route(reservation_id: int):
    """Odwołuje pojedynczą wizytę z konta terapeuty i zwraca pełną kwotę pacjentowi."""
    therapist = _get_logged_in_therapist()
    if therapist is None:
        return redirect(url_for("auth.login"))

    return_tab = request.form.get("return_tab", "visits")
    work_date_str = request.form.get("work_date", "").strip()

    try:
        ok, msg = cancel_single_reservation(therapist.therapist_id, reservation_id)
        flash(msg, "success" if ok else "warning")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd podczas odwoływania wizyty.", "danger")

    if return_tab == "schedule" and work_date_str:
        try:
            d = date.fromisoformat(work_date_str)
            return redirect(
                url_for(
                    "therapist.dashboard",
                    tab="schedule",
                    year=d.year,
                    month=d.month,
                    day=d.isoformat(),
                )
            )
        except ValueError:
            pass

    return redirect(url_for("therapist.dashboard", tab="visits"))

@therapist_bp.route("/reservations/<int:reservation_id>/reschedule-calendar", methods=["GET"])
@login_required
@role_required("therapist")
def reschedule_calendar_data(reservation_id: int):
    """Zwraca dane kalendarza dostępnych terminów dla okna przełożenia wizyty przez terapeutę."""
    from app.web.services.booking_service import get_reschedule_calendar_payload

    therapist = current_user.therapist
    if therapist is None:
        return jsonify({"ok": False, "message": "Brak aktywnego profilu terapeuty."}), 401

    year = request.args.get("year", type=int)
    month = request.args.get("month", type=int)

    ok, payload = get_reschedule_calendar_payload(
        reservation_id=reservation_id,
        year=year,
        month=month,
        therapist_id=therapist.therapist_id,
    )
    return jsonify({"ok": ok, **payload}), (200 if ok else 400)


@therapist_bp.route("/reservations/<int:reservation_id>/reschedule", methods=["GET", "POST"])
@login_required
@role_required("therapist")
def reschedule_reservation_route(reservation_id: int):
    """Podstrona przełożenia potwierdzonej wizyty pacjenta w panelu terapeuty."""
    from decimal import Decimal
    from app.database.models import Reservation, TherapistSpecialization
    from app.web.services.booking_service import (
        build_patient_booking_calendar,
        reschedule_confirmed_reservation,
    )
    from app.web.services.schedule_service import POLISH_WEEKDAYS

    try:
        from app.clinic_settings import CALENDAR_UI_TABLE
    except ImportError:
        CALENDAR_UI_TABLE = {}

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
    reservation = db.session.scalars(
        db.select(Reservation)
        .join(
            TherapistSpecialization,
            Reservation.therapist_specialization_id == TherapistSpecialization.therapist_specialization_id,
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
    ).unique().first()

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

@therapist_bp.route("/reservations/<int:reservation_id>/settle-onsite", methods=["POST"])
@login_required
@role_required("therapist")
def settle_onsite_route(reservation_id: int):
    """Potwierdza uregulowanie płatności na miejscu po odbyciu wizyty."""
    therapist = _get_logged_in_therapist()
    if therapist is None:
        return redirect(url_for("auth.login"))

    try:
        ok, msg = settle_on_site_payment(therapist.therapist_id, reservation_id)
        flash(msg, "success" if ok else "danger")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd podczas rozliczania płatności na miejscu.", "danger")

    return redirect(url_for("therapist.dashboard", tab="completed"))