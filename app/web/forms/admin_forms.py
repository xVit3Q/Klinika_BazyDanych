from datetime import date
from decimal import Decimal
from flask_wtf import FlaskForm
from wtforms import (
    DecimalField,
    HiddenField,
    PasswordField,
    SelectField,
    SelectMultipleField,
    StringField,
    SubmitField,
    ValidationError,
    widgets,
)
from wtforms.validators import DataRequired, Length, NumberRange, Optional


class MultiCheckboxField(SelectMultipleField):
    widget = widgets.ListWidget(prefix_label=False)
    option_widget = widgets.CheckboxInput()


class AddTherapistStep1Form(FlaskForm):
    """Etap 1 dodawania terapeuty: identyfikacja po imieniu i nazwisku."""

    first_name = StringField(
        "Imię terapeuty",
        validators=[DataRequired(message="Podaj imię terapeuty."), Length(max=100)],
    )
    last_name = StringField(
        "Nazwisko terapeuty",
        validators=[DataRequired(message="Podaj nazwisko terapeuty."), Length(max=100)],
    )
    submit_step1 = SubmitField("Sprawdź i przejdź dalej")


class AddTherapistStep2Form(FlaskForm):
    """Etap 2 dodawania terapeuty: specjalizacje, login oraz hasło konta pracownika."""

    first_name = HiddenField(validators=[DataRequired()])
    last_name = HiddenField(validators=[DataRequired()])
    login_identifier = StringField(
        "Login do konta pracownika (np. jan.kowalski lub e-mail)",
        validators=[DataRequired(message="Podaj login pracownika."), Length(min=3, max=255)],
    )
    password = PasswordField(
        "Hasło do konta pracownika",
        validators=[DataRequired(message="Podaj hasło."), Length(min=4, max=128)],
    )
    license_number = StringField(
        "Numer PWZ / licencji (opcjonalnie — wygeneruje się automatycznie)",
        validators=[Optional(), Length(max=50)],
    )
    specialization_ids = MultiCheckboxField(
        "Wybierz specjalizacje terapeuty",
        coerce=int,
        validators=[DataRequired(message="Wybierz co najmniej jedną specjalizację.")],
    )
    submit_step2 = SubmitField("Utwórz konto terapeuty")


class ManageScheduleForm(FlaskForm):
    """Formularz wielokrotnego wyboru dni i godzin pracy terapeuty."""

    selected_dates = HiddenField("Wybrane dni")
    start_hour = SelectField("Godzina rozpoczęcia", coerce=int)
    end_hour = SelectField("Godzina zakończenia", coerce=int)
    submit = SubmitField("Zapisz godziny pracy")

    def parse_selected_dates(self) -> list[date]:
        raw = (self.selected_dates.data or "").strip()
        if not raw:
            return []
        parsed: list[date] = []
        for token in raw.split(","):
            token = token.strip()
            if token:
                parsed.append(date.fromisoformat(token))
        return parsed

    def validate_selected_dates(self, field) -> None:
        try:
            dates = self.parse_selected_dates()
        except ValueError as exc:
            raise ValidationError("Nieprawidłowy format wybranych dat.") from exc
        if not dates:
            raise ValidationError("Zaznacz w kalendarzu przynajmniej jeden dzień pracy.")


class BalanceAdjustmentForm(FlaskForm):
    """Formularz administratora do testowego dodawania i odejmowania środków z sald."""

    target_account = SelectField(
        "Wybierz konto użytkownika",
        validators=[DataRequired(message="Wybierz konto do zmiany salda.")],
    )
    operation = SelectField(
        "Rodzaj operacji",
        choices=[
            ("add", "Dodaj środki (+ PLN)"),
            ("subtract", "Odejmij środki (- PLN)"),
        ],
        validators=[DataRequired()],
    )
    amount = DecimalField(
        "Kwota (PLN)",
        places=2,
        validators=[
            DataRequired(message="Podaj kwotę."),
            NumberRange(min=Decimal("0.01"), max=Decimal("100000.00"), message="Kwota musi być dodatnia."),
        ],
    )
    note = StringField(
        "Notatka testowa (opcjonalnie)",
        validators=[Optional(), Length(max=150)],
    )
    submit = SubmitField("Wykonaj operację na saldzie")