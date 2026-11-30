import calendar
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy.orm import joinedload

from app.clinic_settings import (
    CALENDAR_STATUS_TABLE,
    CLINIC_SCHEDULE_TABLE,
    get_specialization_config,
)
from app.database import db
from app.database.models import (
    Patient,
    Reservation,
    Schedule,
    Therapist,
    TherapistSpecialization,
)

POLISH_MONTHS = [
    "",
    "Styczeń",
    "Luty",
    "Marzec",
    "Kwiecień",
    "Maj",
    "Czerwiec",
    "Lipiec",
    "Sierpień",
    "Wrzesień",
    "Październik",
    "Listopad",
    "Grudzień",
]

POLISH_WEEKDAYS = [
    "Poniedziałek",
    "Wtorek",
    "Środa",
    "Czwartek",
    "Piątek",
    "Sobota",
    "Niedziela",
]


def clamp_calendar_month(year: int, month: int) -> tuple[int, int, bool, bool]:
    """
    Ogranicza nawigację kalendarza do zakresu [-calendar_months_back, +calendar_months_forward]
    względem bieżącego miesiąca. Zwraca (rok, miesiąc, czy_mozna_wstecz, czy_mozna_wprzod).
    """
    today = date.today()
    current_idx = today.year * 12 + (today.month - 1)
    min_idx = current_idx - CLINIC_SCHEDULE_TABLE["calendar_months_back"]
    max_idx = current_idx + CLINIC_SCHEDULE_TABLE["calendar_months_forward"]

    requested_idx = year * 12 + (month - 1)
    clamped_idx = max(min_idx, min(max_idx, requested_idx))

    clamped_year = clamped_idx // 12
    clamped_month = (clamped_idx % 12) + 1

    can_go_prev = clamped_idx > min_idx
    can_go_next = clamped_idx < max_idx
    return clamped_year, clamped_month, can_go_prev, can_go_next


def get_hour_choices() -> list[tuple[int, str]]:
    """Generuje listę godzin zgodną z ramami z tabeli CLINIC_SCHEDULE_TABLE (06:00–22:00)."""
    start_h = CLINIC_SCHEDULE_TABLE["work_day_start_hour"]
    end_h = CLINIC_SCHEDULE_TABLE["work_day_end_hour"]
    return [(hour, f"{hour:02d}:00") for hour in range(start_h, end_h + 1)]


def save_therapist_schedule_for_days(
    therapist_id: int,
    selected_dates: list[date],
    start_hour: int,
    end_hour: int,
) -> tuple[bool, str]:
    """
    Zapisuje wybrane godziny pracy (start_hour - end_hour) dla wszystkich zaznaczonych dni.
    """
    if not selected_dates:
        return False, "Zaznacz w kalendarzu przynajmniej jeden dzień pracy."

    min_h = CLINIC_SCHEDULE_TABLE["work_day_start_hour"]
    max_h = CLINIC_SCHEDULE_TABLE["work_day_end_hour"]

    if not (min_h <= start_hour < end_hour <= max_h):
        return (
            False,
            f"Godzina rozpoczęcia musi być wcześniejsza niż zakończenia "
            f"i mieścić się w przedziale {min_h:02d}:00–{max_h:02d}:00.",
        )

    saved_count = 0
    skipped_dates: list[str] = []

    for work_date in sorted(set(selected_dates)):
        day_start = datetime.combine(work_date, time.min)
        day_end = datetime.combine(work_date, time.max)

        existing_schedules = db.session.scalars(
            db.select(Schedule).where(
                Schedule.therapist_id == therapist_id,
                Schedule.is_active.is_(True),
                Schedule.start_at >= day_start,
                Schedule.start_at <= day_end,
            )
        ).all()

        has_active_visits = any(
            r.is_active and r.status != "CANCELLED"
            for sched in existing_schedules
            for r in sched.reservations
        )
        if has_active_visits:
            skipped_dates.append(work_date.strftime("%d.%m.%Y"))
            continue

        for old_sched in existing_schedules:
            old_sched.is_active = False

        db.session.add(
            Schedule(
                therapist_id=therapist_id,
                start_at=datetime.combine(work_date, time(hour=start_hour, minute=0)),
                end_at=datetime.combine(work_date, time(hour=end_hour, minute=0)),
                is_active=True,
            )
        )
        saved_count += 1

    db.session.commit()

    if saved_count == 0 and skipped_dates:
        return (
            False,
            f"Nie zmieniono grafiku dla dni ({', '.join(skipped_dates)}), ponieważ są tam już umówione wizyty. "
            "Odwołaj najpierw wizyty lub cały dzień w kalendarzu.",
        )

    msg = f"Zapisano godziny pracy ({start_hour:02d}:00–{end_hour:02d}:00) dla {saved_count} dni."
    if skipped_dates:
        msg += f" Pominięto dni z aktywnymi wizytami: {', '.join(skipped_dates)}."
    return True, msg


def cancel_therapist_day(therapist_id: int, work_date: date) -> tuple[bool, str]:
    """
    Odwołuje cały dzień pracy terapeuty:
    - Dezaktywuje grafik (Schedule.is_active = False) w tym dniu.
    - Anuluje wszystkie aktywne rezerwacje w tym dniu (status = 'CANCELLED', is_active = False)
      oraz powiązane z nimi płatności.
    """
    day_start = datetime.combine(work_date, time.min)
    day_end = datetime.combine(work_date, time.max)

    schedules = db.session.scalars(
        db.select(Schedule).where(
            Schedule.therapist_id == therapist_id,
            Schedule.is_active.is_(True),
            Schedule.start_at >= day_start,
            Schedule.start_at <= day_end,
        )
    ).all()

    if not schedules:
        return False, "W tym dniu terapeuta nie ma ustawionego grafiku."

    cancelled_visits = 0
    for sched in schedules:
        sched.is_active = False
        for res in sched.reservations:
            if res.is_active and res.status != "CANCELLED":
                res.status = "CANCELLED"
                res.is_active = False
                cancelled_visits += 1
                for payment in res.payments:
                    if payment.is_active and payment.status != "CANCELLED":
                        payment.status = "CANCELLED"
                        payment.is_active = False

    db.session.commit()

    date_label = work_date.strftime("%d.%m.%Y")
    if cancelled_visits > 0:
        return True, f"Odwołano dzień pracy ({date_label}) oraz anulowano powiązane wizyty ({cancelled_visits})."
    return True, f"Odwołano dzień pracy ({date_label})."


def cancel_single_reservation(therapist_id: int, reservation_id: int) -> tuple[bool, str]:
    """
    Odwołuje pojedynczą wizytę przypisaną do terapeuty i zwalnia jej termin w grafiku.
    """
    stmt = (
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Reservation.reservation_id == reservation_id,
            Schedule.therapist_id == therapist_id,
            Reservation.is_active.is_(True),
        )
    )
    reservation = db.session.scalars(stmt).first()

    if reservation is None or reservation.status == "CANCELLED":
        return False, "Nie znaleziono aktywnej wizyty do odwołania."

    reservation.status = "CANCELLED"
    reservation.is_active = False

    for payment in reservation.payments:
        if payment.is_active and payment.status != "CANCELLED":
            payment.status = "CANCELLED"
            payment.is_active = False

    db.session.commit()
    return (
        True,
        f"Odwołano wizytę z dnia {reservation.start_at.strftime('%d.%m')} "
        f"({reservation.start_at.strftime('%H:%M')}–{reservation.end_at.strftime('%H:%M')}).",
    )


def calculate_available_slots(
    schedules: list[Schedule],
    reservations: list[Reservation],
    duration_minutes: int,
) -> list[dict[str, Any]]:
    """
    Oblicza dostępne okna czasowe (sloty) dla zadanego czasu trwania wizyty:
    - Uwzględnia bloki pracy terapeuty w danym dniu.
    - Pomija przedziały zajęte przez aktywne rezerwacje.
    - Przesuwa kolejne godziny przy dłuższych wizytach i odrzuca okna wykraczające poza czas pracy.
    """
    duration = timedelta(minutes=duration_minutes)
    active_reservations = sorted(
        [r for r in reservations if r.is_active and r.status != "CANCELLED"],
        key=lambda r: r.start_at,
    )

    available_slots: list[dict[str, Any]] = []

    for shift in sorted(schedules, key=lambda s: s.start_at):
        if not shift.is_active:
            continue

        free_intervals: list[tuple[datetime, datetime]] = []
        cursor = shift.start_at

        for res in active_reservations:
            if res.end_at <= cursor or res.start_at >= shift.end_at:
                continue
            if res.start_at > cursor:
                free_intervals.append((cursor, min(res.start_at, shift.end_at)))
            cursor = max(cursor, res.end_at)

        if cursor < shift.end_at:
            free_intervals.append((cursor, shift.end_at))

        for interval_start, interval_end in free_intervals:
            slot_start = interval_start
            while slot_start + duration <= interval_end:
                slot_end = slot_start + duration
                available_slots.append(
                    {
                        "schedule_id": shift.schedule_id,
                        "start": slot_start.strftime("%H:%M"),
                        "end": slot_end.strftime("%H:%M"),
                        "label": f"{slot_start.strftime('%H:%M')} – {slot_end.strftime('%H:%M')}",
                    }
                )
                slot_start = slot_end

    return available_slots


def get_upcoming_week_grouped(therapist_id: int) -> list[dict[str, Any]]:
    """
    Pobiera nadchodzące wizyty z kroczącego tygodnia do przodu (7 dni licząc od dzisiaj)
    i grupuje je po kolejnych dniach z nagłówkiem np. 'Poniedziałek dnia 30.11'.
    """
    today = date.today()
    days_ahead = CLINIC_SCHEDULE_TABLE["upcoming_visits_days"]
    end_date = today + timedelta(days=days_ahead - 1)

    window_start = datetime.combine(today, time.min)
    window_end = datetime.combine(end_date, time.max)

    stmt = (
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist_id,
            Reservation.is_active.is_(True),
            Reservation.status != "CANCELLED",
            Reservation.start_at >= window_start,
            Reservation.start_at <= window_end,
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.patient).joinedload(Patient.user),
        )
        .order_by(Reservation.start_at.asc())
    )
    reservations = list(db.session.scalars(stmt).unique().all())

    visits_by_date: dict[date, list[Reservation]] = {}
    for res in reservations:
        visits_by_date.setdefault(res.start_at.date(), []).append(res)

    grouped_days: list[dict[str, Any]] = []
    for offset in range(days_ahead):
        day_obj = today + timedelta(days=offset)
        weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
        header_label = f"{weekday_name} dnia {day_obj.strftime('%d.%m')}"

        grouped_days.append(
            {
                "date": day_obj,
                "iso": day_obj.isoformat(),
                "header_label": header_label,
                "is_today": offset == 0,
                "visits": visits_by_date.get(day_obj, []),
            }
        )

    return grouped_days


def build_therapist_month_calendar(
    therapist: Therapist,
    year: int,
    month: int,
    selected_day_str: str | None = None,
) -> dict[str, Any]:
    """
    Buduje dane miesięcznego kalendarza terapeuty z ograniczeniem do [-4, +4] miesięcy
    oraz kolorowaniem dni (zielony / niebieski / czerwony).
    """
    year, month, can_go_prev, can_go_next = clamp_calendar_month(year, month)

    month_start = datetime(year, month, 1, 0, 0, 0)
    last_day_num = calendar.monthrange(year, month)[1]
    month_end = datetime(year, month, last_day_num, 23, 59, 59)

    schedules = db.session.scalars(
        db.select(Schedule)
        .where(
            Schedule.therapist_id == therapist.therapist_id,
            Schedule.is_active.is_(True),
            Schedule.start_at >= month_start,
            Schedule.start_at <= month_end,
        )
        .order_by(Schedule.start_at.asc())
    ).all()

    reservations = db.session.scalars(
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist.therapist_id,
            Reservation.is_active.is_(True),
            Reservation.status != "CANCELLED",
            Reservation.start_at >= month_start,
            Reservation.start_at <= month_end,
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.patient).joinedload(Patient.user),
        )
        .order_by(Reservation.start_at.asc())
    ).unique().all()

    schedules_by_date: dict[date, list[Schedule]] = {}
    for s in schedules:
        schedules_by_date.setdefault(s.start_at.date(), []).append(s)

    reservations_by_date: dict[date, list[Reservation]] = {}
    for r in reservations:
        reservations_by_date.setdefault(r.start_at.date(), []).append(r)

    active_specs = [
        link.specialization
        for link in therapist.therapist_specializations
        if link.is_active and link.specialization and link.specialization.is_active
    ]
    if active_specs:
        min_duration = min(
            get_specialization_config(spec.name)["duration_minutes"]
            for spec in active_specs
        )
    else:
        min_duration = CLINIC_SCHEDULE_TABLE["default_duration_minutes"]

    cal = calendar.Calendar(firstweekday=0)
    weeks_data: list[list[dict[str, Any] | None]] = []
    days_lookup: dict[str, dict[str, Any]] = {}

    for week in cal.monthdatescalendar(year, month):
        week_row: list[dict[str, Any] | None] = []
        for day_obj in week:
            if day_obj.month != month:
                week_row.append(None)
                continue

            day_iso = day_obj.isoformat()
            day_schedules = schedules_by_date.get(day_obj, [])
            day_reservations = reservations_by_date.get(day_obj, [])
            visits_count = len(day_reservations)

            if not day_schedules:
                color_status = "none"
                status_label = "Dzień wolny"
            else:
                min_slots = calculate_available_slots(
                    day_schedules, day_reservations, min_duration
                )
                if len(min_slots) == 0:
                    color_status = "red"
                    status_label = "W pełni zabookowany"
                elif visits_count == CALENDAR_STATUS_TABLE["green_max_visits"]:
                    color_status = "green"
                    status_label = "Brak wizyt"
                elif visits_count <= CALENDAR_STATUS_TABLE["blue_max_visits"]:
                    color_status = "blue"
                    status_label = f"{visits_count} wizyt(y)"
                else:
                    color_status = "blue"
                    status_label = f"{visits_count} wizyt"

            slots_by_specialization = []
            if day_schedules:
                if active_specs:
                    for spec in active_specs:
                        cfg = get_specialization_config(spec.name)
                        slots = calculate_available_slots(
                            day_schedules, day_reservations, cfg["duration_minutes"]
                        )
                        slots_by_specialization.append(
                            {
                                "specialization_name": spec.name,
                                "duration_minutes": cfg["duration_minutes"],
                                "slots": slots,
                            }
                        )
                else:
                    default_dur = CLINIC_SCHEDULE_TABLE["default_duration_minutes"]
                    slots_by_specialization.append(
                        {
                            "specialization_name": "Standardowa konsultacja",
                            "duration_minutes": default_dur,
                            "slots": calculate_available_slots(
                                day_schedules, day_reservations, default_dur
                            ),
                        }
                    )

            shifts_labels = [
                f"{s.start_at.strftime('%H:%M')}–{s.end_at.strftime('%H:%M')}"
                for s in day_schedules
            ]

            day_info = {
                "date": day_obj,
                "iso": day_iso,
                "day_number": day_obj.day,
                "weekday_index": day_obj.weekday(),
                "display_label": f"{POLISH_WEEKDAYS[day_obj.weekday()]} dnia {day_obj.strftime('%d.%m')}",
                "color_status": color_status,
                "status_label": status_label,
                "visits_count": visits_count,
                "reservations": day_reservations,
                "shifts": shifts_labels,
                "has_schedule": bool(day_schedules),
                "slots_by_specialization": slots_by_specialization,
            }
            days_lookup[day_iso] = day_info
            week_row.append(day_info)

        weeks_data.append(week_row)

    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)

    selected_day_info = days_lookup.get(selected_day_str) if selected_day_str else None

    return {
        "year": year,
        "month": month,
        "month_name": POLISH_MONTHS[month],
        "can_go_prev": can_go_prev,
        "can_go_next": can_go_next,
        "prev_year": prev_year,
        "prev_month": prev_month,
        "next_year": next_year,
        "next_month": next_month,
        "weeks": weeks_data,
        "selected_day": selected_day_info,
    }