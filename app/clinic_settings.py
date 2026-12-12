from decimal import Decimal

# ==============================================================================
# TABELA 1: OGÓLNE PARAMETRY CZASOWE KLINIKI, KALENDARZA I GRAFIKÓW
# ==============================================================================
CLINIC_SCHEDULE_TABLE = {
    "work_day_start_hour": 6,               # Najwcześniejsza godzina rozpoczęcia pracy (6 = 06:00)
    "work_day_end_hour": 22,                # Najpóźniejsza godzina zakończenia pracy (22 = 22:00)
    "default_shift_start_hour": 6,          # Domyślna godzina startu w formularzu grafiku (06:00)
    "default_shift_end_hour": 14,           # Domyślna godzina końca w formularzu grafiku (14:00)
    "calendar_months_back": 4,              # Ile miesięcy wstecz widzi administrator/terapeuta
    "calendar_months_forward": 4,           # Ile miesięcy do przodu widzi administrator/terapeuta
    "patient_calendar_months_forward": 4,   # Ile miesięcy do przodu widzi pacjent (wstecz = 0)
    "upcoming_visits_days": 7,              # Liczba dni do przodu w widoku wizyt terapeuty
    "default_duration_minutes": 30,         # Domyślny czas trwania wizyty (w minutach)
    "default_visit_price": Decimal("150.00"),  # Domyślna cena wizyty (PLN)
    "reservation_hold_minutes": 15,         # Czas tymczasowej blokady terminu (w minutach)
}


# ==============================================================================
# TABELA 2: SPECJALIZJE, CZASY TRWANIA WIZYT ORAZ CENY
# ==============================================================================
SPECIALIZATIONS_TABLE = [
    {
        "name": "Fizjoterapia",
        "duration_minutes": 30,
        "price": Decimal("150.00"),
        "description": "Rehabilitacja ruchowa, terapia manualna oraz leczenie urazów narządu ruchu.",
    },
    {
        "name": "Psychoterapia",
        "duration_minutes": 30,
        "price": Decimal("180.00"),
        "description": "Indywidualne konsultacje psychologiczne i terapia poznawczo-behawioralna.",
    },
    {
        "name": "Dietetyka kliniczna",
        "duration_minutes": 30,
        "price": Decimal("140.00"),
        "description": "Indywidualne plany żywieniowe i wsparcie metaboliczne.",
    },
    {
        "name": "Kardiologia",
        "duration_minutes": 30,
        "price": Decimal("220.00"),
        "description": "Diagnostyka i leczenie chorób układu krążenia oraz profilaktyka kardiologiczna.",
    },
]


# ==============================================================================
# TABELA 3: PROGI KOLORYSTYCZNE KALENDARZA TERAPEUTY (PANEL ADMINA)
# ==============================================================================
CALENDAR_STATUS_TABLE = {
    "green_max_visits": 0,    # 0 wizyt w dniu roboczym -> kolor ZIELONY
    "blue_max_visits": 2,     # 1–2 wizyty w dniu roboczym -> kolor NIEBIESKI
}


# ==============================================================================
# TABELA 4: PROGI KOLORYSTYCZNE KALENDARZA PACJENTA (PANEL PACJENTA)
# ==============================================================================
PATIENT_CALENDAR_STATUS_TABLE = {
    "purple_max_free_hours": 3.0,  # Do 3 wolnych godzin włącznie -> kolor FIOLETOWY, powyżej -> ZIELONY
}


# ==============================================================================
# TABELA 5: WYMIARY KALENDARZA PACJENTA (ŁATWE SKALOWANIE ROZMIARU)
# ==============================================================================
CALENDAR_UI_TABLE = {
    "patient_calendar_max_width_px": 1240,
    "patient_cell_min_height_px": 115,
    "patient_day_number_font_rem": 1.2,
    "patient_status_font_rem": 0.82,
}


# ==============================================================================
# TABELA 6: PARAMETRY SYMULOWANEGO PORTFELA I PŁATNOŚCI PACJENTA
# ==============================================================================
PAYMENT_SIMULATION_TABLE = {
    "initial_balance_min": 400,          # Minimalne losowe saldo początkowe pacjenta (PLN)
    "initial_balance_max": 10000,        # Maksymalne losowe saldo początkowe pacjenta (PLN)
    "blik_code_length": 4,               # Liczba cyfr kodu BLIK
    "card_code_length": 6,               # Liczba cyfr kodu autoryzacji karty
    "processing_delay_ms": 2000,         # Czas symulacji przetwarzania płatności (w ms)
}


def get_specialization_config(specialization_name: str) -> dict:
    """Zwraca parametry (czas trwania i cenę) dla podanej nazwy specjalizacji."""
    normalized = specialization_name.strip().lower()
    for item in SPECIALIZATIONS_TABLE:
        if item["name"].strip().lower() == normalized:
            return item
    return {
        "name": specialization_name,
        "duration_minutes": CLINIC_SCHEDULE_TABLE["default_duration_minutes"],
        "price": CLINIC_SCHEDULE_TABLE["default_visit_price"],
        "description": "",
    }
# ==============================================================================
# TABELA 7: PARAMETRY PAGINACJI TABEL W APLIKACJI
# ==============================================================================
PAGINATION_TABLE = {
    "default_per_page": 15,  # Domyślna liczba rekordów na stronę we wszystkich tabelach
}