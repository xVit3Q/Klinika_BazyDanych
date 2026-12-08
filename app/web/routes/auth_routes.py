from datetime import date, datetime, timedelta

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

from app.database import db
from app.database.models import User
from app.database.repositories import UserRepository
from app.web.forms.auth_forms import LoginForm, PatientRegisterForm
from app.web.services.auth_service import register_patient
from app.web.services.notification_service import (
    get_unread_notifications_count,
    get_user_notifications,
    mark_all_notifications_as_read,
    mark_notification_as_read,
)

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

MIN_PASSWORD_LENGTH = 6
MAX_PWD_VERIFY_ATTEMPTS = 5
PWD_VERIFY_LOCK_MINUTES = 5
PWD_VERIFIED_WINDOW_MINUTES = 10


def _redirect_for_user(user: User):
    """
    Kieruje zalogowanego użytkownika do właściwego panelu na podstawie jego roli.
    Jeśli niezalogowany gość przeglądał wcześniej kalendarz konkretnego specjalisty,
    po zalogowaniu na konto pacjenta przenosi go z powrotem do tego kalendarza (i wybranego dnia),
    aby mógł dokończyć rezerwację już na swoim koncie.
    """
    guest_redirect = session.pop("guest_booking_redirect", None)
    if guest_redirect and isinstance(guest_redirect, dict) and user.is_patient:
        therapist_id = guest_redirect.get("therapist_id")
        specialization_id = guest_redirect.get("specialization_id")
        day_iso = guest_redirect.get("day")
        if therapist_id and specialization_id:
            try:
                cal_params = {
                    "therapist_id": int(therapist_id),
                    "specialization_id": int(specialization_id),
                }
                if day_iso:
                    parsed_day = date.fromisoformat(str(day_iso))
                    cal_params["year"] = parsed_day.year
                    cal_params["month"] = parsed_day.month
                    cal_params["day"] = parsed_day.isoformat()

                flash("Zalogowano. Wybierz godzinę wizyty, aby dokończyć rezerwację.", "info")
                return redirect(url_for("patient.book_calendar", **cal_params))
            except (ValueError, TypeError):
                pass

    if user.is_admin:
        return redirect(url_for("admin.dashboard"))
    if user.is_therapist:
        return redirect(url_for("therapist.dashboard"))
    return redirect(url_for("patient.dashboard"))


def _verify_user_password(user: User, plain_password: str) -> bool:
    """Sprawdza poprawność hasła użytkownika."""
    if hasattr(user, "check_password") and callable(user.check_password):
        return bool(user.check_password(plain_password))
    if hasattr(user, "password_hash") and user.password_hash:
        return check_password_hash(user.password_hash, plain_password)
    return False


def _assign_user_password(user: User, new_plain_password: str) -> None:
    """Zapisuje nowy skrót hasła w modelu User."""
    if hasattr(user, "set_password") and callable(user.set_password):
        user.set_password(new_plain_password)
    elif hasattr(user, "password_hash"):
        user.password_hash = generate_password_hash(new_plain_password)
    else:
        raise AttributeError("Model User nie posiada metody set_password ani pola password_hash.")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Obsługa logowania administratora, terapeutów oraz pacjentów."""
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
    session.pop("pwd_verified_user_id", None)
    session.pop("pwd_verified_at", None)
    session.pop("guest_booking_redirect", None)
    logout_user()
    flash("Wylogowano z systemu.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/change-password/verify-current", methods=["POST"])
@login_required
def verify_current_password():
    """Krok 1 zmiany hasła: weryfikuje aktualne hasło pacjenta lub terapeuty."""
    if current_user.is_admin or not (current_user.is_patient or current_user.is_therapist):
        return jsonify({"ok": False, "message": "Brak uprawnień do tej operacji."}), 403

    now = datetime.now()
    locked_until_raw = session.get("pwd_verify_locked_until")
    if locked_until_raw:
        try:
            locked_until = datetime.fromisoformat(locked_until_raw)
            if now < locked_until:
                remaining_min = max(1, int((locked_until - now).total_seconds() // 60) + 1)
                return jsonify(
                    {
                        "ok": False,
                        "message": f"Zbyt wiele nieudanych prób. Spróbuj ponownie za ok. {remaining_min} min.",
                    }
                ), 429
        except ValueError:
            session.pop("pwd_verify_locked_until", None)

    payload = request.get_json(silent=True) or request.form
    current_password = payload.get("current_password") or ""

    if not current_password:
        return jsonify({"ok": False, "message": "Podaj aktualne hasło."}), 400

    if not _verify_user_password(current_user, current_password):
        failures = int(session.get("pwd_verify_failures", 0)) + 1
        session["pwd_verify_failures"] = failures
        if failures >= MAX_PWD_VERIFY_ATTEMPTS:
            session["pwd_verify_locked_until"] = (
                now + timedelta(minutes=PWD_VERIFY_LOCK_MINUTES)
            ).isoformat()
            session["pwd_verify_failures"] = 0
            return jsonify(
                {
                    "ok": False,
                    "message": f"Przekroczono limit {MAX_PWD_VERIFY_ATTEMPTS} prób. Odczekaj {PWD_VERIFY_LOCK_MINUTES} minut.",
                }
            ), 429

        return jsonify({"ok": False, "message": "Podane aktualne hasło jest nieprawidłowe."}), 400

    session.pop("pwd_verify_failures", None)
    session.pop("pwd_verify_locked_until", None)
    session["pwd_verified_user_id"] = str(current_user.get_id())
    session["pwd_verified_at"] = now.isoformat()

    return jsonify({"ok": True, "message": "Aktualne hasło zostało potwierdzone."}), 200


@auth_bp.route("/change-password/update", methods=["POST"])
@login_required
def update_own_password():
    """Krok 2 zmiany hasła: ustawia nowe hasło po wcześniejszej weryfikacji w kroku 1."""
    if current_user.is_admin or not (current_user.is_patient or current_user.is_therapist):
        return jsonify({"ok": False, "message": "Brak uprawnień do tej operacji."}), 403

    verified_user_id = session.get("pwd_verified_user_id")
    verified_at_raw = session.get("pwd_verified_at")
    now = datetime.now()

    is_verified = False
    if verified_user_id == str(current_user.get_id()) and verified_at_raw:
        try:
            verified_at = datetime.fromisoformat(verified_at_raw)
            if (now - verified_at) <= timedelta(minutes=PWD_VERIFIED_WINDOW_MINUTES):
                is_verified = True
        except ValueError:
            is_verified = False

    if not is_verified:
        session.pop("pwd_verified_user_id", None)
        session.pop("pwd_verified_at", None)
        return jsonify(
            {
                "ok": False,
                "message": "Sesja potwierdzenia hasła wygasła. Zamknij okno i wpisz aktualne hasło ponownie.",
            }
        ), 400

    payload = request.get_json(silent=True) or request.form
    new_password = payload.get("new_password") or ""
    confirm_password = payload.get("confirm_password") or ""

    if len(new_password) < MIN_PASSWORD_LENGTH:
        return jsonify(
            {
                "ok": False,
                "message": f"Nowe hasło musi składać się z co najmniej {MIN_PASSWORD_LENGTH} znaków.",
            }
        ), 400

    if new_password != confirm_password:
        return jsonify({"ok": False, "message": "Wpisane nowe hasła nie są identyczne."}), 400

    if _verify_user_password(current_user, new_password):
        return jsonify(
            {
                "ok": False,
                "message": "Nowe hasło musi różnić się od dotychczasowego hasła.",
            }
        ), 400

    try:
        _assign_user_password(current_user, new_password)
        db.session.commit()
    except (SQLAlchemyError, AttributeError):
        db.session.rollback()
        return jsonify(
            {"ok": False, "message": "Wystąpił błąd podczas zapisywania nowego hasła."}
        ), 500

    session.pop("pwd_verified_user_id", None)
    session.pop("pwd_verified_at", None)

    return jsonify({"ok": True, "message": "Hasło zostało pomyślnie zmienione."}), 200


CATEGORY_LABELS = {
    "CANCELLED": ("Odwołana wizyta", "danger"),
    "RESCHEDULED": ("Zmiana terminu", "warning"),
    "NEW_BOOKING": ("Nowa wizyta", "success"),
    "REFUND": ("Zwrot środków", "success"),
    "EXPIRED": ("Wygasła rezerwacja", "warning"),
    "INFO": ("Informacja", "info"),
}


@auth_bp.route("/notifications")
@login_required
def notifications():
    """Widok tabeli aktualności i powiadomień dla pacjenta oraz terapeuty."""
    if current_user.is_admin or not (current_user.is_patient or current_user.is_therapist):
        return _redirect_for_user(current_user)

    user_id = int(current_user.get_id())
    raw_items = get_user_notifications(user_id=user_id, limit=60)

    items = []
    unread_count = 0
    for item in raw_items:
        if not item.is_read:
            unread_count += 1
        cat_label, cat_badge = CATEGORY_LABELS.get(item.category, ("Informacja", "info"))
        items.append(
            {
                "notification_id": item.notification_id,
                "created_at_label": item.created_at.strftime("%d.%m.%Y, %H:%M"),
                "category_label": cat_label,
                "category_badge": cat_badge,
                "title": item.title,
                "message": item.message,
                "is_read": item.is_read,
            }
        )

    back_url = (
        url_for("therapist.dashboard", tab="visits")
        if current_user.is_therapist
        else url_for("patient.dashboard")
    )

    return render_template(
        "notifications.html",
        notifications=items,
        unread_count=unread_count,
        back_url=back_url,
    )


@auth_bp.route("/notifications/unread-count", methods=["GET"])
@login_required
def notifications_unread_count():
    """Lekki endpoint JSON odświeżający czerwony licznik na ikonie dzwoneczka."""
    if current_user.is_admin or not (current_user.is_patient or current_user.is_therapist):
        return jsonify({"count": 0}), 200

    count = get_unread_notifications_count(int(current_user.get_id()))
    return jsonify({"count": count}), 200


@auth_bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@login_required
def mark_single_notification_read(notification_id: int):
    """Oznacza pojedynczą aktualność jako przeczytaną."""
    if not current_user.is_admin:
        mark_notification_as_read(notification_id, int(current_user.get_id()))
    return redirect(url_for("auth.notifications"))


@auth_bp.route("/notifications/read-all", methods=["POST"])
@login_required
def mark_all_notifications_read():
    """Oznacza wszystkie aktualności jako przeczytane."""
    if not current_user.is_admin:
        mark_all_notifications_as_read(int(current_user.get_id()))
        flash("Wszystkie aktualności oznaczono jako przeczytane.", "success")
    return redirect(url_for("auth.notifications"))