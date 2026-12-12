from datetime import date, datetime
from decimal import Decimal
import os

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
from flask_login import login_required
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from app.clinic_settings import CLINIC_SCHEDULE_TABLE, SPECIALIZATIONS_TABLE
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
from app.web.forms.admin_forms import (
    AddTherapistStep1Form,
    AddTherapistStep2Form,
    BalanceAdjustmentForm,
    ManageScheduleForm,
)
from app.web.routes.therapist_routes import (
    _build_completed_visits,
    _build_therapist_transactions,
    _get_completed_visits_suggestions,
    _get_therapist_transactions_suggestions,
    _render_completed_visits_ajax_payload,
    _render_therapist_transactions_ajax_payload,
)
from app.web.services.booking_service import (
    build_patient_booking_calendar,
    reschedule_confirmed_reservation,
)
from app.web.services.payment_service import (
    adjust_wallet_balance_for_testing,
    ensure_patient_wallet_ready,
    ensure_therapist_wallet_ready,
    settle_on_site_payment,
)
from app.web.services.schedule_service import (
    POLISH_WEEKDAYS,
    build_therapist_dashboard_context,
    build_therapist_month_calendar,
    cancel_single_reservation,
    cancel_therapist_day,
    clear_therapist_schedule_for_days,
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
    get_patient_search_suggestions,
    get_staff_search_suggestions,
    get_therapist_by_id,
    reactivate_therapist,
    search_active_patients,
    search_active_therapists,
)
from app.web.services.system_service import get_system_diagnostics

try:
    from app.clinic_settings import CALENDAR_UI_TABLE
except ImportError:
    CALENDAR_UI_TABLE = {}

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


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


def _resolve_specialization_price(spec: Specialization) -> Decimal:
    """Wyznacza domyślną stawkę dla danej specjalizacji na podstawie ustawień kliniki lub bazy."""
    if isinstance(SPECIALIZATIONS_TABLE, dict):
        entry = SPECIALIZATIONS_TABLE.get(spec.name) or SPECIALIZATIONS_TABLE.get(spec.specialization_id)
        if isinstance(entry, dict) and ("price" in entry or "default_price" in entry):
            return Decimal(str(entry.get("price") or entry.get("default_price")))
        if isinstance(entry, (int, float, Decimal, str)):
            return Decimal(str(entry))
    elif isinstance(SPECIALIZATIONS_TABLE, (list, tuple)):
        for item in SPECIALIZATIONS_TABLE:
            if isinstance(item, dict) and (
                item.get("name") == spec.name
                or item.get("specialization_id") == spec.specialization_id
            ):
                raw_price = item.get("price") or item.get("default_price")
                if raw_price is not None:
                    return Decimal(str(raw_price))

    existing_rate = db.session.scalar(
        db.select(TherapistSpecialization.price)
        .where(TherapistSpecialization.specialization_id == spec.specialization_id)
        .limit(1)
    )
    if existing_rate is not None:
        return Decimal(str(existing_rate))

    return Decimal("150.00")


def _render_staff_ajax_payload(search_query: str, page: int) -> dict[str, object]:
    """Renderuje fragmenty HTML tabeli pracowników oraz przycisków paginacji dla zapytań AJAX."""
    therapists, staff_pagination = search_active_therapists(
        search_query=search_query,
        page=page,
    )

    pagination_params = {
        "q": search_query if search_query else None,
    }

    prev_html = ""
    next_html = ""
    if staff_pagination and staff_pagination.total_items > 0:
        render_prev = get_template_attribute("table_pagination.html", "render_prev_page_button")
        render_next = get_template_attribute("table_pagination.html", "render_next_page_button")
        prev_html = str(render_prev(staff_pagination, "admin.manage_staff", pagination_params))
        next_html = str(render_next(staff_pagination, "admin.manage_staff", pagination_params))

    results_html = render_template(
        "admin/staff_table.html",
        therapists=therapists,
        staff_pagination=staff_pagination,
        staff_search_query=search_query,
    )

    return {
        "prev_html": prev_html,
        "next_html": next_html,
        "results_html": results_html,
        "page": staff_pagination.page if staff_pagination else 1,
        "total_items": staff_pagination.total_items if staff_pagination else 0,
    }


# ==============================================================================
# 1. DIAGNOSTYKA SYSTEMU I STATUS BAZY DANYCH
# ==============================================================================
@admin_bp.route("/")
@login_required
@role_required("admin")
def dashboard():
    """Główny widok panelu administratora wraz ze statusem bazy danych i raportem z widoku SQL."""
    diagnostics = get_system_diagnostics()

    revenue_summary = []
    try:
        revenue_summary = (
            db.session.execute(
                text("SELECT * FROM v_therapist_revenue_summary ORDER BY total_revenue DESC")
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        db.session.rollback()
        try:
            from app.database.sql_objects import create_sql_views_and_procedures

            create_sql_views_and_procedures()
            revenue_summary = (
                db.session.execute(
                    text("SELECT * FROM v_therapist_revenue_summary ORDER BY total_revenue DESC")
                )
                .mappings()
                .all()
            )
        except SQLAlchemyError:
            db.session.rollback()
            revenue_summary = []

    return render_template(
        "admin/dashboard.html",
        diagnostics=diagnostics,
        revenue_summary=revenue_summary,
    )


@admin_bp.route("/health")
@login_required
@role_required("admin")
def health_check():
    """Endpoint diagnostyczny JSON dostępny wyłącznie dla administratora."""
    diagnostics = get_system_diagnostics()
    db_status = diagnostics["db_status"]
    http_code = 200 if db_status["connected"] and db_status["all_tables_ready"] else 503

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
    response.status_code = http_code
    response.headers["Cache-Control"] = "no-store"
    return response


# ==============================================================================
# 2. ZARZĄDZANIE PRACOWNIKAMI (LISTA, PANEL TERAPEUTY, PODGLĄD I EDYCJA PROFILU)
# ==============================================================================
@admin_bp.route("/staff")
@login_required
@role_required("admin")
def manage_staff():
    """Zakładka zarządzania pracownikami z wyszukiwarką i stronicowaną tabelą terapeutów."""
    staff_search_query = request.args.get("q", default="", type=str).strip()
    staff_page = request.args.get("page", default=1, type=int)

    therapists, staff_pagination = search_active_therapists(
        search_query=staff_search_query,
        page=staff_page,
    )

    return render_template(
        "admin/staff.html",
        therapists=therapists,
        staff_pagination=staff_pagination,
        staff_search_query=staff_search_query,
    )


@admin_bp.route("/staff/suggestions", methods=["GET"])
@login_required
@role_required("admin")
def staff_suggestions():
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania w liście pracowników."""
    q = request.args.get("q", default="", type=str)
    suggestions = get_staff_search_suggestions(raw_query=q, limit=3)
    return jsonify({"suggestions": suggestions})


@admin_bp.route("/staff/search", methods=["GET"])
@login_required
@role_required("admin")
def staff_search():
    """Dynamicznie zwraca przefiltrowaną tabelę terapeutów oraz paginację (AJAX)."""
    q = request.args.get("q", default="", type=str).strip()
    page = request.args.get("page", default=1, type=int)

    payload = _render_staff_ajax_payload(search_query=q, page=page)
    return jsonify(payload)


@admin_bp.route("/staff/<int:therapist_id>")
@login_required
@role_required("admin")
def therapist_details(therapist_id: int):
    """Wyświetla administratorowi dokładny widok panelu wybranego terapeuty."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono aktywnego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    context = build_therapist_dashboard_context(therapist, is_admin_preview=True)
    completed_search_query = request.args.get("q", default="", type=str).strip()
    completed_page = request.args.get("page", default=1, type=int)

    if context.get("active_tab") == "completed":
        completed_visits, completed_pagination = _build_completed_visits(
            therapist_id=therapist.therapist_id,
            search_query=completed_search_query,
            page=completed_page,
        )
        context["completed_visits"] = completed_visits
        context["completed_pagination"] = completed_pagination
        context["completed_search_query"] = completed_search_query
    else:
        context.setdefault("completed_pagination", None)
        context.setdefault("completed_search_query", "")

    return render_template(
        "therapist/dashboard.html",
        **context,
    )


@admin_bp.route("/staff/<int:therapist_id>/completed-visits/suggestions", methods=["GET"])
@login_required
@role_required("admin")
def therapist_completed_visits_suggestions(therapist_id: int):
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania w podglądzie terapeuty."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        return jsonify({"suggestions": []}), 404

    q = request.args.get("q", default="", type=str)
    suggestions = _get_completed_visits_suggestions(
        therapist_id=therapist.therapist_id,
        raw_query=q,
        limit=3,
    )
    return jsonify({"suggestions": suggestions})


@admin_bp.route("/staff/<int:therapist_id>/completed-visits/search", methods=["GET"])
@login_required
@role_required("admin")
def therapist_completed_visits_search(therapist_id: int):
    """Dynamicznie zwraca przefiltrowaną tabelę zakończonych wizyt w podglądzie admina (AJAX)."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        return jsonify({"error": "Nie znaleziono aktywnego terapeuty."}), 404

    q = request.args.get("q", default="", type=str).strip()
    page = request.args.get("page", default=1, type=int)

    payload = _render_completed_visits_ajax_payload(
        therapist=therapist,
        search_query=q,
        page=page,
        is_admin_preview=True,
    )
    return jsonify(payload)


@admin_bp.route("/staff/<int:therapist_id>/profile")
@login_required
@role_required("admin")
def therapist_profile(therapist_id: int):
    """Podgląd profilu wybranego terapeuty z możliwością edycji specjalizacji przez administratora."""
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

    links_by_spec_id = {
        link.specialization_id: link for link in therapist.therapist_specializations
    }

    link_ids = [link.therapist_specialization_id for link in therapist.therapist_specializations]
    upcoming_counts_by_link_id: dict[int, int] = {}
    if link_ids:
        rows = db.session.execute(
            db.select(
                Reservation.therapist_specialization_id,
                db.func.count(Reservation.reservation_id),
            )
            .where(
                Reservation.therapist_specialization_id.in_(link_ids),
                Reservation.is_active.is_(True),
                Reservation.status == "CONFIRMED",
                Reservation.end_at >= now,
            )
            .group_by(Reservation.therapist_specialization_id)
        ).all()
        upcoming_counts_by_link_id = {int(row[0]): int(row[1]) for row in rows}

    active_specializations = [
        {
            "name": link.specialization.name,
            "price": f"{Decimal(link.price):.2f} PLN",
        }
        for link in therapist.therapist_specializations
        if link.is_active and link.specialization and link.specialization.is_active
    ]

    all_specializations = []
    for spec in get_active_specializations():
        existing_link = links_by_spec_id.get(spec.specialization_id)
        is_assigned = bool(existing_link and existing_link.is_active)
        price_val = (
            Decimal(existing_link.price)
            if existing_link is not None
            else _resolve_specialization_price(spec)
        )
        upcoming_visits = (
            upcoming_counts_by_link_id.get(existing_link.therapist_specialization_id, 0)
            if existing_link is not None
            else 0
        )
        all_specializations.append(
            {
                "specialization_id": spec.specialization_id,
                "name": spec.name,
                "price": f"{price_val:.2f} PLN",
                "is_assigned": is_assigned,
                "upcoming_visits": upcoming_visits,
            }
        )

    tx_search_query = request.args.get("q", default="", type=str).strip()
    tx_page = request.args.get("page", default=1, type=int)
    transactions, tx_pagination = _build_therapist_transactions(
        therapist_id=therapist.therapist_id,
        search_query=tx_search_query,
        page=tx_page,
    )
    avatar_version = _get_therapist_avatar_version(therapist.therapist_id)

    return render_template(
        "admin/therapist_profile.html",
        therapist=therapist,
        user=therapist.user,
        wallet_balance=f"{Decimal(therapist.balance):.2f}",
        active_specializations=active_specializations,
        all_specializations=all_specializations,
        transactions=transactions,
        tx_pagination=tx_pagination,
        tx_search_query=tx_search_query,
        is_admin_preview=True,
        avatar_version=avatar_version,
        stats={
            "upcoming_visits": upcoming_count,
            "completed_visits": completed_count,
            "active_schedules": active_schedules_count,
        },
    )


@admin_bp.route("/staff/<int:therapist_id>/profile/transactions/suggestions", methods=["GET"])
@login_required
@role_required("admin")
def therapist_profile_transactions_suggestions(therapist_id: int):
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania w historii transakcji w podglądzie admina."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        return jsonify({"suggestions": []}), 404

    q = request.args.get("q", default="", type=str)
    suggestions = _get_therapist_transactions_suggestions(
        therapist_id=therapist.therapist_id,
        raw_query=q,
        limit=3,
    )
    return jsonify({"suggestions": suggestions})


@admin_bp.route("/staff/<int:therapist_id>/profile/transactions/search", methods=["GET"])
@login_required
@role_required("admin")
def therapist_profile_transactions_search(therapist_id: int):
    """Dynamicznie zwraca przefiltrowaną historię transakcji w podglądzie profilu admina (AJAX)."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        return jsonify({"error": "Nie znaleziono wybranego terapeuty."}), 404

    q = request.args.get("q", default="", type=str).strip()
    page = request.args.get("page", default=1, type=int)

    payload = _render_therapist_transactions_ajax_payload(
        therapist=therapist,
        search_query=q,
        page=page,
        is_admin_preview=True,
    )
    return jsonify(payload)


@admin_bp.route("/staff/<int:therapist_id>/avatar/delete", methods=["POST"])
@login_required
@role_required("admin")
def delete_therapist_avatar(therapist_id: int):
    """Usuwa zdjęcie profilowe terapeuty przez administratora."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono wybranego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    target_path = _get_therapist_avatar_path(therapist.therapist_id)
    try:
        if os.path.isfile(target_path):
            os.remove(target_path)
            flash("Zdjęcie profilowe terapeuty zostało usunięte.", "info")
        else:
            flash("Ten terapeuta nie ma ustawionego zdjęcia profilowego.", "warning")
    except OSError:
        flash("Wystąpił błąd podczas usuwania zdjęcia z serwera.", "danger")

    return redirect(url_for("admin.therapist_profile", therapist_id=therapist_id))


@admin_bp.route("/staff/<int:therapist_id>/specializations", methods=["POST"])
@login_required
@role_required("admin")
def update_therapist_specializations(therapist_id: int):
    """Zapisuje nową listę aktywnych specjalizacji przypisanych do terapeuty."""
    therapist = get_therapist_by_id(therapist_id)
    if therapist is None:
        flash("Nie znaleziono wybranego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    raw_ids = request.form.getlist("specialization_ids")
    selected_ids: set[int] = set()
    for token in raw_ids:
        try:
            selected_ids.add(int(token))
        except ValueError:
            continue

    active_specs = get_active_specializations()
    active_specs_by_id = {spec.specialization_id: spec for spec in active_specs}
    valid_selected_ids = selected_ids & set(active_specs_by_id.keys())

    links_to_remove = [
        link
        for link in therapist.therapist_specializations
        if link.is_active and link.specialization_id not in valid_selected_ids
    ]

    now = datetime.now()
    affected_confirmed_reservations: list[Reservation] = []
    affected_pending_reservations: list[Reservation] = []

    if links_to_remove:
        removed_link_ids = [link.therapist_specialization_id for link in links_to_remove]

        affected_confirmed_reservations = list(
            db.session.scalars(
                db.select(Reservation)
                .where(
                    Reservation.therapist_specialization_id.in_(removed_link_ids),
                    Reservation.is_active.is_(True),
                    Reservation.status == "CONFIRMED",
                    Reservation.end_at >= now,
                )
                .order_by(Reservation.start_at.asc())
            ).all()
        )

        affected_pending_reservations = list(
            db.session.scalars(
                db.select(Reservation).where(
                    Reservation.therapist_specialization_id.in_(removed_link_ids),
                    Reservation.is_active.is_(True),
                    Reservation.status == "PENDING",
                )
            ).all()
        )

    confirm_cancel = request.form.get("confirm_cancel") == "1"
    if affected_confirmed_reservations and not confirm_cancel:
        affected_link_ids_with_visits = {
            res.therapist_specialization_id for res in affected_confirmed_reservations
        }
        affected_spec_names = [
            link.specialization.name
            for link in links_to_remove
            if link.therapist_specialization_id in affected_link_ids_with_visits
            and link.specialization is not None
        ]
        flash(
            f"Nie zapisano zmian: usunięcie specjalizacji ({', '.join(affected_spec_names)}) "
            f"wymaga potwierdzenia odwołania {len(affected_confirmed_reservations)} zaplanowanych wizyt.",
            "warning",
        )
        return redirect(url_for("admin.therapist_profile", therapist_id=therapist_id))

    try:
        cancelled_count = 0
        for res in affected_confirmed_reservations:
            ok, msg = cancel_single_reservation(therapist.therapist_id, res.reservation_id)
            if not ok:
                db.session.rollback()
                flash(
                    f"Nie udało się odwołać wizyty #{res.reservation_id} ({msg}). Zmiany nie zostały zapisane.",
                    "danger",
                )
                return redirect(url_for("admin.therapist_profile", therapist_id=therapist_id))
            cancelled_count += 1

        for pending_res in affected_pending_reservations:
            pending_res.status = "CANCELLED"
            pending_res.is_active = False
            pending_res.cancelled_at = now
            pending_res.cancellation_reason = "Specjalizacja została usunięta z profilu terapeuty."

        handled_ids: set[int] = set()
        for link in therapist.therapist_specializations:
            if link.specialization_id in valid_selected_ids:
                link.is_active = True
                handled_ids.add(link.specialization_id)
            else:
                link.is_active = False

        for spec_id in valid_selected_ids - handled_ids:
            spec_obj = active_specs_by_id[spec_id]
            db.session.add(
                TherapistSpecialization(
                    therapist_id=therapist.therapist_id,
                    specialization_id=spec_id,
                    price=_resolve_specialization_price(spec_obj),
                    is_active=True,
                )
            )

        db.session.commit()

        if cancelled_count > 0:
            flash(
                f"Zaktualizowano specjalizacje terapeuty oraz odwołano {cancelled_count} zaplanowanych wizyt.",
                "success",
            )
        else:
            flash("Zaktualizowano specjalizacje terapeuty.", "success")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas zapisywania specjalizacji.", "danger")

    return redirect(url_for("admin.therapist_profile", therapist_id=therapist_id))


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

    return_q = request.form.get("q", "").strip()
    return_page = request.form.get("page", type=int)

    return redirect(
        url_for(
            "admin.manage_staff",
            q=return_q or None,
            page=return_page if return_page and return_page > 1 else None,
        )
    )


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
        action = request.form.get("action", "save").strip()

        try:
            if action == "clear":
                success, message = clear_therapist_schedule_for_days(
                    therapist_id=therapist_id,
                    selected_dates=parsed_dates,
                )
            else:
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


@admin_bp.route(
    "/staff/therapists/<int:therapist_id>/reservations/<int:reservation_id>/reschedule-calendar",
    methods=["GET"],
)
@login_required
@role_required("admin")
def reschedule_therapist_calendar_data(therapist_id: int, reservation_id: int):
    """Zwraca dane kalendarza dostępnych terminów dla administratora w panelu terapeuty."""
    from app.web.services.booking_service import get_reschedule_calendar_payload

    year = request.args.get("year", type=int)
    month = request.args.get("month", type=int)

    ok, payload = get_reschedule_calendar_payload(
        reservation_id=reservation_id,
        year=year,
        month=month,
        therapist_id=therapist_id,
    )
    return jsonify({"ok": ok, **payload}), (200 if ok else 400)


@admin_bp.route(
    "/staff/therapists/<int:therapist_id>/reservations/<int:reservation_id>/reschedule",
    methods=["GET", "POST"],
)
@login_required
@role_required("admin")
def reschedule_therapist_reservation_route(therapist_id: int, reservation_id: int):
    """Podstrona przełożenia potwierdzonej wizyty pacjenta przez administratora."""
    therapist = db.session.get(Therapist, therapist_id)
    if therapist is None:
        flash("Nie znaleziono wybranego terapeuty.", "warning")
        return redirect(url_for("admin.manage_staff"))

    if request.method == "POST":
        work_date_str = request.form.get("work_date", "").strip()
        start_time_str = request.form.get("start_time", "").strip()

        try:
            ok, msg = reschedule_confirmed_reservation(
                reservation_id=reservation_id,
                new_work_date_str=work_date_str,
                new_start_time_str=start_time_str,
                therapist_id=therapist_id,
            )
            if ok:
                flash(msg, "success")
                return redirect(url_for("admin.therapist_details", therapist_id=therapist_id, tab="visits"))
            flash(msg, "danger")
        except SQLAlchemyError:
            db.session.rollback()
            flash(
                "Wystąpił błąd bazy danych podczas przekładania wizyty. Dotychczasowy termin pozostał bez zmian.",
                "danger",
            )

        return redirect(
            url_for(
                "admin.reschedule_therapist_reservation_route",
                therapist_id=therapist_id,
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
            TherapistSpecialization.therapist_id == therapist_id,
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
        return redirect(url_for("admin.therapist_details", therapist_id=therapist_id, tab="visits"))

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
        is_admin_preview=True,
    )


@admin_bp.route(
    "/therapists/<int:therapist_id>/reservations/<int:reservation_id>/settle-onsite",
    methods=["POST"],
)
@login_required
@role_required("admin")
def settle_therapist_onsite_route(therapist_id: int, reservation_id: int):
    """Potwierdza uregulowanie płatności na miejscu w imieniu terapeuty (podgląd admina)."""
    try:
        ok, message = settle_on_site_payment(
            therapist_id=therapist_id,
            reservation_id=reservation_id,
        )
        flash(message, "success" if ok else "warning")
    except SQLAlchemyError:
        db.session.rollback()
        flash("Wystąpił błąd bazy danych podczas potwierdzania wpłaty.", "danger")

    return_q = request.form.get("q", "").strip()
    return_page = request.form.get("page", type=int)

    return redirect(
        url_for(
            "admin.therapist_details",
            therapist_id=therapist_id,
            tab="completed",
            q=return_q or None,
            page=return_page if return_page and return_page > 1 else None,
        )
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
def _render_patients_ajax_payload(search_query: str, page: int) -> dict[str, object]:
    """Renderuje fragmenty HTML tabeli pacjentów oraz przycisków paginacji dla zapytań AJAX."""
    patients, patients_pagination = search_active_patients(
        search_query=search_query,
        page=page,
    )

    pagination_params = {
        "q": search_query if search_query else None,
    }

    prev_html = ""
    next_html = ""
    if patients_pagination and patients_pagination.total_items > 0:
        render_prev = get_template_attribute("table_pagination.html", "render_prev_page_button")
        render_next = get_template_attribute("table_pagination.html", "render_next_page_button")
        prev_html = str(render_prev(patients_pagination, "admin.manage_patients", pagination_params))
        next_html = str(render_next(patients_pagination, "admin.manage_patients", pagination_params))

    results_html = render_template(
        "admin/patients_results.html",
        patients=patients,
        patients_pagination=patients_pagination,
        patients_search_query=search_query,
    )

    return {
        "prev_html": prev_html,
        "next_html": next_html,
        "results_html": results_html,
        "page": patients_pagination.page if patients_pagination else 1,
        "total_items": patients_pagination.total_items if patients_pagination else 0,
    }


@admin_bp.route("/patients")
@login_required
@role_required("admin")
def manage_patients():
    """Lista aktywnych pacjentów z wyszukiwarką i stronicowaniem do wyboru podglądu."""
    patients_search_query = request.args.get("q", default="", type=str).strip()
    patients_page = request.args.get("page", default=1, type=int)

    patients, patients_pagination = search_active_patients(
        search_query=patients_search_query,
        page=patients_page,
    )

    return render_template(
        "admin/patients_table.html",
        patients=patients,
        patients_pagination=patients_pagination,
        patients_search_query=patients_search_query,
    )


@admin_bp.route("/patients/suggestions", methods=["GET"])
@login_required
@role_required("admin")
def patients_suggestions():
    """Zwraca maksymalnie 3 dynamiczne podpowiedzi wyszukiwania w liście pacjentów."""
    q = request.args.get("q", default="", type=str)
    suggestions = get_patient_search_suggestions(raw_query=q, limit=3)
    return jsonify({"suggestions": suggestions})


@admin_bp.route("/patients/search", methods=["GET"])
@login_required
@role_required("admin")
def patients_search():
    """Dynamicznie zwraca przefiltrowaną tabelę pacjentów oraz paginację (AJAX)."""
    q = request.args.get("q", default="", type=str).strip()
    page = request.args.get("page", default=1, type=int)

    payload = _render_patients_ajax_payload(search_query=q, page=page)
    return jsonify(payload)


@admin_bp.route("/patients/<int:patient_id>/preview")
@login_required
@role_required("admin")
def preview_patient(patient_id: int):
    """Ustawia wybranego pacjenta w sesji administratora i otwiera jego panel."""
    patient = db.session.scalars(
        db.select(Patient)
        .where(Patient.patient_id == patient_id, Patient.is_active.is_(True))
        .options(joinedload(Patient.user))
    ).first()

    if patient is None:
        flash("Nie znaleziono aktywnego profilu wybranego pacjenta.", "warning")
        return redirect(url_for("admin.manage_patients"))

    session["admin_preview_patient_id"] = patient.patient_id
    return redirect(url_for("patient.dashboard"))