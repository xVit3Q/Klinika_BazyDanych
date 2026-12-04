import calendar
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import joinedload

from app.clinic_settings import (
    CLINIC_SCHEDULE_TABLE,
    PATIENT_CALENDAR_STATUS_TABLE,
    get_specialization_config,
)
from app.database import db
from app.database.models import (
    Patient,
    Reservation,
    Schedule,
    Specialization,
    Therapist,
    TherapistSpecialization,
)
from app.web.services.holiday_service import get_day_off_entry, get_days_off_map
from app.web.services.schedule_service import (
    POLISH_MONTHS,
    POLISH_WEEKDAYS,
    calculate_available_slots,
    release_expired_pending_reservations,
)


def _active_blocking_reservation_filter(now: datetime):
    """
    Zwraca warunek SQLAlchemy dla rezerwacji blokujących termin w kalendarzu:
    - potwierdzonych (CONFIRMED)
    - lub oczekujących na płatność (PENDING), których 15-minutowy czas jeszcze nie wygasł.
    """
    return and_(
        Reservation.is_active.is_(True),
        or_(
            Reservation.status == "CONFIRMED",
            and_(
                Reservation.status == "PENDING",
                Reservation.hold_expires_at.is_not(None),
                Reservation.hold_expires_at > now,
            ),
        ),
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
    """Ogranicza kalendarz pacjenta wyłącznie do bieżącego miesiąca oraz +N miesięcy do przodu."""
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


def get_patient_dashboard_data(patient_id: int) -> dict[str, Any]:
    """
    Zwalnia przeterminowane blokady PENDING, a następnie pobiera dla panelu pacjenta:
    1. Aktywne rezerwacje oczekujące na płatność (PENDING).
    2. Potwierdzone nadchodzące wizyty (CONFIRMED) wraz z wyliczeniem prawa do zwrotu (>24h).
    3. Wizyty odwołane przez terapeutę lub pacjenta.
    """
    release_expired_pending_reservations(commit=True)
    now = datetime.now()

    stmt = (
        db.select(Reservation)
        .where(Reservation.patient_id == patient_id)
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
            joinedload(Reservation.payments),
        )
        .order_by(Reservation.start_at.asc())
    )
    all_reservations = list(db.session.scalars(stmt).unique().all())

    pending_holds: list[dict[str, Any]] = []
    confirmed_visits: list[dict[str, Any]] = []
    cancelled_visits: list[dict[str, Any]] = []

    for res in all_reservations:
        day_obj = res.start_at.date()
        weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
        therapist_obj = res.therapist_specialization.therapist
        therapist_user = therapist_obj.user
        spec_name = res.therapist_specialization.specialization.name
        price_dec = Decimal(res.price_at_booking)

        if (
            res.is_active
            and res.status == "PENDING"
            and res.hold_expires_at is not None
            and res.hold_expires_at > now
        ):
            remaining_sec = max(0, int((res.hold_expires_at - now).total_seconds()))
            pending_holds.append(
                {
                    "reservation_id": res.reservation_id,
                    "day_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                    "time_label": f"{res.start_at.strftime('%H:%M')} – {res.end_at.strftime('%H:%M')}",
                    "specialization_name": spec_name,
                    "therapist_id": therapist_obj.therapist_id,
                    "therapist_is_active": bool(therapist_obj.is_active),
                    "therapist_name": therapist_user.full_name,
                    "price_formatted": f"{price_dec:.2f} PLN",
                    "expires_at_label": res.hold_expires_at.strftime("%H:%M:%S"),
                    "remaining_seconds": remaining_sec,
                }
            )
        elif res.is_active and res.status == "CONFIRMED" and res.end_at >= now:
            paid_online = any(p.status == "PAID" for p in res.payments)
            payment_badge = "Opłacono online" if paid_online else "Płatność na miejscu"
            is_more_than_24h = (res.start_at - now) > timedelta(hours=24)
            free_refund_deadline = (res.start_at - timedelta(hours=24)).strftime("%d.%m.%Y godz. %H:%M")

            confirmed_visits.append(
                {
                    "reservation_id": res.reservation_id,
                    "day_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                    "time_label": f"{res.start_at.strftime('%H:%M')} – {res.end_at.strftime('%H:%M')}",
                    "specialization_name": spec_name,
                    "therapist_id": therapist_obj.therapist_id,
                    "therapist_is_active": bool(therapist_obj.is_active),
                    "therapist_name": therapist_user.full_name,
                    "price_formatted": f"{price_dec:.2f} PLN",
                    "price_raw": f"{price_dec:.2f}",
                    "paid_online": paid_online,
                    "payment_badge": payment_badge,
                    "is_more_than_24h": is_more_than_24h,
                    "free_refund_deadline": free_refund_deadline,
                    "expected_refund_formatted": (
                        f"{price_dec:.2f} PLN" if (paid_online and is_more_than_24h) else "0.00 PLN"
                    ),
                }
            )
        elif res.status == "CANCELLED" and res.cancellation_reason:
            refunded_payment = next(
                (p for p in res.payments if p.status == "REFUNDED"), None
            )
            cancelled_visits.append(
                {
                    "reservation_id": res.reservation_id,
                    "day_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                    "time_label": f"{res.start_at.strftime('%H:%M')} – {res.end_at.strftime('%H:%M')}",
                    "specialization_name": spec_name,
                    "therapist_id": therapist_obj.therapist_id,
                    "therapist_is_active": bool(therapist_obj.is_active),
                    "therapist_name": therapist_user.full_name,
                    "reason": res.cancellation_reason,
                    "was_refunded": refunded_payment is not None,
                    "refund_amount_formatted": (
                        f"{Decimal(refunded_payment.amount):.2f} PLN"
                        if refunded_payment is not None
                        else "0.00 PLN"
                    ),
                }
            )

    cancelled_visits.reverse()

    return {
        "pending_holds": pending_holds,
        "confirmed_visits": confirmed_visits,
        "cancelled_by_clinic": cancelled_visits[:6],
    }


def get_therapists_for_specialization(specialization_id: int) -> list[dict[str, Any]]:
    """
    Zwraca listę aktywnych terapeutów dla wybranej specjalizacji wraz z najbliższym
    wolnym terminem (wykluczając dni z tabeli days_off — święta i urlopy terapeutów).
    """
    release_expired_pending_reservations(commit=True)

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

    now = datetime.now()
    today = now.date()
    max_date = _get_patient_max_date()
    window_start = datetime.combine(today, time.min)
    window_end = datetime.combine(max_date, time.max)

    therapists_list: list[dict[str, Any]] = []

    for link in links:
        therapist = link.therapist
        days_off_by_date = get_days_off_map(
            today,
            max_date,
            therapist_id=therapist.therapist_id,
        )

        schedules = db.session.scalars(
            db.select(Schedule)
            .where(
                Schedule.therapist_id == therapist.therapist_id,
                Schedule.is_active.is_(True),
                Schedule.end_at >= now,
                Schedule.start_at <= window_end,
            )
            .order_by(Schedule.start_at.asc())
        ).all()

        reservations = db.session.scalars(
            db.select(Reservation)
            .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
            .where(
                Schedule.therapist_id == therapist.therapist_id,
                _active_blocking_reservation_filter(now),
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

            if day_obj in days_off_by_date:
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
    exclude_reservation_id: int | None = None,
) -> dict[str, Any]:
    """
    Buduje interaktywny kalendarz terminów (używany podczas rejestracji oraz w oknie
    przełożenia wizyty), uwzględniając dni wolne z tabeli days_off (czerwone, nieklikalne)
    oraz w pełni zapełnione dni (granatowe, nieklikalne).
    """
    release_expired_pending_reservations(commit=True)
    db.session.expire_all()

    now = datetime.now()
    today = now.date()
    max_date = _get_patient_max_date()

    year, month, can_go_prev, can_go_next = clamp_patient_calendar_month(year, month)

    spec_cfg = get_specialization_config(specialization.name)
    duration_minutes = spec_cfg["duration_minutes"]
    purple_max_hours = PATIENT_CALENDAR_STATUS_TABLE["purple_max_free_hours"]

    month_start = datetime(year, month, 1, 0, 0, 0)
    last_day_num = calendar.monthrange(year, month)[1]
    month_end = datetime(year, month, last_day_num, 23, 59, 59)

    days_off_by_date = get_days_off_map(
        month_start.date(),
        month_end.date(),
        therapist_id=therapist.therapist_id,
    )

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

    res_conditions = [
        Schedule.therapist_id == therapist.therapist_id,
        _active_blocking_reservation_filter(now),
        Reservation.start_at >= month_start,
        Reservation.start_at <= month_end,
    ]
    if exclude_reservation_id is not None:
        res_conditions.append(Reservation.reservation_id != exclude_reservation_id)

    reservations = db.session.scalars(
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(*res_conditions)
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
            weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
            day_off = days_off_by_date.get(day_obj)
            day_schedules = schedules_by_date.get(day_obj, [])
            day_reservations = reservations_by_date.get(day_obj, [])

            if day_obj < today:
                color_status = "past"
                status_label = "Minął"
                is_clickable = False
                free_slots = []
            elif day_off is not None:
                color_status = "red"
                status_label = day_off.name
                is_clickable = False
                free_slots = []
            elif day_obj == today:
                if not day_schedules:
                    color_status = "none"
                    status_label = "Brak przyjęć"
                    is_clickable = False
                    free_slots = []
                else:
                    raw_slots = calculate_available_slots(
                        day_schedules, day_reservations, duration_minutes
                    )
                    free_slots = _filter_future_slots_for_day(day_obj, raw_slots)
                    if len(free_slots) == 0:
                        color_status = "navy"
                        status_label = "Brak wolnych miejsc"
                        is_clickable = False
                    else:
                        color_status = "today"
                        status_label = f"Dzisiaj ({len(free_slots)} wolne)"
                        is_clickable = True
            else:
                if not day_schedules:
                    color_status = "none"
                    status_label = "Brak przyjęć"
                    is_clickable = False
                    free_slots = []
                else:
                    free_slots = calculate_available_slots(
                        day_schedules, day_reservations, duration_minutes
                    )
                    free_hours = (len(free_slots) * duration_minutes) / 60.0

                    if len(free_slots) == 0:
                        color_status = "navy"
                        status_label = "Brak wolnych miejsc"
                        is_clickable = False
                    elif free_hours <= purple_max_hours:
                        color_status = "purple"
                        status_label = f"Ostatnie terminy ({len(free_slots)})"
                        is_clickable = True
                    else:
                        color_status = "green"
                        status_label = f"Wolne terminy ({len(free_slots)})"
                        is_clickable = True

            week_row.append(
                {
                    "date": day_obj,
                    "iso": day_iso,
                    "full_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                    "day_number": day_obj.day,
                    "color_status": color_status,
                    "status_label": status_label,
                    "is_clickable": is_clickable,
                    "free_slots": free_slots,
                }
            )
        weeks_data.append(week_row)

    selected_day_panel: dict[str, Any] | None = None
    if selected_day_str:
        try:
            target_date = date.fromisoformat(selected_day_str)
            target_day_off = get_day_off_entry(
                target_date, therapist_id=therapist.therapist_id
            )
            if today <= target_date <= max_date and target_day_off is None:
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

                t_res_conditions = [
                    Schedule.therapist_id == therapist.therapist_id,
                    _active_blocking_reservation_filter(now),
                    Reservation.start_at >= t_start,
                    Reservation.start_at <= t_end,
                ]
                if exclude_reservation_id is not None:
                    t_res_conditions.append(Reservation.reservation_id != exclude_reservation_id)

                t_reservations = db.session.scalars(
                    db.select(Reservation)
                    .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
                    .where(*t_res_conditions)
                ).all()

                raw_t_slots = calculate_available_slots(
                    t_schedules, t_reservations, duration_minutes
                )
                future_t_slots = _filter_future_slots_for_day(target_date, raw_t_slots)

                if t_schedules and future_t_slots:
                    prev_day = target_date - timedelta(days=1)
                    next_day = target_date + timedelta(days=1)
                    weekday_name = POLISH_WEEKDAYS[target_date.weekday()]

                    can_prev = (
                        prev_day >= today
                        and get_day_off_entry(
                            prev_day, therapist_id=therapist.therapist_id
                        )
                        is None
                    )
                    can_next = (
                        next_day <= max_date
                        and get_day_off_entry(
                            next_day, therapist_id=therapist.therapist_id
                        )
                        is None
                    )

                    selected_day_panel = {
                        "date": target_date,
                        "iso": target_date.isoformat(),
                        "full_label": f"{weekday_name}, {target_date.strftime('%d.%m.%Y')}",
                        "has_schedule": bool(t_schedules),
                        "free_slots": future_t_slots,
                        "can_go_prev_day": can_prev,
                        "prev_day_iso": prev_day.isoformat(),
                        "prev_day_year": prev_day.year,
                        "prev_day_month": prev_day.month,
                        "can_go_next_day": can_next,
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


def create_pending_reservation_hold(
    patient_id: int,
    therapist_id: int,
    specialization_id: int,
    work_date_str: str,
    start_time_str: str,
) -> tuple[bool, str, int | None]:
    """
    Tworzy 15-minutową blokadę terminu (status = 'PENDING') i przekierowuje do płatności:
    - Blokuje zapis w dni obecne w tabeli days_off (święta państwowe i urlopy terapeuty).
    - Zakłada blokadę FOR UPDATE na rekordzie grafiku terapeuty (odporność na równoczesne żądania).
    - Automatycznie zwalnia wygasłe blokady PENDING.
    """
    try:
        work_date = date.fromisoformat(work_date_str.strip())
        hour_str, min_str = start_time_str.strip().split(":")
        slot_start = datetime.combine(
            work_date, time(hour=int(hour_str), minute=int(min_str))
        )
    except ValueError:
        return False, "Nieprawidłowy format daty lub godziny wizyty.", None

    now = datetime.now()
    if slot_start <= now:
        return False, "Nie można zapisać się na termin, który już minął.", None

    if work_date > _get_patient_max_date():
        return False, "Wybrany termin wykracza poza maksymalny zakres rezerwacji.", None

    day_off = get_day_off_entry(work_date, therapist_id=therapist_id)
    if day_off is not None:
        return (
            False,
            f"Wybrany dzień ({work_date.strftime('%d.%m.%Y')} — {day_off.name}) jest dniem wolnym od pracy.",
            None,
        )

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
        return False, "Wybrany terapeuta lub specjalizacja nie są już dostępne.", None

    spec_cfg = get_specialization_config(link.specialization.name)
    duration_minutes = spec_cfg["duration_minutes"]
    slot_end = slot_start + timedelta(minutes=duration_minutes)

    matching_schedule = db.session.scalars(
        db.select(Schedule)
        .where(
            Schedule.therapist_id == therapist_id,
            Schedule.is_active.is_(True),
            Schedule.start_at <= slot_start,
            Schedule.end_at >= slot_end,
        )
        .with_for_update()
    ).first()

    if matching_schedule is None:
        return False, "Wybrana godzina nie mieści się w aktualnym grafiku pracy terapeuty.", None

    release_expired_pending_reservations(commit=False)

    own_existing_hold = db.session.scalars(
        db.select(Reservation).where(
            Reservation.patient_id == patient_id,
            Reservation.schedule_id == matching_schedule.schedule_id,
            Reservation.therapist_specialization_id == link.therapist_specialization_id,
            Reservation.start_at == slot_start,
            Reservation.end_at == slot_end,
            Reservation.status == "PENDING",
            Reservation.is_active.is_(True),
            Reservation.hold_expires_at > now,
        )
    ).first()

    if own_existing_hold is not None:
        db.session.commit()
        return (
            True,
            "Wznowiono istniejącą rezerwację tymczasową. Dokończ płatność przed upływem czasu.",
            own_existing_hold.reservation_id,
        )

    overlapping_therapist_visit = db.session.scalars(
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist_id,
            _active_blocking_reservation_filter(now),
            Reservation.start_at < slot_end,
            Reservation.end_at > slot_start,
        )
    ).first()

    if overlapping_therapist_visit is not None:
        db.session.rollback()
        return (
            False,
            "Wybrany termin został właśnie zarezerwowany przez innego pacjenta lub oczekuje na płatność.",
            None,
        )

    overlapping_patient_visit = db.session.scalars(
        db.select(Reservation).where(
            Reservation.patient_id == patient_id,
            _active_blocking_reservation_filter(now),
            Reservation.start_at < slot_end,
            Reservation.end_at > slot_start,
        )
    ).first()

    if overlapping_patient_visit is not None:
        db.session.rollback()
        return (
            False,
            "Masz już inną wizytę lub aktywną rezerwację oczekującą na płatność w tym czasie.",
            None,
        )

    hold_minutes = int(CLINIC_SCHEDULE_TABLE["reservation_hold_minutes"])
    hold_expires_at = now + timedelta(minutes=hold_minutes)

    new_reservation = Reservation(
        patient_id=patient_id,
        schedule_id=matching_schedule.schedule_id,
        therapist_specialization_id=link.therapist_specialization_id,
        start_at=slot_start,
        end_at=slot_end,
        status="PENDING",
        price_at_booking=link.price,
        hold_expires_at=hold_expires_at,
        is_active=True,
        created_at=now,
    )
    db.session.add(new_reservation)
    db.session.commit()

    return (
        True,
        f"Termin został tymczasowo zarezerwowany do godz. {hold_expires_at.strftime('%H:%M')}. Wybierz metodę płatności.",
        new_reservation.reservation_id,
    )


def cancel_own_pending_reservation(patient_id: int, reservation_id: int) -> tuple[bool, str]:
    """Pozwala pacjentowi dobrowolnie zwolnić własną nieopłaconą rezerwację PENDING."""
    now = datetime.now()
    reservation = db.session.scalars(
        db.select(Reservation)
        .where(
            Reservation.reservation_id == reservation_id,
            Reservation.patient_id == patient_id,
        )
        .with_for_update()
    ).first()

    if reservation is None or reservation.status != "PENDING" or not reservation.is_active:
        return False, "Nie znaleziono aktywnej rezerwacji oczekującej na płatność."

    reservation.status = "CANCELLED"
    reservation.is_active = False
    reservation.hold_expires_at = None
    reservation.cancelled_at = now
    reservation.cancellation_reason = "Anulowano przez pacjenta przed dokonaniem płatności."

    for p in reservation.payments:
        if p.status == "PENDING":
            p.status = "CANCELLED"
            p.is_code_used = True
            p.is_active = False

    db.session.commit()
    return True, "Zwolniono tymczasową rezerwację terminu."


def cancel_patient_confirmed_visit(patient_id: int, reservation_id: int) -> tuple[bool, str]:
    """
    Samodzielne odwołanie potwierdzonej wizyty przez pacjenta:
    - > 24h przed rozpoczęciem wizyty -> pełny zwrot pieniędzy na saldo pacjenta (i odjęcie z salda terapeuty).
    - <= 24h przed rozpoczęciem wizyty -> brak zwrotu pieniędzy.
    - Termin natychmiast wraca do puli wolnych godzin w grafiku terapeuty.
    """
    from app.web.services.payment_service import refund_reservation_if_paid

    now = datetime.now()
    reservation = db.session.scalars(
        db.select(Reservation)
        .where(
            Reservation.reservation_id == reservation_id,
            Reservation.patient_id == patient_id,
        )
        .with_for_update()
    ).first()

    if reservation is None or not reservation.is_active or reservation.status != "CONFIRMED":
        return False, "Nie znaleziono aktywnej wizyty do odwołania."

    if reservation.start_at <= now:
        return False, "Nie można odwołać wizyty, która już się rozpoczęła lub zakończyła."

    is_more_than_24h = (reservation.start_at - now) > timedelta(hours=24)
    visit_label = f"{reservation.start_at.strftime('%d.%m.%Y')} ({reservation.start_at.strftime('%H:%M')}–{reservation.end_at.strftime('%H:%M')})"

    if is_more_than_24h:
        reason = f"Odwołano przez pacjenta na ponad 24h przed wizytą ({visit_label})."
    else:
        reason = f"Odwołano przez pacjenta na mniej niż 24h przed wizytą ({visit_label}) — bez zwrotu."

    was_refunded, refund_amount = refund_reservation_if_paid(
        reservation=reservation,
        cancellation_reason=reason,
        force_refund=is_more_than_24h,
    )
    db.session.commit()

    if was_refunded:
        return (
            True,
            f"Odwołano wizytę z dnia {visit_label}. Ponieważ odwołanie nastąpiło ponad 24 godziny przed terminem, "
            f"zwrócono pełną kwotę {refund_amount:.2f} PLN na Twoje saldo.",
        )
    if is_more_than_24h:
        return (
            True,
            f"Odwołano wizytę z dnia {visit_label} (płatność była ustawiona na miejscu — nie pobierano środków).",
        )
    return (
        True,
        f"Odwołano wizytę z dnia {visit_label}. Zgodnie z regulaminem (mniej niż 24 godziny do wizyty) opłata nie podlega zwrotowi.",
    )


# ==============================================================================
# PRZEŁOŻENIE TERMINU WIZYTY (DLA PACJENTA, TERAPEUTY ORAZ ADMINISTRATORA)
# ==============================================================================
def get_reschedule_calendar_payload(
    reservation_id: int,
    year: int | None = None,
    month: int | None = None,
    patient_id: int | None = None,
    therapist_id: int | None = None,
) -> tuple[bool, dict[str, Any]]:
    """
    Zwraca dane kalendarza w formacie bezpiecznym do serializacji JSON
    dla okna pop-up „Przełożenie terminu wizyty”.
    """
    now = datetime.now()
    reservation = db.session.scalars(
        db.select(Reservation)
        .where(
            Reservation.reservation_id == reservation_id,
            Reservation.is_active.is_(True),
            Reservation.status == "CONFIRMED",
        )
        .options(
            joinedload(Reservation.schedule),
            joinedload(Reservation.patient).joinedload(Patient.user)
            if hasattr(Reservation, "patient")
            else joinedload(Reservation.therapist_specialization),
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
        )
    ).first()

    if reservation is None or reservation.start_at <= now:
        return False, {"message": "Nie znaleziono aktywnej nadchodzącej wizyty do przełożenia."}

    therapist = reservation.therapist_specialization.therapist
    specialization = reservation.therapist_specialization.specialization

    if patient_id is not None and reservation.patient_id != patient_id:
        return False, {"message": "Brak uprawnień do przełożenia tej wizyty."}
    if therapist_id is not None and therapist.therapist_id != therapist_id:
        return False, {"message": "Wizyta nie należy do wybranego terapeuty."}

    target_year = year if year is not None else reservation.start_at.year
    target_month = month if month is not None and (1 <= month <= 12) else reservation.start_at.month

    cal_data = build_patient_booking_calendar(
        therapist=therapist,
        specialization=specialization,
        year=target_year,
        month=target_month,
        selected_day_str=None,
        exclude_reservation_id=reservation.reservation_id,
    )

    current_date_iso = reservation.start_at.date().isoformat()
    current_start_str = reservation.start_at.strftime("%H:%M")
    current_weekday = POLISH_WEEKDAYS[reservation.start_at.weekday()]
    current_when_label = (
        f"{current_weekday}, {reservation.start_at.strftime('%d.%m.%Y')} "
        f"({reservation.start_at.strftime('%H:%M')}–{reservation.end_at.strftime('%H:%M')})"
    )

    serialized_weeks: list[list[dict[str, Any] | None]] = []
    for week in cal_data["weeks"]:
        s_week: list[dict[str, Any] | None] = []
        for day in week:
            if day is None:
                s_week.append(None)
                continue

            # Oznaczamy obecny termin wizyty, aby użytkownik nie wybrał identycznej godziny
            slots_out = []
            for slot in day["free_slots"]:
                is_current_slot = (
                    day["iso"] == current_date_iso and slot["start"] == current_start_str
                )
                slots_out.append(
                    {
                        "start": slot["start"],
                        "end": slot["end"],
                        "label": slot["label"],
                        "is_current": is_current_slot,
                    }
                )

            selectable_slots_count = sum(1 for s in slots_out if not s["is_current"])
            is_clickable = day["is_clickable"] and selectable_slots_count > 0

            s_week.append(
                {
                    "iso": day["iso"],
                    "full_label": day["full_label"],
                    "day_number": day["day_number"],
                    "color_status": day["color_status"],
                    "status_label": day["status_label"],
                    "is_clickable": is_clickable,
                    "is_current_visit_day": day["iso"] == current_date_iso,
                    "free_slots": slots_out,
                }
            )
        serialized_weeks.append(s_week)

    patient_name = (
        reservation.patient.user.full_name
        if reservation.patient and reservation.patient.user
        else f"Pacjent #{reservation.patient_id}"
    )

    return True, {
        "reservation_id": reservation.reservation_id,
        "therapist_name": therapist.user.full_name,
        "patient_name": patient_name,
        "specialization_name": specialization.name,
        "current_date_iso": current_date_iso,
        "current_start_str": current_start_str,
        "current_when_label": current_when_label,
        "year": cal_data["year"],
        "month": cal_data["month"],
        "month_name": cal_data["month_name"],
        "can_go_prev": cal_data["can_go_prev"],
        "can_go_next": cal_data["can_go_next"],
        "prev_year": cal_data["prev_year"],
        "prev_month": cal_data["prev_month"],
        "next_year": cal_data["next_year"],
        "next_month": cal_data["next_month"],
        "duration_minutes": cal_data["duration_minutes"],
        "weeks": serialized_weeks,
    }


def reschedule_confirmed_reservation(
    reservation_id: int,
    new_work_date_str: str,
    new_start_time_str: str,
    patient_id: int | None = None,
    therapist_id: int | None = None,
) -> tuple[bool, str]:
    """
    Przekłada potwierdzoną wizytę (CONFIRMED) na nowy dzień i godzinę z zachowaniem
    dotychczasowego statusu płatności i ceny konsultacji.
    Najpierw weryfikuje i blokuje nowy termin — jeśli jest niedostępny, wykonuje rollback
    i pozostawia dotychczasowy termin wizyty bez zmian.
    """
    try:
        new_work_date = date.fromisoformat(new_work_date_str.strip())
        hour_str, min_str = new_start_time_str.strip().split(":")
        new_start = datetime.combine(
            new_work_date, time(hour=int(hour_str), minute=int(min_str))
        )
    except ValueError:
        return False, "Wybierz poprawny nowy dzień oraz godzinę wizyty. Dotychczasowy termin pozostał bez zmian."

    now = datetime.now()
    if new_start <= now:
        return False, "Nie można przełożyć wizyty na termin, który już minął. Dotychczasowy termin pozostał bez zmian."

    if new_work_date > _get_patient_max_date():
        return False, "Wybrany termin wykracza poza maksymalny zakres kalendarza. Dotychczasowy termin pozostał bez zmian."

    reservation = db.session.scalars(
        db.select(Reservation)
        .where(
            Reservation.reservation_id == reservation_id,
            Reservation.is_active.is_(True),
            Reservation.status == "CONFIRMED",
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
        )
        .with_for_update()
    ).first()

    if reservation is None:
        return False, "Nie znaleziono aktywnej potwierdzonej wizyty do przełożenia."

    old_label = (
        f"{reservation.start_at.strftime('%d.%m.%Y')} "
        f"({reservation.start_at.strftime('%H:%M')}–{reservation.end_at.strftime('%H:%M')})"
    )

    if reservation.start_at <= now:
        return False, "Nie można przełożyć wizyty, która już się rozpoczęła lub zakończyła."

    target_therapist_id = reservation.therapist_specialization.therapist_id
    if patient_id is not None and reservation.patient_id != patient_id:
        return False, "Brak uprawnień do przełożenia tej wizyty."
    if therapist_id is not None and target_therapist_id != therapist_id:
        return False, "Wizyta nie jest przypisana do tego terapeuty."

    if new_start == reservation.start_at:
        return False, f"Wybrany termin jest identyczny z obecnym ({old_label})."

    day_off = get_day_off_entry(new_work_date, therapist_id=target_therapist_id)
    if day_off is not None:
        db.session.rollback()
        return (
            False,
            f"Przełożenie wizyty nie powiodło się — dzień {new_work_date.strftime('%d.%m.%Y')} ({day_off.name}) jest wolny od pracy. "
            f"Twój dotychczasowy termin ({old_label}) pozostał bez zmian. Możesz spróbować wybrać inny dzień.",
        )

    duration = reservation.end_at - reservation.start_at
    if duration.total_seconds() <= 0:
        spec_cfg = get_specialization_config(
            reservation.therapist_specialization.specialization.name
        )
        duration = timedelta(minutes=spec_cfg["duration_minutes"])
    new_end = new_start + duration

    matching_schedule = db.session.scalars(
        db.select(Schedule)
        .where(
            Schedule.therapist_id == target_therapist_id,
            Schedule.is_active.is_(True),
            Schedule.start_at <= new_start,
            Schedule.end_at >= new_end,
        )
        .with_for_update()
    ).first()

    if matching_schedule is None:
        db.session.rollback()
        return (
            False,
            f"Przełożenie wizyty nie powiodło się — wybrana godzina nie mieści się już w aktualnym grafiku pracy terapeuty. "
            f"Twój dotychczasowy termin ({old_label}) pozostał bez zmian. Możesz spróbować wybrać inną godzinę.",
        )

    release_expired_pending_reservations(commit=False)

    overlapping_therapist_visit = db.session.scalars(
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == target_therapist_id,
            Reservation.reservation_id != reservation.reservation_id,
            _active_blocking_reservation_filter(now),
            Reservation.start_at < new_end,
            Reservation.end_at > new_start,
        )
    ).first()

    if overlapping_therapist_visit is not None:
        db.session.rollback()
        return (
            False,
            f"Przełożenie wizyty nie powiodło się, ponieważ wybrany termin został już w międzyczasie zajęty. "
            f"Twój dotychczasowy termin ({old_label}) pozostał bez zmian — możesz spróbować przełożyć wizytę na inną godzinę.",
        )

    overlapping_patient_visit = db.session.scalars(
        db.select(Reservation).where(
            Reservation.patient_id == reservation.patient_id,
            Reservation.reservation_id != reservation.reservation_id,
            _active_blocking_reservation_filter(now),
            Reservation.start_at < new_end,
            Reservation.end_at > new_start,
        )
    ).first()

    if overlapping_patient_visit is not None:
        db.session.rollback()
        return (
            False,
            f"Przełożenie wizyty nie powiodło się — w wybranym czasie istnieje już inna rezerwacja pacjenta. "
            f"Dotychczasowy termin ({old_label}) pozostał bez zmian. Możesz spróbować wybrać inną godzinę.",
        )

    new_weekday = POLISH_WEEKDAYS[new_start.weekday()]
    new_label = (
        f"{new_weekday}, {new_start.strftime('%d.%m.%Y')} "
        f"({new_start.strftime('%H:%M')}–{new_end.strftime('%H:%M')})"
    )

    reservation.schedule_id = matching_schedule.schedule_id
    reservation.start_at = new_start
    reservation.end_at = new_end
    db.session.commit()

    return (
        True,
        f"Przełożono wizytę z {old_label} na nowy termin: {new_label}.",
    )