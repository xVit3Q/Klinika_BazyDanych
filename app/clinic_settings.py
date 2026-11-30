from decimal import Decimal

# ==============================================================================
# TABELA 1: OGÓLNE PARAMETRY CZASOWE KLINIKI, KALENDARZA I GRAFIKÓW
# Zmień dowolną wartość tutaj, aby dostosować działanie kalendarza i rezerwacji.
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
    "reservation_hold_minutes": 15,         # Czas tymczasowej blokady terminu przed płatnością
}


# ==============================================================================
# TABELA 2: SPECJALIZJE, CZASY TRWANIA WIZYT ORAZ CENY
# - Zmiana "duration_minutes" od razu przesuwa wolne okna godzinowe dla tej specjalizacji.
# - Wizyty, które nie mieszczą się przed końcem pracy terapeuty, są automatycznie odrzucane.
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
    "green_max_visits": 0,    # 0 wizyt w dniu roboczym -> kolor ZIELONY (brak wizyt)
    "blue_max_visits": 2,     # 1–2 wizyty w dniu roboczym -> kolor NIEBIESKI
    # Gdy brak wolnych okienek w dniu roboczym -> kolor CZERWONY (w pełni zabookowany)
}


# ==============================================================================
# TABELA 4: PROGI KOLORYSTYCZNE KALENDARZA PACJENTA (PANEL PACJENTA)
# ==============================================================================
PATIENT_CALENDAR_STATUS_TABLE = {
    "purple_max_free_hours": 3.0,  # Do 3 wolnych godzin włącznie -> kolor FIOLETOWY, powyżej -> ZIELONY
}


# ==============================================================================
# TABELA 5: WYMIARY KALENDARZA PACJENTA (ŁATWE SKALOWANIE ROZMIARU)
# Zmień poniższe liczby, aby powiększyć lub pomniejszyć kalendarz rezerwacji pacjenta.
# ==============================================================================
CALENDAR_UI_TABLE = {
    "patient_calendar_max_width_px": 1240,  # Szerokość kontenera kalendarza w px (reszta strony ma 980 px)
    "patient_cell_min_height_px": 115,      # Wysokość pojedynczej kratki dnia w px (wcześniej 82 px)
    "patient_day_number_font_rem": 1.2,     # Wielkość cyfry dnia (w rem)
    "patient_status_font_rem": 0.82,        # Wielkość opisu statusu w kratce dnia (w rem)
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