from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.exc import SQLAlchemyError

from app.database.repositories import UserRepository
from app.web.forms.auth_forms import LoginForm

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Szkielet widoku logowania oparty o model User oraz Flask-Login."""
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    form = LoginForm()
    if form.validate_on_submit():
        try:
            user_repo = UserRepository()
            user = user_repo.get_by_email(form.email.data)

            if user and user.is_active and user.check_password(form.password.data):
                login_user(user)
                flash(f"Witaj, {user.full_name}!", "success")
                next_page = request.args.get("next")
                return redirect(next_page or url_for("main.index"))

            flash("Nieprawidłowy adres e-mail, hasło lub konto jest nieaktywne.", "danger")
        except SQLAlchemyError:
            flash("Błąd połączenia z bazą danych podczas próby logowania.", "danger")

    return render_template("auth/login.html", form=form)


@auth_bp.route("/logout")
@login_required
def logout():
    """Wylogowuje bieżącego użytkownika i zamyka sesję."""
    logout_user()
    flash("Wylogowano z systemu.", "info")
    return redirect(url_for("main.index"))