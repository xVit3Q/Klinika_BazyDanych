from flask_wtf import FlaskForm
from wtforms import PasswordField, StringField, SubmitField
from wtforms.validators import DataRequired, Email, Length


class LoginForm(FlaskForm):
    """Formularz logowania użytkownika do systemu kliniki."""

    email = StringField(
        "Adres e-mail",
        validators=[
            DataRequired(message="Podaj adres e-mail."),
            Email(message="Wprowadź poprawny adres e-mail."),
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