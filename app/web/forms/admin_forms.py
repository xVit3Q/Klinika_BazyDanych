from flask_wtf import FlaskForm
from wtforms import (
    HiddenField,
    SelectField,
    SelectMultipleField,
    StringField,
    SubmitField,
    widgets,
)
from wtforms.validators import DataRequired, Length

from app.web.services.schedule_service import get_hour_choices


class MultiCheckboxField(SelectMultipleField):
    """Pole wielokrotnego wyboru renderowane jako lista pól wyboru (checkbox)."""

    widget = widgets.ListWidget(prefix_label=False)
    option_widget = widgets.CheckboxInput()


class AddTherapistForm(FlaskForm):
    """Formularz dodawania nowego terapeuty wraz z wyborem specjalizacji."""

    first_name = StringField(
        "Imię terapeuty",
        validators=[
            DataRequired(message="Podaj imię terapeuty."),
            Length(max=100),
        ],
    )
    last_name = StringField(
        "Nazwisko terapeuty",
        validators=[
            DataRequired(message="Podaj nazwisko terapeuty."),
            Length(max=100),
        ],
    )
    specializations = MultiCheckboxField(
        "Specjalizacje (wybierz dowolną liczbę)",
        coerce=int,
    )
    submit = SubmitField("Zapisz terapeutę")


class ManageScheduleForm(FlaskForm):
    """Formularz ustawiania godzin pracy dla wielu dni zaznaczonych na interaktywnym kalendarzu."""

    selected_dates = HiddenField(
        "Zaznaczone dni",
        validators=[DataRequired(message="Zaznacz w kalendarzu przynajmniej jeden dzień pracy.")],
    )
    start_hour = SelectField(
        "Godzina rozpoczęcia",
        coerce=int,
        validators=[DataRequired()],
    )
    end_hour = SelectField(
        "Godzina zakończenia",
        coerce=int,
        validators=[DataRequired()],
    )
    submit = SubmitField("Zapisz grafik dla zaznaczonych dni")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        hours = get_hour_choices()
        self.start_hour.choices = hours
        self.end_hour.choices = hours