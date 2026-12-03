import re
from datetime import date

from flask import current_app
from flask_wtf import FlaskForm
from wtforms import DateField, PasswordField, StringField, SubmitField
from wtforms.validators import DataRequired, Email, Length, Optional, ValidationError

from app.database.repositories import UserRepository


class LoginForm(FlaskForm):
    """Formularz logowania — przyjmuje login 'admin' lub adres e-mail użytkownika."""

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
    birth_date = DateField(
        "Data urodzenia",
        format="%Y-%m-%d",
        validators=[
            DataRequired(message="Podaj datę urodzenia."),
        ],
    )
    phone_number = StringField(
        "Numer telefonu (opcjonalnie)",
        validators=[
            Optional(),
            Length(max=20, message="Numer telefonu może mieć maksymalnie 20 znaków."),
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

    def validate_birth_date(self, field: DateField) -> None:
        """Blokuje datę urodzenia z przyszłości lub sprzed 1900 roku."""
        if field.data is None:
            return
        if field.data > date.today():
            raise ValidationError("Data urodzenia nie może być datą z przyszłości.")
        if field.data < date(1900, 1, 1):
            raise ValidationError("Podaj poprawną datę urodzenia (po 1900 roku).")

    def validate_phone_number(self, field: StringField) -> None:
        """Sprawdza format numeru telefonu tylko wtedy, gdy został wpisany."""
        raw_value = (field.data or "").strip()
        if not raw_value:
            return
        if not re.fullmatch(r"[0-9+\-\s()]{6,20}", raw_value):
            raise ValidationError(
                "Podaj poprawny numer telefonu (6–20 znaków: cyfry, spacje, +, -)."
            )