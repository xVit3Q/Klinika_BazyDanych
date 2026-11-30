import calendar
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy.orm import joinedload

from app.clinic_settings import (
    CLINIC_SCHEDULE_TABLE,
    PATIENT_CALENDAR_STATUS_TABLE,
    get_specialization_config,
)
from app.database import db
from app.database.models import (
    Reservation,
    Schedule,
    Specialization,
    Therapist,
    TherapistSpecialization,
)
from app.web.services.schedule_service import (
    POLISH_MONTHS,
    POLISH_WEEKDAYS,
    calculate_available_slots,
)


def _get_patient_max_date() -> date:
    """Wyznacza ostatni dzień ostatniego dostępnego miesiąca dla pacjenta (bieżący + N miesięcy)."""
    today = date.today()
    months_forward = CLINIC_SCHEDULE_TABLE["patient_calendar_months_forward"]
    max_month_idx = (today.year * 12 + (today.month - 1)) + months_forward
    max_year = max_month_idx // 12
    max_month = (max_month_idx % 12) + 1
    last_day = calendar.monthrange(max_year, max_month)[1]
    return date(max_year, max_month, last_day)


def clamp_patient_calendar_month(year: int, month: int) -> tuple[int, int, bool, bool]:
    """
    Ogranicza kalendarz pacjenta wyłącznie do bieżącego miesiąca oraz +4 miesięcy do przodu.
    Cofanie się przed bieżący miesiąc jest całkowicie zablokowane (can_go_prev = False).
    """
    today = date.today()
    min_idx = today.year * 12 + (today.month - 1)
    max_idx = min_idx + CLINIC_SCHEDULE_TABLE["patient_calendar_months_forward"]

    requested_idx = year * 12 + (month - 1)
    clamped_idx = max(min_idx, min(max_idx, requested_idx))

    clamped_year = clamped_idx // 12
    clamped_month = (clamped_idx % 12) + 1

    can_go_prev = clamped_idx > min_idx
    can_go_next = clamped_idx < max_idx
    return clamped_year, clamped_month, can_go_prev, can_go_next


def _filter_future_slots_for_day(
    day_obj: date,
    slots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Dla dnia dzisiejszego odrzuca godziny, które już minęły względem bieżącego czasu."""
    now = datetime.now()
    if day_obj > now.date():
        return slots
    if day_obj < now.date():
        return []

    filtered: list[dict[str, Any]] = []
    for slot in slots:
        hour_str, min_str = slot["start"].split(":")
        slot_start_dt = datetime.combine(
            day_obj, time(hour=int(hour_str), minute=int(min_str))
        )
        if slot_start_dt > now:
            filtered.append(slot)
    return filtered


def get_patient_upcoming_visits(patient_id: int) -> list[dict[str, Any]]:
    """
    Pobiera wszystkie nadchodzące (nieodwołane) wizyty pacjenta bez limitu dni,
    posortowane chronologicznie od najbliższej.
    """
    now = datetime.now()
    stmt = (
        db.select(Reservation)
        .where(
            Reservation.patient_id == patient_id,
            Reservation.is_active.is_(True),
            Reservation.status != "CANCELLED",
            Reservation.end_at >= now,
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
        )
        .order_by(Reservation.start_at.asc())
    )
    reservations = list(db.session.scalars(stmt).unique().all())

    result: list[dict[str, Any]] = []
    for res in reservations:
        day_obj = res.start_at.date()
        weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
        therapist_user = res.therapist_specialization.therapist.user
        spec_name = res.therapist_specialization.specialization.name

        result.append(
            {
                "reservation_id": res.reservation_id,
                "day_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                "time_label": f"{res.start_at.strftime('%H:%M')} – {res.end_at.strftime('%H:%M')}",
                "specialization_name": spec_name,
                "therapist_name": therapist_user.full_name,
                "price": res.price_at_booking,
            }
        )
    return result


def get_therapists_for_specialization(specialization_id: int) -> list[dict[str, Any]]:
    """
    Zwraca listę aktywnych terapeutów posiadających wybraną specjalizację
    wraz z najbliższym dniem, w którym są do nich dostępne wolne terminy.
    """
    spec = db.session.get(Specialization, specialization_id)
    if spec is None or not spec.is_active:
        return []

    spec_cfg = get_specialization_config(spec.name)
    duration_minutes = spec_cfg["duration_minutes"]

    stmt = (
        db.select(TherapistSpecialization)
        .join(Therapist, TherapistSpecialization.therapist_id == Therapist.therapist_id)
        .where(
            TherapistSpecialization.specialization_id == specialization_id,
            TherapistSpecialization.is_active.is_(True),
            Therapist.is_active.is_(True),
        )
        .options(
            joinedload(TherapistSpecialization.therapist).joinedload(Therapist.user),
        )
        .order_by(Therapist.therapist_id.asc())
    )
    links = list(db.session.scalars(stmt).unique().all())

    today = date.today()
    max_date = _get_patient_max_date()
    window_start = datetime.combine(today, time.min)
    window_end = datetime.combine(max_date, time.max)

    therapists_list: list[dict[str, Any]] = []

    for link in links:
        therapist = link.therapist
        schedules = db.session.scalars(
            db.select(Schedule)
            .where(
                Schedule.therapist_id == therapist.therapist_id,
                Schedule.is_active.is_(True),
                Schedule.end_at >= datetime.now(),
                Schedule.start_at <= window_end,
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
                Reservation.start_at >= window_start,
                Reservation.start_at <= window_end,
            )
        ).all()

        schedules_by_date: dict[date, list[Schedule]] = {}
        for s in schedules:
            schedules_by_date.setdefault(s.start_at.date(), []).append(s)

        reservations_by_date: dict[date, list[Reservation]] = {}
        for r in reservations:
            reservations_by_date.setdefault(r.start_at.date(), []).append(r)

        nearest_day_info: dict[str, str] | None = None
        available_days_count = 0

        for day_obj in sorted(schedules_by_date.keys()):
            if day_obj < today or day_obj > max_date:
                continue

            raw_slots = calculate_available_slots(
                schedules_by_date[day_obj],
                reservations_by_date.get(day_obj, []),
                duration_minutes,
            )
            future_slots = _filter_future_slots_for_day(day_obj, raw_slots)

            if future_slots:
                available_days_count += 1
                if nearest_day_info is None:
                    weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
                    nearest_day_info = {
                        "iso": day_obj.isoformat(),
                        "label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                        "first_hour": future_slots[0]["start"],
                    }

        therapists_list.append(
            {
                "therapist_id": therapist.therapist_id,
                "full_name": therapist.user.full_name,
                "price": link.price,
                "duration_minutes": duration_minutes,
                "nearest_day": nearest_day_info,
                "available_days_count": available_days_count,
            }
        )

    return therapists_list


def build_patient_booking_calendar(
    therapist: Therapist,
    specialization: Specialization,
    year: int,
    month: int,
    selected_day_str: str | None = None,
) -> dict[str, Any]:
    """
    Buduje interaktywny kalendarz rezerwacji pacjenta dla wybranego terapeuty i specjalizacji:
    - Dni minione (< dzisiaj): szare ('past'), nieklikalne.
    - Dzisiaj (== dzisiaj): niebieskie ('today'), klikalne.
    - Dni przyszłe z grafikiem:
        * 0 wolnych terminów -> czerwony ('red')
        * 1–3 godziny wolne -> fioletowy ('purple')
        * > 3 godziny wolne -> zielony ('green')
    - Panel wybranego dnia zawiera nawigację Poprzedni / Następny dzień (z granicą na dzisiaj).
    """
    today = date.today()
    max_date = _get_patient_max_date()

    year, month, can_go_prev, can_go_next = clamp_patient_calendar_month(year, month)

    spec_cfg = get_specialization_config(specialization.name)
    duration_minutes = spec_cfg["duration_minutes"]
    purple_max_hours = PATIENT_CALENDAR_STATUS_TABLE["purple_max_free_hours"]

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
        .order_by(Reservation.start_at.asc())
    ).all()

    schedules_by_date: dict[date, list[Schedule]] = {}
    for s in schedules:
        schedules_by_date.setdefault(s.start_at.date(), []).append(s)

    reservations_by_date: dict[date, list[Reservation]] = {}
    for r in reservations:
        reservations_by_date.setdefault(r.start_at.date(), []).append(r)

    cal = calendar.Calendar(firstweekday=0)
    weeks_data: list[list[dict[str, Any] | None]] = []

    for week in cal.monthdatescalendar(year, month):
        week_row: list[dict[str, Any] | None] = []
        for day_obj in week:
            if day_obj.month != month:
                week_row.append(None)
                continue

            day_iso = day_obj.isoformat()
            day_schedules = schedules_by_date.get(day_obj, [])
            day_reservations = reservations_by_date.get(day_obj, [])

            if day_obj < today:
                color_status = "past"
                status_label = "Minął"
                is_clickable = False
                free_slots = []
            elif day_obj == today:
                color_status = "today"
                is_clickable = True
                raw_slots = calculate_available_slots(
                    day_schedules, day_reservations, duration_minutes
                )
                free_slots = _filter_future_slots_for_day(day_obj, raw_slots)
                status_label = (
                    f"Dzisiaj ({len(free_slots)} wolne)"
                    if free_slots
                    else "Dzisiaj (brak wolnych)"
                )
            else:
                if not day_schedules:
                    color_status = "none"
                    status_label = "Brak przyjęć"
                    is_clickable = False
                    free_slots = []
                else:
                    is_clickable = True
                    free_slots = calculate_available_slots(
                        day_schedules, day_reservations, duration_minutes
                    )
                    free_hours = (len(free_slots) * duration_minutes) / 60.0

                    if len(free_slots) == 0:
                        color_status = "red"
                        status_label = "Brak wolnych miejsc"
                    elif free_hours <= purple_max_hours:
                        color_status = "purple"
                        status_label = f"Ostatnie terminy ({len(free_slots)})"
                    else:
                        color_status = "green"
                        status_label = f"Wolne terminy ({len(free_slots)})"

            week_row.append(
                {
                    "date": day_obj,
                    "iso": day_iso,
                    "day_number": day_obj.day,
                    "color_status": color_status,
                    "status_label": status_label,
                    "is_clickable": is_clickable,
                    "free_slots": free_slots,
                }
            )
        weeks_data.append(week_row)

    # Budowa szczegółów klikniętego dnia (niezależnie od tego, czy pacjent kliknął "Następny dzień" na przełomie miesięcy)
    selected_day_panel: dict[str, Any] | None = None
    if selected_day_str:
        try:
            target_date = date.fromisoformat(selected_day_str)
            if today <= target_date <= max_date:
                t_start = datetime.combine(target_date, time.min)
                t_end = datetime.combine(target_date, time.max)

                t_schedules = db.session.scalars(
                    db.select(Schedule)
                    .where(
                        Schedule.therapist_id == therapist.therapist_id,
                        Schedule.is_active.is_(True),
                        Schedule.start_at >= t_start,
                        Schedule.start_at <= t_end,
                    )
                    .order_by(Schedule.start_at.asc())
                ).all()

                t_reservations = db.session.scalars(
                    db.select(Reservation)
                    .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
                    .where(
                        Schedule.therapist_id == therapist.therapist_id,
                        Reservation.is_active.is_(True),
                        Reservation.status != "CANCELLED",
                        Reservation.start_at >= t_start,
                        Reservation.start_at <= t_end,
                    )
                ).all()

                raw_t_slots = calculate_available_slots(
                    t_schedules, t_reservations, duration_minutes
                )
                future_t_slots = _filter_future_slots_for_day(target_date, raw_t_slots)

                prev_day = target_date - timedelta(days=1)
                next_day = target_date + timedelta(days=1)
                weekday_name = POLISH_WEEKDAYS[target_date.weekday()]

                selected_day_panel = {
                    "date": target_date,
                    "iso": target_date.isoformat(),
                    "full_label": f"{weekday_name}, {target_date.strftime('%d.%m.%Y')}",
                    "has_schedule": bool(t_schedules),
                    "free_slots": future_t_slots,
                    "can_go_prev_day": prev_day >= today,
                    "prev_day_iso": prev_day.isoformat(),
                    "prev_day_year": prev_day.year,
                    "prev_day_month": prev_day.month,
                    "can_go_next_day": next_day <= max_date,
                    "next_day_iso": next_day.isoformat(),
                    "next_day_year": next_day.year,
                    "next_day_month": next_day.month,
                }
        except ValueError:
            selected_day_panel = None

    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)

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
        "selected_day": selected_day_panel,
        "duration_minutes": duration_minutes,
    }


def book_patient_appointment(
    patient_id: int,
    therapist_id: int,
    specialization_id: int,
    work_date_str: str,
    start_time_str: str,
) -> tuple[bool, str]:
    """
    Zapisuje nową rezerwację pacjenta w tabeli reservations w bazie danych MySQL.
    Sprawdza dostępność grafiku, brak kolizji z innymi wizytami oraz ważność terminu.
    """
    try:
        work_date = date.fromisoformat(work_date_str.strip())
        hour_str, min_str = start_time_str.strip().split(":")
        slot_start = datetime.combine(
            work_date, time(hour=int(hour_str), minute=int(min_str))
        )
    except ValueError:
        return False, "Nieprawidłowy format daty lub godziny wizyty."

    if slot_start <= datetime.now():
        return False, "Nie można zapisać się na termin, który już minął."

    if work_date > _get_patient_max_date():
        return False, "Wybrany termin wykracza poza maksymalny zakres rezerwacji."

    link = db.session.scalars(
        db.select(TherapistSpecialization)
        .join(Therapist, TherapistSpecialization.therapist_id == Therapist.therapist_id)
        .join(
            Specialization,
            TherapistSpecialization.specialization_id == Specialization.specialization_id,
        )
        .where(
            TherapistSpecialization.therapist_id == therapist_id,
            TherapistSpecialization.specialization_id == specialization_id,
            TherapistSpecialization.is_active.is_(True),
            Therapist.is_active.is_(True),
            Specialization.is_active.is_(True),
        )
        .options(
            joinedload(TherapistSpecialization.therapist).joinedload(Therapist.user),
            joinedload(TherapistSpecialization.specialization),
        )
    ).first()

    if link is None:
        return False, "Wybrany terapeuta lub specjalizacja nie są już dostępne."

    spec_cfg = get_specialization_config(link.specialization.name)
    duration_minutes = spec_cfg["duration_minutes"]
    slot_end = slot_start + timedelta(minutes=duration_minutes)

    # Znajdź blok grafiku terapeuty obejmujący cały czas wizyty
    matching_schedule = db.session.scalars(
        db.select(Schedule).where(
            Schedule.therapist_id == therapist_id,
            Schedule.is_active.is_(True),
            Schedule.start_at <= slot_start,
            Schedule.end_at >= slot_end,
        )
    ).first()

    if matching_schedule is None:
        return False, "Wybrana godzina nie mieści się w aktualnym grafiku pracy terapeuty."

    # Sprawdź, czy termin nie został w międzyczasie zajęty przez innego pacjenta
    overlapping_therapist_visit = db.session.scalars(
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist_id,
            Reservation.is_active.is_(True),
            Reservation.status != "CANCELLED",
            Reservation.start_at < slot_end,
            Reservation.end_at > slot_start,
        )
    ).first()

    if overlapping_therapist_visit is not None:
        return False, "Ten termin został właśnie zajęty. Wybierz inną godzinę."

    # Sprawdź, czy sam pacjent nie ma już innej wizyty w tym samym czasie
    overlapping_patient_visit = db.session.scalars(
        db.select(Reservation).where(
            Reservation.patient_id == patient_id,
            Reservation.is_active.is_(True),
            Reservation.status != "CANCELLED",
            Reservation.start_at < slot_end,
            Reservation.end_at > slot_start,
        )
    ).first()

    if overlapping_patient_visit is not None:
        return False, "Masz już umówioną inną wizytę w tym samym przedziale godzinowym."

    new_reservation = Reservation(
        patient_id=patient_id,
        schedule_id=matching_schedule.schedule_id,
        therapist_specialization_id=link.therapist_specialization_id,
        start_at=slot_start,
        end_at=slot_end,
        status="CONFIRMED",
        price_at_booking=link.price,
        is_active=True,
    )
    db.session.add(new_reservation)
    db.session.commit()

    weekday_name = POLISH_WEEKDAYS[work_date.weekday()]
    return (
        True,
        f"Zapisano na wizytę: {link.specialization.name} u {link.therapist.user.full_name} "
        f"({weekday_name}, {work_date.strftime('%d.%m.%Y')} o godz. {slot_start.strftime('%H:%M')}).",
    )