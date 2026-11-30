from flask import current_app
from flask_wtf import FlaskForm
from wtforms import PasswordField, StringField, SubmitField
from wtforms.validators import DataRequired, Email, Length, ValidationError

from app.database.repositories import UserRepository


class LoginForm(FlaskForm):
    """Formularz logowania — przyjmuje login 'admin' lub adres e-mail pacjenta."""

    email = StringField(
        "Login lub adres e-mail",
        validators=[
            DataRequired(message="Podaj login lub adres e-mail."),
            Length(max=255),
        ],
    )
    password = PasswordField(
        "Hasło",
        validators=[
            DataRequired(message="Podaj hasło."),
        ],
    )
    submit = SubmitField("Zaloguj się")


class PatientRegisterForm(FlaskForm):
    """Formularz rejestracji nowego konta pacjenta z blokadą duplikatów e-mail."""

    email = StringField(
        "Adres e-mail",
        validators=[
            DataRequired(message="Podaj adres e-mail."),
            Email(message="Wprowadź poprawny adres e-mail."),
            Length(max=255),
        ],
    )
    first_name = StringField(
        "Imię",
        validators=[
            DataRequired(message="Podaj imię."),
            Length(max=100),
        ],
    )
    last_name = StringField(
        "Nazwisko",
        validators=[
            DataRequired(message="Podaj nazwisko."),
            Length(max=100),
        ],
    )
    password = PasswordField(
        "Hasło",
        validators=[
            DataRequired(message="Podaj hasło."),
            Length(min=4, message="Hasło musi mieć co najmniej 4 znaki."),
        ],
    )
    submit = SubmitField("Zarejestruj się")

    def validate_email(self, field: StringField) -> None:
        """Sprawdza bezpośrednio przy walidacji formularza, czy e-mail nie istnieje już w bazie."""
        normalized_email = field.data.strip().lower()
        admin_login = current_app.config.get("ADMIN_LOGIN", "admin").strip().lower()

        if normalized_email == admin_login:
            raise ValidationError("Ten adres jest zarezerwowany dla administratora systemu.")

        user_repo = UserRepository()
        if user_repo.get_by_email(normalized_email) is not None:
            raise ValidationError("Konto z takim adresem e-mail już istnieje. Użyj innego adresu lub zaloguj się.")