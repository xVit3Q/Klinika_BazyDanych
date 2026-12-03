from datetime import date

from flask import Blueprint, flash, redirect, render_template, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.exc import SQLAlchemyError

from app.database.models import User
from app.database.repositories import UserRepository
from app.web.forms.auth_forms import LoginForm, PatientRegisterForm
from app.web.services.auth_service import register_patient

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


def _redirect_for_user(user: User):
    """Kieruje zalogowanego użytkownika do właściwego panelu na podstawie jego roli."""
    if user.is_admin:
        return redirect(url_for("admin.dashboard"))
    if user.is_therapist:
        return redirect(url_for("therapist.dashboard"))
    return redirect(url_for("patient.dashboard"))


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Obsługa logowania administratora oraz pacjentów."""
    if current_user.is_authenticated:
        return _redirect_for_user(current_user)

    form = LoginForm()
    if form.validate_on_submit():
        try:
            user_repo = UserRepository()
            user = user_repo.get_by_email(form.email.data)

            if user and user.is_active and user.check_password(form.password.data):
                login_user(user)
                flash(f"Zalogowano jako: {user.full_name}", "success")
                return _redirect_for_user(user)

            flash("Nieprawidłowy login/e-mail lub hasło.", "danger")
        except SQLAlchemyError:
            flash("Błąd połączenia z bazą danych podczas logowania.", "danger")

    return render_template("auth/login.html", form=form)


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    """Rejestracja nowego pacjenta (tworzy rekord w users oraz patients)."""
    if current_user.is_authenticated:
        return _redirect_for_user(current_user)

    form = PatientRegisterForm()
    if form.validate_on_submit():
        try:
            cleaned_phone = (form.phone_number.data or "").strip() or None
            success, message = register_patient(
                email=form.email.data,
                first_name=form.first_name.data,
                last_name=form.last_name.data,
                password=form.password.data,
                birth_date=form.birth_date.data,
                phone_number=cleaned_phone,
            )
            if success:
                flash(message, "success")
                return redirect(url_for("auth.login"))

            flash(message, "danger")
        except SQLAlchemyError:
            flash("Błąd bazy danych podczas rejestracji konta.", "danger")

    return render_template(
        "auth/register.html",
        form=form,
        max_birth_date=date.today().isoformat(),
    )


@auth_bp.route("/logout")
@login_required
def logout():
    """Wylogowuje użytkownika i wraca na stronę logowania."""
    logout_user()
    flash("Wylogowano z systemu.", "info")
    return redirect(url_for("auth.login"))