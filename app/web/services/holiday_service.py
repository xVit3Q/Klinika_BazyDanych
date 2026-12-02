from datetime import date
import holidays
from sqlalchemy import and_, inspect, or_

from app.database import db
from app.database.models import DayOff

_SYNCED_YEARS_CACHE: set[int] = set()


def _ensure_days_off_table_exists() -> None:
    """Tworzy tabelę days_off w MySQL, jeśli nie została jeszcze utworzona przez init-db."""
    inspector = inspect(db.engine)
    if not inspector.has_table(DayOff.__tablename__):
        DayOff.__table__.create(db.engine, checkfirst=True)


def sync_polish_holidays_to_db(years: list[int] | None = None, commit: bool = True) -> int:
    """
    Pobiera polskie święta z biblioteki `holidays` (w języku polskim)
    i zapisuje brakujące wpisy w tabeli `days_off` (therapist_id=None, day_type='HOLIDAY').
    """
    _ensure_days_off_table_exists()

    if years is None:
        current_year = date.today().year
        years = [current_year - 1, current_year, current_year + 1, current_year + 2]

    years_to_sync = [y for y in sorted(set(years)) if y not in _SYNCED_YEARS_CACHE]
    if not years_to_sync:
        return 0

    pl_holidays = holidays.country_holidays("PL", years=years_to_sync, language="pl")

    min_date = date(min(years_to_sync), 1, 1)
    max_date = date(max(years_to_sync), 12, 31)

    existing_dates = set(
        db.session.scalars(
            db.select(DayOff.off_date).where(
                DayOff.therapist_id.is_(None),
                DayOff.day_type == "HOLIDAY",
                DayOff.off_date >= min_date,
                DayOff.off_date <= max_date,
            )
        ).all()
    )

    inserted = 0
    for holiday_date, holiday_name in sorted(pl_holidays.items()):
        if holiday_date not in existing_dates:
            db.session.add(
                DayOff(
                    therapist_id=None,
                    off_date=holiday_date,
                    day_type="HOLIDAY",
                    name=str(holiday_name),
                    is_active=True,
                )
            )
            inserted += 1

    if commit and inserted > 0:
        db.session.commit()

    _SYNCED_YEARS_CACHE.update(years_to_sync)
    return inserted


def get_days_off_map(
    start_date: date,
    end_date: date,
    therapist_id: int | None = None,
) -> dict[date, DayOff]:
    """
    Zwraca słownik {data: obiekt DayOff} dla zadanego zakresu dat.
    Uwzględnia globalne święta (therapist_id IS NULL) oraz ewentualne przyszłe
    urlopy wybranego terapeuty (therapist_id == therapist_id).
    """
    years_needed = list(range(start_date.year, end_date.year + 1))
    sync_polish_holidays_to_db(years=years_needed, commit=True)

    owner_filter = (
        or_(DayOff.therapist_id.is_(None), DayOff.therapist_id == therapist_id)
        if therapist_id is not None
        else DayOff.therapist_id.is_(None)
    )

    rows = db.session.scalars(
        db.select(DayOff)
        .where(
            DayOff.is_active.is_(True),
            DayOff.off_date >= start_date,
            DayOff.off_date <= end_date,
            owner_filter,
        )
        .order_by(DayOff.therapist_id.asc())  # globalne święta (None) jako pierwsze
    ).all()

    result: dict[date, DayOff] = {}
    for item in rows:
        # Jeśli na ten sam dzień przypada święto państwowe i urlop, priorytet ma święto państwowe
        if item.off_date not in result or item.therapist_id is None:
            result[item.off_date] = item
    return result


def get_day_off_entry(target_date: date, therapist_id: int | None = None) -> DayOff | None:
    """Zwraca wpis z tabeli `days_off` dla pojedynczej daty lub None."""
    return get_days_off_map(target_date, target_date, therapist_id=therapist_id).get(target_date)