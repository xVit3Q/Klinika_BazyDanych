from flask import Blueprint, flash, jsonify, redirect, render_template, url_for
from flask_login import login_required
from sqlalchemy.exc import SQLAlchemyError

from app.web import role_required
from app.web.forms.admin_forms import AddTherapistForm
from app.web.services.staff_service import (
    create_therapist,
    deactivate_therapist,
    get_active_specializations,
    get_active_therapists,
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
    """Okno formularza dodawania nowego terapeuty i przypisywania specjalizacji."""
    form = AddTherapistForm()
    specializations = get_active_specializations()
    form.specializations.choices = [
        (spec.specialization_id, spec.name) for spec in specializations
    ]

    if form.validate_on_submit():
        try:
            therapist = create_therapist(
                first_name=form.first_name.data,
                last_name=form.last_name.data,
                specialization_ids=form.specializations.data,
            )
            flash(f"Dodano terapeutę: {therapist.user.full_name}.", "success")
            return redirect(url_for("admin.manage_staff"))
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