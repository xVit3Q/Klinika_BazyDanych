from flask_wtf import FlaskForm
from wtforms import SelectMultipleField, StringField, SubmitField, widgets
from wtforms.validators import DataRequired, Length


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