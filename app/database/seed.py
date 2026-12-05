"""
Narzędzie do inicjalizacji i czyszczenia lokalnej bazy danych (XAMPP / MySQL / MariaDB).

Uruchamianie z katalogu głównego projektu (Klinika_BazyDanych):
    python -m app.database.seed init                # tworzy strukturę, admina, specjalizacje, święta i dane testowe
    python -m app.database.seed init --only-admin   # tworzy strukturę, konto admina, specjalizacje i święta (bez kont demo)
    python -m app.database.seed clear               # usuwa wszystkie rekordy (pyta o potwierdzenie)
    python -m app.database.seed clear --yes         # usuwa wszystkie rekordy bez pytania o potwierdzenie
    python -m app.database.seed --clear --init --yes # pełny reset: czyści bazę i wgrywa dane od nowa

Obsługiwane są także flagi z podwójnym myślnikiem:
    python -m app.database.seed --init
    python -m app.database.seed --clear --yes
"""

from __future__ import annotations

import argparse
import calendar
import re
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

# Umożliwia uruchomienie zarówno przez `python -m app.database.seed`, jak i `python app/database/seed.py`
PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from flask import current_app
from sqlalchemy import create_engine, func, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app import create_app
from app.database import db
from app.database.models import (
    DayOff,
    Patient,
    Payment,
    Reservation,
    Schedule,
    Specialization,
    Therapist,
    TherapistSpecialization,
    User,
    WalletTransaction,
)

# ==============================================================================
# KONFIGURACJA DANYCH PRZYKŁADOWYCH NA WYSOKOŚCI PLIKU SEED
# ==============================================================================
# Domyślne godziny pracy wszystkich przykładowych terapeutów (Pon–Pt w miesiącu utworzenia)
DEMO_SHIFT_START_HOUR = 8
DEMO_SHIFT_END_HOUR = 16

# Domyślny czas trwania przykładowej wizyty (w minutach), jeśli brak w clinic_settings.py
DEFAULT_VISIT_DURATION_MINUTES = 50

_POLISH_CHAR_MAP = str.maketrans(
    "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ",
    "acelnoszzACELNOSZZ",
)


# ==============================================================================
# 1. PARSOWANIE ARGUMENTÓW I DIAGNOSTYKA POŁĄCZENIA Z XAMPP
# ==============================================================================
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Inicjalizacja i czyszczenie bazy danych kliniki."
    )
    parser.add_argument(
        "commands",
        nargs="*",
        choices=("init", "clear"),
        help="Tryb pracy: init, clear lub oba polecenia (clear init).",
    )
    parser.add_argument("--init", action="store_true", help="Uruchamia inicjalizację bazy.")
    parser.add_argument("--clear", action="store_true", help="Czyści wszystkie tabele ORM.")
    parser.add_argument(
        "-y", "--yes", action="store_true",
        help="Pomija pytanie o potwierdzenie podczas czyszczenia.",
    )
    parser.add_argument(
        "--only-admin", action="store_true",
        help="Tworzy strukturę, administratora, specjalizacje i święta, bez danych demo.",
    )

    args = parser.parse_args()
    args.do_clear = args.clear or "clear" in args.commands
    args.do_init = args.init or "init" in args.commands

    if not args.do_clear and not args.do_init:
        parser.error("Podaj 'init', 'clear' albo odpowiednie flagi --init / --clear.")

    if args.yes and not args.do_clear:
        parser.error("--yes można użyć wyłącznie razem z czyszczeniem bazy.")

    if args.only_admin and not args.do_init:
        parser.error("--only-admin można użyć wyłącznie razem z inicjalizacją.")

    return args


def print_connection_banner() -> None:
    """Wypisuje ścieżkę skryptu oraz docelową bazę danych w XAMPP."""
    raw_uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    safe_uri = raw_uri
    try:
        safe_uri = make_url(raw_uri).render_as_string(hide_password=True)
    except Exception:
        pass

    print(f"[INFO] Plik skryptu : {Path(__file__).resolve()}")
    print(f"[INFO] Baza docelowa: {safe_uri}")

    try:
        version = db.session.execute(text("SELECT VERSION()")).scalar()
        current_db = db.session.execute(text("SELECT DATABASE()")).scalar()
        print(f"[INFO] Serwer MySQL : {version} | aktywna baza: {current_db}")
    except SQLAlchemyError as exc:
        print(f"[UWAGA] Nie odczytano wersji bazy (zostanie utworzona przy init): {exc}")
        db.session.rollback()


def print_table_counts(header: str) -> None:
    """Wyświetla liczbę rekordów we wszystkich tabelach zarejestrowanych w ORM."""
    db.session.remove()
    inspector = inspect(db.engine)
    existing_tables = {name.lower() for name in inspector.get_table_names()}

    print(f"\n--- {header} ---")
    for table in sorted(db.metadata.tables.values(), key=lambda item: item.name):
        table_name = table.name
        if table_name.lower() not in existing_tables:
            print(f"  {table_name:<26} : (brak tabeli)")
            continue

        count = db.session.execute(
            text(f"SELECT COUNT(*) FROM `{table_name}`")
        ).scalar_one()
        print(f"  {table_name:<26} : {count}")

    db.session.rollback()


# ==============================================================================
# 2. TWORZENIE SCHEMATU BAZY DANYCH I UZUPEŁNIANIE KOLUMN
# ==============================================================================
def ensure_database_schema() -> None:
    """
    Tworzy bazę w MySQL/MariaDB (jeśli nie istnieje), tworzy wszystkie tabele ORM
    oraz dba o obecność dodatkowych kolumn w istniejących tabelach.
    """
    db_uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if db_uri.startswith("mysql"):
        url = make_url(db_uri)
        target_db = url.database
        if target_db:
            server_engine = create_engine(url.set(database=None))
            try:
                with server_engine.begin() as conn:
                    conn.execute(
                        text(
                            f"CREATE DATABASE IF NOT EXISTS `{target_db}` "
                            "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                        )
                    )
            finally:
                server_engine.dispose()

    db.session.remove()
    db.create_all()

    inspector = inspect(db.engine)
    existing_tables = {name.lower() for name in inspector.get_table_names()}
    with db.engine.begin() as conn:
        if "therapists" in existing_tables:
            therapist_cols = {col["name"].lower() for col in inspector.get_columns("therapists")}
            if "phone_number" not in therapist_cols:
                conn.execute(text("ALTER TABLE `therapists` ADD COLUMN `phone_number` VARCHAR(20) NULL"))
            if "contact_email" not in therapist_cols:
                conn.execute(text("ALTER TABLE `therapists` ADD COLUMN `contact_email` VARCHAR(255) NULL"))

        if "patients" in existing_tables:
            patient_cols = {col["name"].lower() for col in inspector.get_columns("patients")}
            if "phone_number" not in patient_cols:
                conn.execute(text("ALTER TABLE `patients` ADD COLUMN `phone_number` VARCHAR(20) NULL"))
            if "birth_date" not in patient_cols:
                conn.execute(text("ALTER TABLE `patients` ADD COLUMN `birth_date` DATE NULL"))

    print("[OK] Zweryfikowano i utworzono strukturę tabel bazy danych.")


# ==============================================================================
# 3. KONTO ADMINISTRATORA JAKO PIERWSZY REKORD
# ==============================================================================
def ensure_admin_account() -> User:
    """
    Tworzy konto administratora jako PIERWSZY rekord w tabeli users na podstawie
    ADMIN_LOGIN i ADMIN_PASSWORD z pliku .env.
    """
    admin_login = str(current_app.config.get("ADMIN_LOGIN") or "admin").strip()
    admin_password = str(current_app.config.get("ADMIN_PASSWORD") or "1234").strip()

    if not admin_login or not admin_password:
        raise ValueError("Brak poprawnych wartości ADMIN_LOGIN lub ADMIN_PASSWORD w pliku .env.")

    existing_admin = db.session.scalars(
        db.select(User).where(func.lower(User.email) == admin_login.lower())
    ).first()

    if existing_admin is not None:
        changed = False
        if not existing_admin.is_active:
            existing_admin.is_active = True
            changed = True
        if not existing_admin.check_password(admin_password):
            existing_admin.set_password(admin_password)
            changed = True
        if changed:
            db.session.commit()
        print(f"[OK] Konto administratora gotowe (user_id={existing_admin.user_id}, login='{existing_admin.email}').")
        return existing_admin

    admin_user = User(
        email=admin_login,
        first_name="Administrator",
        last_name="Kliniki",
        is_active=True,
        created_at=datetime.now(),
    )
    admin_user.set_password(admin_password)
    db.session.add(admin_user)
    db.session.commit()

    print(f"[OK] Utworzono konto administratora jako pierwszy rekord (user_id={admin_user.user_id}, login='{admin_user.email}').")
    return admin_user


# ==============================================================================
# 4. SŁOWNIK SPECJALIZACJI Z KONFIGURACJI KLINIKI I POBIERANIE Z BAZY
# ==============================================================================
def _get_clinic_specializations_catalog() -> dict[str, dict]:
    """Pobiera definicję oficjalnych specjalizacji z app/clinic_settings.py."""
    try:
        from app.clinic_settings import SPECIALIZATIONS_TABLE

        if isinstance(SPECIALIZATIONS_TABLE, dict) and SPECIALIZATIONS_TABLE:
            return SPECIALIZATIONS_TABLE
        if isinstance(SPECIALIZATIONS_TABLE, list) and SPECIALIZATIONS_TABLE:
            return {
                item["name"]: item
                for item in SPECIALIZATIONS_TABLE
                if isinstance(item, dict) and item.get("name")
            }
    except ImportError:
        pass

    return {
        "Fizjoterapia": {"price": Decimal("150.00"), "duration_minutes": 45, "description": "Rehabilitacja ruchowa i terapia manualna."},
        "Psychoterapia": {"price": Decimal("180.00"), "duration_minutes": 50, "description": "Indywidualne sesje psychoterapeutyczne."},
        "Dietetyka kliniczna": {"price": Decimal("140.00"), "duration_minutes": 40, "description": "Konsultacje żywieniowe i planowanie diety."},
        "Kardiologia": {"price": Decimal("220.00"), "duration_minutes": 30, "description": "Konsultacje kardiologiczne i diagnostyka serca."},
    }


def _get_spec_price_and_duration(spec_name: str, catalog: dict[str, dict]) -> tuple[Decimal, int]:
    try:
        from app.clinic_settings import get_specialization_config

        cfg = get_specialization_config(spec_name)
        return Decimal(str(cfg.get("price", "160.00"))), int(cfg.get("duration_minutes", DEFAULT_VISIT_DURATION_MINUTES))
    except Exception:
        cfg = catalog.get(spec_name, {})
        return (
            Decimal(str(cfg.get("price", "160.00"))),
            int(cfg.get("duration_minutes", DEFAULT_VISIT_DURATION_MINUTES)),
        )


def ensure_official_specializations() -> list[Specialization]:
    """
    Zasila tabelę specializations oficjalnym słownikiem kliniki (jeśli brakuje wpisów),
    a następnie zwraca rekordy pobrane bezpośrednio z tabeli specializations.
    """
    catalog = _get_clinic_specializations_catalog()
    existing_specs = list(
        db.session.scalars(
            db.select(Specialization).order_by(Specialization.specialization_id.asc())
        ).all()
    )
    by_lower_name = {s.name.strip().lower(): s for s in existing_specs}

    changed = False
    for spec_name, cfg in catalog.items():
        clean_name = str(spec_name).strip()
        if not clean_name:
            continue
        desc = cfg.get("description") if isinstance(cfg, dict) else None
        existing = by_lower_name.get(clean_name.lower())
        if existing is None:
            new_spec = Specialization(
                name=clean_name,
                description=desc,
                is_active=True,
                created_at=datetime.now(),
            )
            db.session.add(new_spec)
            changed = True
        elif not existing.is_active:
            existing.is_active = True
            changed = True

    if changed:
        db.session.commit()

    active_specs = list(
        db.session.scalars(
            db.select(Specialization)
            .where(Specialization.is_active.is_(True))
            .order_by(Specialization.specialization_id.asc())
        ).all()
    )
    print(f"[OK] Aktywne specjalizacje w tabeli 'specializations': {len(active_specs)}")
    for s in active_specs:
        print(f"     - specialization_id={s.specialization_id}: {s.name}")
    return active_specs


# ==============================================================================
# 5. TWORZENIE PRZYKŁADOWYCH UŻYTKOWNIKÓW, GRAFIKÓW (PN-PT 8-16) I WIZYT
# ==============================================================================
def _build_therapist_login(first_name: str, last_name: str) -> str:
    norm_first = re.sub(r"[^a-z0-9]", "", first_name.strip().translate(_POLISH_CHAR_MAP).lower())
    norm_last = re.sub(r"[^a-z0-9]", "", last_name.strip().translate(_POLISH_CHAR_MAP).lower())
    local_part = ".".join(p for p in (norm_first, norm_last) if p) or "terapeuta"
    return f"{local_part}@KlinikaMed.pl"


def _get_or_create_user(email: str, raw_password: str, first_name: str, last_name: str) -> User:
    existing = db.session.scalars(
        db.select(User).where(func.lower(User.email) == email.strip().lower())
    ).first()
    if existing is not None:
        return existing

    user = User(
        email=email.strip(),
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        is_active=True,
        created_at=datetime.now(),
    )
    user.set_password(raw_password)
    db.session.add(user)
    db.session.flush()
    return user


def seed_sample_data(specializations: list[Specialization]) -> None:
    """
    Dodaje przykładowe rekordy do wszystkich tabel:
    - 4 pacjentów z początkowym saldem w wallet_transactions,
    - 3 terapeutów z logowaniem (imie).(nazwisko)@KlinikaMed.pl i danymi kontaktowymi,
    - przypisania wyłącznie istniejących specjalizacji z tabeli specializations,
    - grafik pracy dla WSZYSTKICH przykładowych terapeutów:
      cały miesiąc utworzenia, Pon–Pt, godz. DEMO_SHIFT_START_HOUR–DEMO_SHIFT_END_HOUR (08:00–16:00),
    - przykładowe rezerwacje i płatności zgodne ze specjalizacjami danego terapeuty.
    """
    if not specializations:
        print("[UWAGA] Brak specjalizacji w bazie — pominięto dodawanie danych testowych.")
        return

    now = datetime.now().replace(microsecond=0)
    catalog = _get_clinic_specializations_catalog()

    # ------------------------------------------------------------------
    # A. Pacjenci
    # ------------------------------------------------------------------
    patient_specs = [
        ("pacjent1@example.com", "Pacjent123!", "Anna", "Kowalska", Decimal("1200.00"), "+48 501 100 101", date(1998, 4, 12)),
        ("pacjent2@example.com", "Pacjent123!", "Jan", "Nowak", Decimal("850.00"), "+48 501 100 102", date(1995, 8, 23)),
        ("pacjent3@example.com", "Pacjent123!", "Maria", "Wiśniewska", Decimal("1500.00"), "+48 501 100 103", date(2001, 1, 5)),
        ("pacjent4@example.com", "Pacjent123!", "Piotr", "Zieliński", Decimal("600.00"), "+48 501 100 104", date(1990, 11, 17)),
    ]

    patients: list[Patient] = []
    for email, password, first_name, last_name, init_balance, phone, birth_date in patient_specs:
        user = _get_or_create_user(email, password, first_name, last_name)
        patient = db.session.scalars(
            db.select(Patient).where(Patient.user_id == user.user_id)
        ).first()

        if patient is None:
            patient = Patient(
                user_id=user.user_id,
                balance=init_balance,
                phone_number=phone,
                birth_date=birth_date,
                is_active=True,
                created_at=now,
            )
            db.session.add(patient)
            db.session.flush()

            db.session.add(
                WalletTransaction(
                    patient_id=patient.patient_id,
                    therapist_id=None,
                    reservation_id=None,
                    payment_id=None,
                    transaction_type="INITIAL_BONUS",
                    amount=init_balance,
                    balance_before=Decimal("0.00"),
                    balance_after=init_balance,
                    description="Początkowe środki powitalne na koncie pacjenta",
                    created_at=now - timedelta(days=5),
                )
            )
        patients.append(patient)

    # ------------------------------------------------------------------
    # B. Terapeuci
    # ------------------------------------------------------------------
    therapist_specs = [
        ("Michał", "Wójcik", "Terapeuta123!", "PWZ-2026-1001", "+48 600 200 101", "m.wojcik.gabinet@gmail.com", Decimal("2500.00")),
        ("Katarzyna", "Kamińska", "Terapeuta123!", "PWZ-2026-1002", "+48 600 200 102", "k.kaminska.konsultacje@gmail.com", Decimal("3100.00")),
        ("Tomasz", "Lewandowski", "Terapeuta123!", "PWZ-2026-1003", "+48 600 200 103", "t.lewandowski.klinika@gmail.com", Decimal("1800.00")),
    ]

    therapists: list[Therapist] = []
    for first_name, last_name, password, license_no, phone, contact_mail, init_bal in therapist_specs:
        login_email = _build_therapist_login(first_name, last_name)
        user = _get_or_create_user(login_email, password, first_name, last_name)
        therapist = db.session.scalars(
            db.select(Therapist).where(Therapist.user_id == user.user_id)
        ).first()

        if therapist is None:
            therapist = Therapist(
                user_id=user.user_id,
                license_number=license_no,
                phone_number=phone,
                contact_email=contact_mail,
                balance=init_bal,
                is_active=True,
                created_at=now,
            )
            db.session.add(therapist)
            db.session.flush()

            db.session.add(
                WalletTransaction(
                    patient_id=None,
                    therapist_id=therapist.therapist_id,
                    reservation_id=None,
                    payment_id=None,
                    transaction_type="INITIAL_BONUS",
                    amount=init_bal,
                    balance_before=Decimal("0.00"),
                    balance_after=init_bal,
                    description="Początkowe środki na koncie terapeuty",
                    created_at=now - timedelta(days=5),
                )
            )
        therapists.append(therapist)

    # ------------------------------------------------------------------
    # C. Przypisanie wyłącznie istniejących specjalizacji z tabeli specializations
    # ------------------------------------------------------------------
    links_by_therapist_id: dict[int, list[TherapistSpecialization]] = {
        t.therapist_id: [] for t in therapists
    }

    for t_idx, therapist in enumerate(therapists):
        chosen_indices = [t_idx % len(specializations)]
        if len(specializations) > 1:
            chosen_indices.append((t_idx + 1) % len(specializations))

        for s_idx in chosen_indices:
            spec_row = specializations[s_idx]
            price, _ = _get_spec_price_and_duration(spec_row.name, catalog)

            link = db.session.scalars(
                db.select(TherapistSpecialization).where(
                    TherapistSpecialization.therapist_id == therapist.therapist_id,
                    TherapistSpecialization.specialization_id == spec_row.specialization_id,
                )
            ).first()

            if link is None:
                link = TherapistSpecialization(
                    therapist_id=therapist.therapist_id,
                    specialization_id=spec_row.specialization_id,
                    price=price,
                    is_active=True,
                    created_at=now,
                )
                db.session.add(link)
                db.session.flush()

            links_by_therapist_id[therapist.therapist_id].append(link)

    # ------------------------------------------------------------------
    # D. Grafik pracy wszystkich przykładowych terapeutów:
    #    Miesiąc utworzenia (now.year, now.month), Pon–Pt, 08:00–16:00
    # ------------------------------------------------------------------
    holiday_dates = set(
        db.session.scalars(
            db.select(DayOff.off_date).where(
                DayOff.is_active.is_(True),
                DayOff.therapist_id.is_(None),
            )
        ).all()
    )

    _, days_in_creation_month = calendar.monthrange(now.year, now.month)
    creation_month_workdays: list[date] = [
        date(now.year, now.month, day_num)
        for day_num in range(1, days_in_creation_month + 1)
        if date(now.year, now.month, day_num).weekday() < 5
        and date(now.year, now.month, day_num) not in holiday_dates
    ]

    schedules_by_therapist_id: dict[int, list[Schedule]] = {}
    for therapist in therapists:
        existing_schedules = list(
            db.session.scalars(
                db.select(Schedule)
                .where(
                    Schedule.therapist_id == therapist.therapist_id,
                    Schedule.is_active.is_(True),
                )
                .order_by(Schedule.start_at.asc())
            ).all()
        )
        if existing_schedules:
            schedules_by_therapist_id[therapist.therapist_id] = existing_schedules
            continue

        created_blocks: list[Schedule] = []
        for work_date in creation_month_workdays:
            shift_start = datetime.combine(work_date, time(DEMO_SHIFT_START_HOUR, 0))
            shift_end = datetime.combine(work_date, time(DEMO_SHIFT_END_HOUR, 0))
            schedule = Schedule(
                therapist_id=therapist.therapist_id,
                start_at=shift_start,
                end_at=shift_end,
                is_active=True,
                created_at=now,
            )
            db.session.add(schedule)
            created_blocks.append(schedule)

        db.session.flush()
        schedules_by_therapist_id[therapist.therapist_id] = created_blocks

    print(
        f"[OK] Ustawiono grafik Pon–Pt {DEMO_SHIFT_START_HOUR:02d}:00–{DEMO_SHIFT_END_HOUR:02d}:00 "
        f"w miesiącu {now.month:02d}.{now.year} dla wszystkich {len(therapists)} terapeutów "
        f"({len(creation_month_workdays)} dni roboczych na terapeutę)."
    )

    # ------------------------------------------------------------------
    # E. Przykładowe rezerwacje i płatności (zgodne ze specjalizacją terapeuty)
    # ------------------------------------------------------------------
    existing_reservations_count = int(
        db.session.scalar(db.select(func.count(Reservation.reservation_id))) or 0
    )
    if existing_reservations_count > 0:
        print("[INFO] Rezerwacje już istnieją w bazie — pominięto dodawanie duplikatów.")
        return

    # (pacjent_idx, terapeuta_idx, nr_specjalizacji_terapeuty, przeszla?, godzina_wizyty, status_wizyty, metoda, status_platnosci)
    demo_bookings: list[tuple[int, int, int, bool, int, str, str, str]] = [
        (0, 0, 0, True, 9, "CONFIRMED", "CARD", "PAID"),
        (1, 1, 0, True, 10, "CONFIRMED", "ON_SITE", "PAID_ON_SITE"),
        (2, 2, 0, False, 10, "CONFIRMED", "BLIK", "PAID"),
        (3, 0, 1, False, 11, "CONFIRMED", "ON_SITE", "PAY_ON_SITE"),
        (0, 1, 1, False, 12, "PENDING", "BLIK", "PENDING"),
        (1, 2, 1, False, 14, "CANCELLED", "CARD", "REFUNDED"),
    ]

    used_schedule_ids: set[int] = set()

    for p_idx, t_idx, link_pos, prefer_past, start_hour, res_status, pay_method, pay_status in demo_bookings:
        patient = patients[p_idx]
        therapist = therapists[t_idx]
        therapist_links = links_by_therapist_id.get(therapist.therapist_id, [])
        if not therapist_links:
            continue

        chosen_link = therapist_links[link_pos % len(therapist_links)]
        visit_price, duration_min = _get_spec_price_and_duration(
            chosen_link.specialization.name, catalog
        )

        therapist_blocks = schedules_by_therapist_id.get(therapist.therapist_id, [])
        if prefer_past:
            candidates = [
                s for s in therapist_blocks
                if s.end_at < now and s.schedule_id not in used_schedule_ids
            ]
        else:
            candidates = [
                s for s in therapist_blocks
                if s.start_at > now + timedelta(hours=26) and s.schedule_id not in used_schedule_ids
            ]

        # Awaryjnie (np. 1. dnia miesiąca, gdy nie ma jeszcze dni przeszłych) bierzemy dowolny wolny dzień z miesiąca
        if not candidates:
            candidates = [
                s for s in therapist_blocks
                if s.schedule_id not in used_schedule_ids
            ]
        if not candidates:
            continue

        chosen_schedule = candidates[0]
        used_schedule_ids.add(chosen_schedule.schedule_id)

        # Godzina wizyty wewnątrz bloku 08:00–16:00
        effective_status = res_status
        effective_pay_status = pay_status
        if prefer_past and chosen_schedule.end_at >= now:
            effective_status = "CONFIRMED"
            effective_pay_status = "PAID"

        visit_start = datetime.combine(chosen_schedule.start_at.date(), time(start_hour, 0))
        visit_end = visit_start + timedelta(minutes=duration_min)
        is_cancelled = effective_status == "CANCELLED"

        reservation = Reservation(
            patient_id=patient.patient_id,
            schedule_id=chosen_schedule.schedule_id,
            therapist_specialization_id=chosen_link.therapist_specialization_id,
            start_at=visit_start,
            end_at=visit_end,
            status=effective_status,
            price_at_booking=visit_price,
            hold_expires_at=(now + timedelta(minutes=15) if effective_status == "PENDING" else None),
            cancellation_reason=("Wizyta odwołana przez pacjenta (>24h przed terminem)." if is_cancelled else None),
            cancelled_at=(now if is_cancelled else None),
            is_active=(not is_cancelled),
            created_at=now,
        )
        db.session.add(reservation)
        db.session.flush()

        payment = Payment(
            reservation_id=reservation.reservation_id,
            patient_id=patient.patient_id,
            amount=visit_price,
            method=pay_method,
            verification_code=(
                ("123456" if pay_method == "CARD" else "1234")
                if pay_method != "ON_SITE"
                else None
            ),
            is_code_used=(effective_pay_status in {"PAID", "REFUNDED"}),
            status=effective_pay_status,
            paid_at=(now if effective_pay_status in {"PAID", "PAID_ON_SITE", "REFUNDED"} else None),
            refunded_at=(now if effective_pay_status == "REFUNDED" else None),
            is_active=(not is_cancelled),
            created_at=now,
        )
        db.session.add(payment)
        db.session.flush()

        # Księgowanie operacji w wirtualnych portfelach
        if effective_pay_status == "PAID":
            pat_before = Decimal(patient.balance)
            patient.balance = pat_before - visit_price
            th_before = Decimal(therapist.balance)
            therapist.balance = th_before + visit_price

            db.session.add(
                WalletTransaction(
                    patient_id=patient.patient_id,
                    therapist_id=None,
                    reservation_id=reservation.reservation_id,
                    payment_id=payment.payment_id,
                    transaction_type="PAYMENT",
                    amount=-visit_price,
                    balance_before=pat_before,
                    balance_after=patient.balance,
                    description=f"Opłata ({pay_method}) za wizytę: {chosen_link.specialization.name}",
                    created_at=now,
                )
            )
            db.session.add(
                WalletTransaction(
                    patient_id=None,
                    therapist_id=therapist.therapist_id,
                    reservation_id=reservation.reservation_id,
                    payment_id=payment.payment_id,
                    transaction_type="THERAPIST_INCOME",
                    amount=visit_price,
                    balance_before=th_before,
                    balance_after=therapist.balance,
                    description=f"Wpływ ({pay_method}) za wizytę pacjenta {patient.user.full_name}",
                    created_at=now,
                )
            )
        elif effective_pay_status == "PAID_ON_SITE":
            th_before = Decimal(therapist.balance)
            therapist.balance = th_before + visit_price
            db.session.add(
                WalletTransaction(
                    patient_id=None,
                    therapist_id=therapist.therapist_id,
                    reservation_id=reservation.reservation_id,
                    payment_id=payment.payment_id,
                    transaction_type="THERAPIST_INCOME",
                    amount=visit_price,
                    balance_before=th_before,
                    balance_after=therapist.balance,
                    description=f"Rozliczenie płatności na miejscu od pacjenta {patient.user.full_name}",
                    created_at=now,
                )
            )
        elif effective_pay_status == "REFUNDED":
            pat_bal = Decimal(patient.balance)
            th_bal = Decimal(therapist.balance)
            db.session.add(
                WalletTransaction(
                    patient_id=patient.patient_id,
                    therapist_id=None,
                    reservation_id=reservation.reservation_id,
                    payment_id=payment.payment_id,
                    transaction_type="PAYMENT",
                    amount=-visit_price,
                    balance_before=pat_bal,
                    balance_after=pat_bal - visit_price,
                    description=f"Opłata ({pay_method}) za wizytę: {chosen_link.specialization.name}",
                    created_at=now - timedelta(hours=2),
                )
            )
            db.session.add(
                WalletTransaction(
                    patient_id=patient.patient_id,
                    therapist_id=None,
                    reservation_id=reservation.reservation_id,
                    payment_id=payment.payment_id,
                    transaction_type="REFUND",
                    amount=visit_price,
                    balance_before=pat_bal - visit_price,
                    balance_after=pat_bal,
                    description=f"Zwrot środków za odwołaną wizytę: {chosen_link.specialization.name}",
                    created_at=now,
                )
            )
            db.session.add(
                WalletTransaction(
                    patient_id=None,
                    therapist_id=therapist.therapist_id,
                    reservation_id=reservation.reservation_id,
                    payment_id=payment.payment_id,
                    transaction_type="THERAPIST_INCOME",
                    amount=visit_price,
                    balance_before=th_bal,
                    balance_after=th_bal + visit_price,
                    description=f"Wpływ ({pay_method}) za wizytę pacjenta {patient.user.full_name}",
                    created_at=now - timedelta(hours=2),
                )
            )
            db.session.add(
                WalletTransaction(
                    patient_id=None,
                    therapist_id=therapist.therapist_id,
                    reservation_id=reservation.reservation_id,
                    payment_id=payment.payment_id,
                    transaction_type="THERAPIST_REFUND_DEDUCTION",
                    amount=-visit_price,
                    balance_before=th_bal + visit_price,
                    balance_after=th_bal,
                    description=f"Korekta ze względu na zwrot dla pacjenta {patient.user.full_name}",
                    created_at=now,
                )
            )

    print("[OK] Dodano przykładowych pacjentów, terapeutów, grafiki oraz rezerwacje.")


# ==============================================================================
# 6. TRYBY GŁÓWNE: INIT ORAZ CLEAR
# ==============================================================================
def run_init(only_admin: bool = False) -> None:
    """Tworzy strukturę bazy, administratora jako pierwszy rekord, słowniki oraz dane testowe."""
    try:
        # 1. Najpierw tworzymy bazę i wszystkie tabele zarejestrowane w ORM.
        ensure_database_schema()

        # 2. Administrator jako pierwszy rekord w tabeli users
        admin_user = ensure_admin_account()

        # 3. Słownik oficjalnych specjalizacji i kalendarz świąt
        specializations = ensure_official_specializations()
        try:
            from app.web.services.holiday_service import sync_polish_holidays_to_db

            sync_polish_holidays_to_db()
            print("[OK] Zsynchronizowano święta państwowe w tabeli 'days_off'.")
        except ImportError:
            pass

        # 3b. Widok analityczny oraz procedura składowana SQL
        from app.database.sql_objects import create_sql_views_and_procedures

        create_sql_views_and_procedures()
        print("[OK] Utworzono widok 'v_therapist_revenue_summary' oraz procedurę 'expire_unpaid_reservations'.")

        # 4. Dane przykładowe (jeśli nie wybrano --only-admin)
        if not only_admin:
            seed_sample_data(specializations)
            db.session.commit()

        print("\n=== INICJALIZACJA ZAKOŃCZONA POMYŚLNIE ===")
        print(f"Administrator : {admin_user.email} (hasło z pliku .env: ADMIN_PASSWORD)")
        if not only_admin:
            print("Pacjenci demo : pacjent1@example.com .. pacjent4@example.com (hasło: Pacjent123!)")
            print("Terapeuci demo: michal.wojcik@KlinikaMed.pl, katarzyna.kaminska@KlinikaMed.pl, tomasz.lewandowski@KlinikaMed.pl (hasło: Terapeuta123!)")

        print_table_counts("STAN BAZY PO INIT")
    except Exception:
        db.session.rollback()
        print("[BŁĄD] Wycofano transakcję podczas INIT.")
        raise


def run_clear() -> None:
    """
    Usuwa rekordy ze wszystkich tabel zarejestrowanych w SQLAlchemy Metadata.
    Tabele są czyszczone w odwrotnej kolejności zależności kluczy obcych.
    Struktura tabel pozostaje bez zmian, a liczniki AUTO_INCREMENT są resetowane.
    """
    db.session.remove()

    inspector = inspect(db.engine)
    existing_tables = {name.lower() for name in inspector.get_table_names()}

    # sorted_tables zwraca tabele od nadrzędnych do podrzędnych.
    # Odwrócenie kolejności pozwala najpierw usunąć rekordy zależne.
    tables_in_delete_order = list(reversed(db.metadata.sorted_tables))
    cleared_tables: list[str] = []

    try:
        print("\n--- CZYSZCZENIE BAZY DANYCH ---")

        for table in tables_in_delete_order:
            table_name = table.name

            if table_name.lower() not in existing_tables:
                print(f"  {table_name:<26} : pominięto (tabela nie istnieje)")
                continue

            result = db.session.execute(table.delete())
            deleted_count = result.rowcount if result.rowcount is not None else 0
            cleared_tables.append(table_name)
            print(f"  {table_name:<26} : usunięto {deleted_count} rekordów")

        db.session.commit()
        db.session.remove()

        # Reset liczników wykonujemy dopiero po zatwierdzeniu DELETE.
        if db.engine.dialect.name == "mysql":
            with db.engine.begin() as conn:
                for table_name in cleared_tables:
                    conn.execute(
                        text(f"ALTER TABLE `{table_name}` AUTO_INCREMENT = 1")
                    )

        print("\n[OK] Czyszczenie bazy zakończone.")
        print("[OK] Struktura tabel została zachowana.")
        if db.engine.dialect.name == "mysql":
            print("[OK] Liczniki AUTO_INCREMENT zostały zresetowane.")

        print_table_counts("STAN BAZY PO CZYSZCZENIU")

    except Exception as exc:
        db.session.rollback()
        print(f"\n[BŁĄD] Czyszczenie bazy nie powiodło się: {exc}")
        raise


def main() -> None:
    args = parse_args()

    print("\n==============================================")
    print("       NARZĘDZIE BAZY DANYCH KLINIKI")
    print("==============================================")

    app = create_app(initialize_db_on_startup=False)
    with app.app_context():
        print_connection_banner()

        if args.do_clear:
            print("\n[INFO] Wybrano tryb czyszczenia bazy danych.")

            if not args.yes:
                answer = input(
                    "\nUWAGA! Ta operacja usunie WSZYSTKIE rekordy z tabel. "
                    "Struktura tabel pozostanie bez zmian.\n"
                    "Aby kontynuować, wpisz TAK: "
                ).strip().upper()

                if answer not in {"TAK", "T", "YES", "Y"}:
                    print("[ANULOWANO] Baza danych nie została zmieniona.")
                    return

            run_clear()

        if args.do_init:
            if args.do_clear:
                print("\n[INFO] Rozpoczynam ponowną inicjalizację po wyczyszczeniu bazy.")
            else:
                print("\n[INFO] Rozpoczynam inicjalizację bazy danych.")

            run_init(only_admin=args.only_admin)

        print("\n==============================================")
        print("[GOTOWE] Wszystkie wybrane operacje zakończyły się.")
        print("==============================================")


if __name__ == "__main__":
    main()