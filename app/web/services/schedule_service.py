import calendar
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import joinedload

from app.clinic_settings import (
    CALENDAR_STATUS_TABLE,
    CLINIC_SCHEDULE_TABLE,
    get_specialization_config,
)
from app.database import db
from app.database.models import (
    Patient,
    Payment,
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

POLISH_MONTHS_GENITIVE = [
    "",
    "stycznia",
    "lutego",
    "marca",
    "kwietnia",
    "maja",
    "czerwca",
    "lipca",
    "sierpnia",
    "września",
    "października",
    "listopada",
    "grudnia",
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


def release_expired_pending_reservations(commit: bool = True) -> int:
    """
    Automatycznie zwalnia wszystkie niepotwierdzone rezerwacje PENDING,
    których 15-minutowy limit czasu (hold_expires_at) już minął.
    """
    now = datetime.now()
    expired_list = db.session.scalars(
        db.select(Reservation).where(
            Reservation.is_active.is_(True),
            Reservation.status == "PENDING",
            Reservation.hold_expires_at.is_not(None),
            Reservation.hold_expires_at <= now,
        )
    ).all()

    if not expired_list:
        return 0

    for res in expired_list:
        res.status = "CANCELLED"
        res.is_active = False
        res.cancelled_at = now
        res.cancellation_reason = "Czas 15 minut na opłacenie rezerwacji upłynął."
        for p in res.payments:
            if p.status == "PENDING":
                p.status = "CANCELLED"
                p.is_code_used = True
                p.is_active = False

    if commit:
        db.session.commit()
    return len(expired_list)


def _blocking_reservation_sql_filter(now: datetime):
    """Filtruje wizyty CONFIRMED oraz nieprzeterminowane blokady PENDING."""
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


def clamp_calendar_month(year: int, month: int) -> tuple[int, int, bool, bool]:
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
    start_h = CLINIC_SCHEDULE_TABLE["work_day_start_hour"]
    end_h = CLINIC_SCHEDULE_TABLE["work_day_end_hour"]
    return [(hour, f"{hour:02d}:00") for hour in range(start_h, end_h + 1)]


def save_therapist_schedule_for_days(
    therapist_id: int,
    selected_dates: list[date],
    start_hour: int,
    end_hour: int,
) -> tuple[bool, str]:
    if not selected_dates:
        return False, "Zaznacz w kalendarzu przynajmniej jeden dzień pracy."

    now = datetime.now()
    today = now.date()

    if any(d < today for d in selected_dates):
        return False, "Nie można dodać ani edytować grafiku dla dni, które już minęły."

    min_h = CLINIC_SCHEDULE_TABLE["work_day_start_hour"]
    max_h = CLINIC_SCHEDULE_TABLE["work_day_end_hour"]

    if not (min_h <= start_hour < end_hour <= max_h):
        return (
            False,
            f"Godzina rozpoczęcia musi być wcześniejsza niż zakończenia "
            f"i mieścić się w przedziale {min_h:02d}:00–{max_h:02d}:00.",
        )

    if today in selected_dates:
        constraints = get_today_schedule_constraints()
        if not constraints["can_schedule_today"]:
            return (
                False,
                "Dzisiejszy dzień pracy dobiegł końca — nie można już dodać godzin na dzisiaj.",
            )
        earliest_h = constraints["earliest_today_start_hour"]
        if start_hour < earliest_h:
            return (
                False,
                f"Dla dzisiejszego dnia (aktualna godzina: {constraints['current_time_str']}) "
                f"najwcześniejsza możliwa godzina rozpoczęcia pracy to {earliest_h:02d}:00.",
            )

    release_expired_pending_reservations(commit=False)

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
            r.is_active
            and (
                r.status == "CONFIRMED"
                or (r.status == "PENDING" and r.hold_expires_at and r.hold_expires_at > now)
            )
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
            f"Nie zmieniono grafiku dla dni ({', '.join(skipped_dates)}), ponieważ są tam już umówione lub rezerwowane wizyty.",
        )

    msg = f"Zapisano godziny pracy ({start_hour:02d}:00–{end_hour:02d}:00) dla {saved_count} dni."
    if skipped_dates:
        msg += f" Pominięto dni z aktywnymi wizytami: {', '.join(skipped_dates)}."
    return True, msg


def cancel_therapist_day(therapist_id: int, work_date: date) -> tuple[bool, str]:
    """
    Odwołuje cały dzień pracy terapeuty, anuluje powiązane wizyty (CONFIRMED i PENDING)
    oraz automatycznie zwraca środki na saldo pacjentów za wizyty wcześniej opłacone online.
    """
    from app.web.services.payment_service import refund_reservation_if_paid

    day_start = datetime.combine(work_date, time.min)
    day_end = datetime.combine(work_date, time.max)

    schedules = db.session.scalars(
        db.select(Schedule)
        .where(
            Schedule.therapist_id == therapist_id,
            Schedule.is_active.is_(True),
            Schedule.start_at >= day_start,
            Schedule.start_at <= day_end,
        )
        .with_for_update()
    ).all()

    if not schedules:
        return False, "W tym dniu terapeuta nie ma ustawionego grafiku."

    cancelled_visits = 0
    refunded_count = 0
    total_refunded = Decimal("0.00")
    date_label = work_date.strftime("%d.%m.%Y")

    for sched in schedules:
        sched.is_active = False
        reservations_to_cancel = db.session.scalars(
            db.select(Reservation)
            .where(
                Reservation.schedule_id == sched.schedule_id,
                Reservation.is_active.is_(True),
                Reservation.status.in_(["CONFIRMED", "PENDING"]),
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
        ).unique().all()

        for res in reservations_to_cancel:
            cancelled_visits += 1
            was_refunded, refund_amount = refund_reservation_if_paid(
                reservation=res,
                cancellation_reason=f"Dzień pracy ({date_label}) został odwołany przez terapeutę.",
            )
            if was_refunded:
                refunded_count += 1
                total_refunded += refund_amount

    db.session.commit()

    if cancelled_visits > 0 and refunded_count > 0:
        return (
            True,
            f"Odwołano dzień pracy ({date_label}), anulowano wizyty ({cancelled_visits}) "
            f"oraz zwrócono środki za opłacone wizyty ({refunded_count} szt., łącznie {total_refunded:.2f} PLN).",
        )
    if cancelled_visits > 0:
        return (
            True,
            f"Odwołano dzień pracy ({date_label}) oraz anulowano powiązane wizyty ({cancelled_visits}).",
        )
    return True, f"Odwołano dzień pracy ({date_label})."


def cancel_single_reservation(therapist_id: int, reservation_id: int) -> tuple[bool, str]:
    """
    Odwołuje pojedynczą wizytę przypisaną do terapeuty, zwalnia jej termin
    i automatycznie zwraca środki na saldo pacjenta, jeśli wizyta była opłacona.
    """
    from app.web.services.payment_service import refund_reservation_if_paid

    stmt = (
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Reservation.reservation_id == reservation_id,
            Schedule.therapist_id == therapist_id,
            Reservation.is_active.is_(True),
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
    )
    reservation = db.session.scalars(stmt).first()

    if reservation is None or reservation.status == "CANCELLED":
        return False, "Nie znaleziono aktywnej wizyty do odwołania."

    visit_date_str = reservation.start_at.strftime("%d.%m.%Y")
    visit_time_str = f"{reservation.start_at.strftime('%H:%M')}–{reservation.end_at.strftime('%H:%M')}"

    was_refunded, refund_amount = refund_reservation_if_paid(
        reservation=reservation,
        cancellation_reason=f"Wizyta z dnia {visit_date_str} ({visit_time_str}) została odwołana przez terapeutę.",
    )

    db.session.commit()

    if was_refunded:
        return (
            True,
            f"Odwołano wizytę z dnia {visit_date_str} ({visit_time_str}) "
            f"i automatycznie zwrócono pacjentowi {refund_amount:.2f} PLN na saldo.",
        )
    return (
        True,
        f"Odwołano wizytę z dnia {visit_date_str} ({visit_time_str}).",
    )


def calculate_available_slots(
    schedules: list[Schedule],
    reservations: list[Reservation],
    duration_minutes: int,
) -> list[dict[str, Any]]:
    now = datetime.now()
    duration = timedelta(minutes=duration_minutes)
    active_reservations = sorted(
        [
            r
            for r in reservations
            if r.is_active
            and (
                r.status == "CONFIRMED"
                or (r.status == "PENDING" and r.hold_expires_at and r.hold_expires_at > now)
            )
        ],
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
    release_expired_pending_reservations(commit=True)

    now = datetime.now()
    today = now.date()
    days_ahead = CLINIC_SCHEDULE_TABLE["upcoming_visits_days"]
    end_date = today + timedelta(days=days_ahead - 1)

    window_start = datetime.combine(today, time.min)
    window_end = datetime.combine(end_date, time.max)

    stmt = (
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist_id,
            _blocking_reservation_sql_filter(now),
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

def get_today_schedule_constraints() -> dict[str, Any]:

    now = datetime.now()
    min_h = CLINIC_SCHEDULE_TABLE["work_day_start_hour"]
    max_h = CLINIC_SCHEDULE_TABLE["work_day_end_hour"]

    # Najbliższa pełna godzina w przyszłości (np. 14:00 -> 15, 14:35 -> 15)
    earliest_today_start = max(min_h, now.hour + 1)
    can_schedule_today = earliest_today_start < max_h

    return {
        "today_iso": now.date().isoformat(),
        "current_time_str": now.strftime("%H:%M"),
        "earliest_today_start_hour": earliest_today_start,
        "can_schedule_today": can_schedule_today,
    }

def build_therapist_month_calendar(
    therapist: Therapist,
    year: int,
    month: int,
    selected_day_str: str | None = None,
) -> dict[str, Any]:
    release_expired_pending_reservations(commit=True)

    now = datetime.now()
    today = now.date()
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
            _blocking_reservation_sql_filter(now),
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
                "is_past": day_obj < today,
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
def get_therapist_completed_visits(therapist_id: int, limit: int = 40) -> list[dict[str, Any]]:
    """
    Pobiera zakończone wizyty terapeuty (end_at < now, status == 'CONFIRMED')
    wraz z informacją o statusie płatności (opłacona online vs do rozliczenia na miejscu).
    """
    now = datetime.now()
    stmt = (
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist_id,
            Reservation.is_active.is_(True),
            Reservation.status == "CONFIRMED",
            Reservation.end_at < now,
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.patient).joinedload(Patient.user),
            joinedload(Reservation.payments),
        )
        .order_by(Reservation.start_at.desc())
        .limit(limit)
    )
    rows = list(db.session.scalars(stmt).unique().all())

    result: list[dict[str, Any]] = []
    for res in rows:
        day_obj = res.start_at.date()
        weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
        paid_online = any(p.status == "PAID" for p in res.payments)
        paid_on_site = any(p.status == "PAID_ON_SITE" for p in res.payments)
        pending_on_site = any(p.status == "PAY_ON_SITE" for p in res.payments)

        if paid_online:
            payment_status_label = "Opłacona online"
            payment_badge = "success"
        elif paid_on_site:
            payment_status_label = "Opłacona na miejscu"
            payment_badge = "success"
        elif pending_on_site:
            payment_status_label = "Oczekuje na rozliczenie w recepcji"
            payment_badge = "warning"
        else:
            payment_status_label = "Rozliczona"
            payment_badge = "info"

        result.append(
            {
                "reservation_id": res.reservation_id,
                "day_label": f"{weekday_name}, {day_obj.strftime('%d.%m.%Y')}",
                "time_label": f"{res.start_at.strftime('%H:%M')} – {res.end_at.strftime('%H:%M')}",
                "specialization_name": res.therapist_specialization.specialization.name,
                "patient_name": res.patient.user.full_name if res.patient and res.patient.user else f"Pacjent #{res.patient_id}",
                "price_formatted": f"{Decimal(res.price_at_booking):.2f} PLN",
                "payment_status_label": payment_status_label,
                "payment_badge": payment_badge,
                "can_settle_on_site": pending_on_site,
            }
        )
    return result
def build_therapist_dashboard_context(therapist, is_admin_preview: bool = False) -> dict:
    """Buduje kompletny słownik danych dla wspólnego widoku therapist/dashboard.html."""
    from decimal import Decimal
    from flask import request
    from app.web.services.payment_service import (
        ensure_therapist_wallet_ready,
        get_therapist_wallet_transactions,
    )

    ensure_therapist_wallet_ready(therapist.therapist_id)

    active_tab = request.args.get("tab", "visits")
    if active_tab not in {"visits", "completed", "schedule", "wallet"}:
        active_tab = "visits"

    today = date.today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month
    selected_day = request.args.get("day", default=None, type=str)

    return {
        "therapist": therapist,
        "active_tab": active_tab,
        "upcoming_week": get_upcoming_week_grouped(therapist.therapist_id),
        "completed_visits": get_therapist_completed_visits(therapist.therapist_id),
        "calendar_data": build_therapist_month_calendar(
            therapist=therapist,
            year=year,
            month=month,
            selected_day_str=selected_day,
        ),
        "schedule_rules": CLINIC_SCHEDULE_TABLE,
        "wallet_balance": f"{Decimal(therapist.balance):.2f}",
        "wallet_transactions": get_therapist_wallet_transactions(therapist.therapist_id),
        "is_admin_preview": is_admin_preview,
    }
def _format_visits_count_label(count: int) -> str:
    if count == 0:
        return "Brak wizyt"
    if count == 1:
        return "1 wizyta"
    if 2 <= count % 10 <= 4 and not (12 <= count % 100 <= 14):
        return f"{count} wizyty"
    return f"{count} wizyt"


def get_upcoming_week_grouped(therapist_id: int) -> list[dict[str, Any]]:
    """Zwraca nadchodzące 14 dni (2 tygodnie) pogrupowane dziennie z liczbą wizyt."""
    release_expired_pending_reservations(commit=True)

    now = datetime.now()
    today = now.date()
    days_ahead = 14
    end_date = today + timedelta(days=days_ahead - 1)

    window_start = datetime.combine(today, time.min)
    window_end = datetime.combine(end_date, time.max)

    stmt = (
        db.select(Reservation)
        .join(Schedule, Reservation.schedule_id == Schedule.schedule_id)
        .where(
            Schedule.therapist_id == therapist_id,
            _blocking_reservation_sql_filter(now),
            Reservation.start_at >= window_start,
            Reservation.start_at <= window_end,
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.patient).joinedload(Patient.user),
            joinedload(Reservation.payments),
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
        month_genitive = POLISH_MONTHS_GENITIVE[day_obj.month]
        header_label = f"{weekday_name} — {day_obj.day} {month_genitive}"
        day_visits = visits_by_date.get(day_obj, [])

        grouped_days.append(
            {
                "date": day_obj,
                "iso": day_obj.isoformat(),
                "header_label": header_label,
                "is_today": offset == 0,
                "visits": day_visits,
                "visits_count": len(day_visits),
                "visits_count_label": _format_visits_count_label(len(day_visits)),
            }
        )

    return grouped_days


def get_today_schedule_constraints() -> dict[str, Any]:
    now = datetime.now()
    min_h = CLINIC_SCHEDULE_TABLE["work_day_start_hour"]
    max_h = CLINIC_SCHEDULE_TABLE["work_day_end_hour"]

    earliest_today_start = max(min_h, now.hour + 1)
    can_schedule_today = earliest_today_start < max_h

    return {
        "today_iso": now.date().isoformat(),
        "current_time_str": now.strftime("%H:%M"),
        "earliest_today_start_hour": earliest_today_start,
        "can_schedule_today": can_schedule_today,
    }


def build_therapist_month_calendar(
    therapist: Therapist,
    year: int,
    month: int,
    selected_day_str: str | None = None,
) -> dict[str, Any]:
    release_expired_pending_reservations(commit=True)

    now = datetime.now()
    today = now.date()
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
            _blocking_reservation_sql_filter(now),
            Reservation.start_at >= month_start,
            Reservation.start_at <= month_end,
        )
        .options(
            joinedload(Reservation.therapist_specialization).joinedload(
                TherapistSpecialization.specialization
            ),
            joinedload(Reservation.patient).joinedload(Patient.user),
            joinedload(Reservation.payments),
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
                status_label = "Brak dyżuru"
            else:
                min_slots = calculate_available_slots(
                    day_schedules, day_reservations, min_duration
                )
                if len(min_slots) == 0:
                    color_status = "red"
                    status_label = "Brak wolnych miejsc"
                elif visits_count == CALENDAR_STATUS_TABLE["green_max_visits"]:
                    color_status = "green"
                    status_label = "Dzień wolny"
                else:
                    color_status = "blue"
                    status_label = _format_visits_count_label(visits_count)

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

            prev_d = day_obj - timedelta(days=1)
            next_d = day_obj + timedelta(days=1)

            day_info = {
                "date": day_obj,
                "iso": day_iso,
                "day_number": day_obj.day,
                "weekday_index": day_obj.weekday(),
                "is_past": day_obj < today,
                "display_label": f"{POLISH_WEEKDAYS[day_obj.weekday()]} — {day_obj.day} {POLISH_MONTHS_GENITIVE[day_obj.month]}",
                "color_status": color_status,
                "status_label": status_label,
                "visits_count": visits_count,
                "reservations": day_reservations,
                "shifts": shifts_labels,
                "has_schedule": bool(day_schedules),
                "can_cancel_day": bool(day_schedules) and day_obj >= today,
                "slots_by_specialization": slots_by_specialization,
                "prev_iso": prev_d.isoformat(),
                "prev_year": prev_d.year,
                "prev_month": prev_d.month,
                "next_iso": next_d.isoformat(),
                "next_year": next_d.year,
                "next_month": next_d.month,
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


def build_therapist_dashboard_context(therapist, is_admin_preview: bool = False) -> dict:
    """Buduje kompletny słownik danych dla wspólnego widoku therapist/dashboard.html."""
    from flask import request
    from app.web.services.payment_service import ensure_therapist_wallet_ready

    ensure_therapist_wallet_ready(therapist.therapist_id)

    active_tab = request.args.get("tab", "visits")
    if active_tab not in {"visits", "completed", "schedule"}:
        active_tab = "visits"

    today = date.today()
    year = request.args.get("year", default=today.year, type=int)
    month = request.args.get("month", default=today.month, type=int)
    if not (1 <= month <= 12):
        month = today.month
    selected_day = request.args.get("day", default=None, type=str)

    return {
        "therapist": therapist,
        "active_tab": active_tab,
        "upcoming_week": get_upcoming_week_grouped(therapist.therapist_id),
        "completed_visits": get_therapist_completed_visits(therapist.therapist_id),
        "calendar_data": build_therapist_month_calendar(
            therapist=therapist,
            year=year,
            month=month,
            selected_day_str=selected_day,
        ),
        "schedule_rules": CLINIC_SCHEDULE_TABLE,
        "wallet_balance": f"{Decimal(therapist.balance):.2f}",
        "is_admin_preview": is_admin_preview,
    }