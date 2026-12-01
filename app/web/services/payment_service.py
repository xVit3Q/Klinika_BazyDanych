import secrets
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.clinic_settings import PAYMENT_SIMULATION_TABLE
from app.database import db
from app.database.models import (
    Patient,
    Payment,
    Reservation,
    WalletTransaction,
)
from app.web.services.schedule_service import POLISH_WEEKDAYS


# ==============================================================================
# 1. INICJALIZACJA WIRTUALNEGO PORTFELA PACJENTA (400 – 10 000 PLN)
# ==============================================================================
def generate_random_initial_balance() -> Decimal:
    """
    Losuje początkowe saldo nowego pacjenta w zakresie zdefiniowanym
    w PAYMENT_SIMULATION_TABLE (domyślnie 400.00 – 10000.00 PLN).
    """
    min_val = int(PAYMENT_SIMULATION_TABLE["initial_balance_min"])
    max_val = int(PAYMENT_SIMULATION_TABLE["initial_balance_max"])
    random_amount = min_val + secrets.randbelow(max_val - min_val + 1)
    return Decimal(f"{random_amount}.00")


def initialize_patient_wallet(patient: Patient, commit: bool = False) -> Decimal:
    """
    Nadaje pacjentowi losowe saldo powitalne i zapisuje pierwszą operację
    INITIAL_BONUS w księdze transakcji (wallet_transactions).
    """
    existing_bonus = db.session.scalars(
        db.select(WalletTransaction).where(
            WalletTransaction.patient_id == patient.patient_id,
            WalletTransaction.transaction_type == "INITIAL_BONUS",
        )
    ).first()

    if existing_bonus is not None:
        return Decimal(patient.balance or Decimal("0.00"))

    initial_amount = generate_random_initial_balance()
    patient.balance = initial_amount

    db.session.add(
        WalletTransaction(
            patient_id=patient.patient_id,
            reservation_id=None,
            payment_id=None,
            transaction_type="INITIAL_BONUS",
            amount=initial_amount,
            balance_before=Decimal("0.00"),
            balance_after=initial_amount,
            description="Początkowe środki powitalne na koncie pacjenta",
            created_at=datetime.now(),
        )
    )

    if commit:
        db.session.commit()
    return initial_amount


def ensure_patient_wallet_ready(patient_id: int) -> Patient | None:
    """
    Sprawdza, czy profil pacjenta ma już zainicjalizowany portfel.
    Przydatne dla kont założonych w bazie przed wdrożeniem modułu płatności.
    """
    patient = db.session.scalars(
        db.select(Patient)
        .where(Patient.patient_id == patient_id)
        .with_for_update()
    ).first()

    if patient is None:
        return None

    has_any_tx = db.session.scalars(
        db.select(WalletTransaction.transaction_id).where(
            WalletTransaction.patient_id == patient.patient_id
        )
    ).first()

    if has_any_tx is None and (patient.balance is None or Decimal(patient.balance) == Decimal("0.00")):
        initialize_patient_wallet(patient, commit=True)

    return patient


# ==============================================================================
# 2. GENEROWANIE JEDNORAZOWYCH KODÓW AUTORYZACJI (BLIK 4 CYFRY / KARTA 6 CYFR)
# ==============================================================================
def _generate_numeric_code(length: int) -> str:
    """Generuje losowy ciąg cyfr 0–9 o wskazanej długości."""
    return "".join(str(secrets.randbelow(10)) for _ in range(length))


def create_payment_verification_code(
    patient_id: int,
    reservation_id: int,
    method: str,
) -> tuple[bool, dict[str, Any]]:
    """
    Tworzy po stronie backendu nowy, jednorazowy kod weryfikacyjny dla BLIK lub KARTY:
    - Weryfikuje, czy rezerwacja należy do pacjenta i czy 15-minutowa blokada nie wygasła.
    - Unieważnia wcześniejsze nieużyte kody dla tej samej rezerwacji.
    - Zwraca kod do wyświetlenia w oknie popup symulującym bank/SMS.
    """
    normalized_method = method.strip().upper()
    if normalized_method not in {"BLIK", "CARD"}:
        return False, {"message": "Nieobsługiwana metoda płatności elektronicznej."}

    now = datetime.now()

    # Blokujemy wiersz rezerwacji na czas generowania kodu
    reservation = db.session.scalars(
        db.select(Reservation)
        .where(Reservation.reservation_id == reservation_id)
        .with_for_update()
    ).first()

    if reservation is None or reservation.patient_id != patient_id:
        return False, {"message": "Nie znaleziono rezerwacji przypisanej do Twojego konta."}

    if reservation.status != "PENDING" or not reservation.is_active:
        return False, {"message": "Ta rezerwacja nie oczekuje już na płatność."}

    # Kontrola czasu 15-minutowej blokady po stronie serwera
    if reservation.hold_expires_at is None or reservation.hold_expires_at <= now:
        reservation.status = "CANCELLED"
        reservation.is_active = False
        reservation.cancelled_at = now
        reservation.cancellation_reason = "Czas 15 minut na opłacenie rezerwacji upłynął."
        db.session.commit()
        return False, {
            "expired": True,
            "message": "Czas 15 minut na opłacenie rezerwacji upłynął. Termin został zwolniony.",
        }

    # Unieważniamy wcześniejsze nieużyte próby płatności dla tej rezerwacji
    old_pending_payments = db.session.scalars(
        db.select(Payment).where(
            Payment.reservation_id == reservation.reservation_id,
            Payment.status == "PENDING",
        )
    ).all()
    for old_p in old_pending_payments:
        old_p.status = "CANCELLED"
        old_p.is_code_used = True
        old_p.is_active = False

    code_length = (
        int(PAYMENT_SIMULATION_TABLE["blik_code_length"])
        if normalized_method == "BLIK"
        else int(PAYMENT_SIMULATION_TABLE["card_code_length"])
    )
    generated_code = _generate_numeric_code(code_length)

    payment = Payment(
        reservation_id=reservation.reservation_id,
        patient_id=patient_id,
        amount=Decimal(reservation.price_at_booking),
        method=normalized_method,
        verification_code=generated_code,
        is_code_used=False,
        status="PENDING",
        is_active=True,
        created_at=now,
    )
    db.session.add(payment)
    db.session.commit()

    return True, {
        "payment_id": payment.payment_id,
        "method": normalized_method,
        "code": generated_code,
        "code_length": code_length,
        "hold_expires_at": reservation.hold_expires_at.strftime("%H:%M:%S"),
    }


# ==============================================================================
# 3. WALIDACJA KODU, SPRAWDZENIE SALDA I POTWIERDZENIE REZERWACJI
# ==============================================================================
def _build_booking_success_summary(
    reservation: Reservation,
    amount_charged: Decimal,
    current_balance: Decimal,
    payment_method_label: str,
) -> dict[str, Any]:
    """Przygotowuje dane wyświetlane w popupie po udanym opłaceniu/potwierdzeniu wizyty."""
    day_obj = reservation.start_at.date()
    weekday_name = POLISH_WEEKDAYS[day_obj.weekday()]
    therapist_name = reservation.therapist_specialization.therapist.user.full_name
    spec_name = reservation.therapist_specialization.specialization.name

    return {
        "headline": (
            f"Pomyślnie zarezerwowano wizytę u {therapist_name} "
            f"w ramach specjalizacji {spec_name}"
        ),
        "therapist_name": therapist_name,
        "specialization_name": spec_name,
        "date_str": day_obj.strftime("%d.%m.%Y"),
        "weekday": weekday_name,
        "start_time": reservation.start_at.strftime("%H:%M"),
        "end_time": reservation.end_at.strftime("%H:%M"),
        "time_range": f"{reservation.start_at.strftime('%H:%M')} – {reservation.end_at.strftime('%H:%M')}",
        "amount_charged": f"{amount_charged:.2f}",
        "visit_price": f"{Decimal(reservation.price_at_booking):.2f}",
        "current_balance": f"{current_balance:.2f}",
        "payment_method_label": payment_method_label,
    }


def process_reservation_payment(
    patient_id: int,
    reservation_id: int,
    method: str,
    payment_id: int | None = None,
    submitted_code: str = "",
) -> tuple[bool, dict[str, Any]]:
    """
    Atomowo finalizuje płatność (BLIK, CARD lub ON_SITE) wewnątrz transakcji MySQL:
    1. Blokuje wiersz rezerwacji (FOR UPDATE) i sprawdza 15-minutowy limit czasu.
    2. Blokuje wiersz portfela pacjenta (FOR UPDATE), aby uniknąć podwójnego obciążenia.
    3. Dla ON_SITE: potwierdza wizytę bez pobierania środków z salda.
    4. Dla BLIK/CARD: zużywa jednorazowy kod, weryfikuje cyfry i saldo >= cena wizyty.
       W razie błędu oznacza płatność jako FAILED, ale utrzymuje rezerwację PENDING
       do końca 15-minutowego okna.
    """
    normalized_method = method.strip().upper()
    if normalized_method not in {"BLIK", "CARD", "ON_SITE"}:
        return False, {"message": "Wybrano nieprawidłową metodę płatności."}

    now = datetime.now()

    # Krok 1: Blokada wiersza rezerwacji w MySQL
    reservation = db.session.scalars(
        db.select(Reservation)
        .where(Reservation.reservation_id == reservation_id)
        .with_for_update()
    ).first()

    if reservation is None or reservation.patient_id != patient_id:
        return False, {"message": "Nie znaleziono wskazanej rezerwacji."}

    if reservation.status == "CONFIRMED":
        return False, {"message": "Ta rezerwacja została już wcześniej potwierdzona."}

    if reservation.status != "PENDING" or not reservation.is_active:
        reason = reservation.cancellation_reason or "Rezerwacja została anulowana."
        return False, {"expired": True, "message": reason}

    # Krok 2: Weryfikacja, czy nie minęło 15 minut od rozpoczęcia rezerwacji
    if reservation.hold_expires_at is None or reservation.hold_expires_at <= now:
        reservation.status = "CANCELLED"
        reservation.is_active = False
        reservation.cancelled_at = now
        reservation.cancellation_reason = "Czas 15 minut na opłacenie rezerwacji upłynął."
        for p in reservation.payments:
            if p.status == "PENDING":
                p.status = "CANCELLED"
                p.is_code_used = True
                p.is_active = False
        db.session.commit()
        return False, {
            "expired": True,
            "message": "Czas 15 minut na opłacenie rezerwacji upłynął. Termin został zwolniony.",
        }

    # Krok 3: Blokada wiersza portfela pacjenta w MySQL
    patient = db.session.scalars(
        db.select(Patient)
        .where(Patient.patient_id == patient_id)
        .with_for_update()
    ).first()

    if patient is None:
        return False, {"message": "Nie znaleziono profilu pacjenta."}

    visit_price = Decimal(reservation.price_at_booking)
    current_balance = Decimal(patient.balance)

    # --------------------------------------------------------------------------
    # WARIANT A: PŁATNOŚĆ NA MIEJSCU (bez potrącania środków z salda online)
    # --------------------------------------------------------------------------
    if normalized_method == "ON_SITE":
        for p in reservation.payments:
            if p.status == "PENDING":
                p.status = "CANCELLED"
                p.is_code_used = True
                p.is_active = False

        on_site_payment = Payment(
            reservation_id=reservation.reservation_id,
            patient_id=patient_id,
            amount=visit_price,
            method="ON_SITE",
            verification_code=None,
            is_code_used=True,
            status="PAY_ON_SITE",
            is_active=True,
            created_at=now,
        )
        db.session.add(on_site_payment)

        reservation.status = "CONFIRMED"
        reservation.hold_expires_at = None

        summary = _build_booking_success_summary(
            reservation=reservation,
            amount_charged=Decimal("0.00"),
            current_balance=current_balance,
            payment_method_label="Płatność na miejscu w klinice",
        )
        db.session.commit()
        return True, {"summary": summary}

    # --------------------------------------------------------------------------
    # WARIANT B: PŁATNOŚĆ ELEKTRONICZNA (BLIK lub KARTA)
    # --------------------------------------------------------------------------
    if not payment_id:
        return False, {"message": "Najpierw wygeneruj kod autoryzacji dla wybranej metody."}

    payment = db.session.scalars(
        db.select(Payment)
        .where(
            Payment.payment_id == payment_id,
            Payment.reservation_id == reservation.reservation_id,
            Payment.patient_id == patient_id,
        )
        .with_for_update()
    ).first()

    if payment is None or payment.method != normalized_method:
        return False, {"message": "Sesja kodu płatności wygasła. Wygeneruj nowy kod."}

    if payment.is_code_used or payment.status != "PENDING":
        return False, {"message": "Ten kod płatności został już wykorzystany. Wygeneruj nowy kod."}

    # Zużywamy kod już przy pierwszej próbie walidacji (kod jednorazowy)
    payment.is_code_used = True

    clean_code = submitted_code.strip()
    expected_code = payment.verification_code or ""

    if not clean_code or not secrets.compare_digest(clean_code, expected_code):
        payment.status = "FAILED"
        payment.is_active = False
        db.session.commit()
        return False, {
            "reason": "INVALID_CODE",
            "message": "Wprowadzony kod weryfikacyjny jest nieprawidłowy.",
        }

    # Sprawdzenie wystarczających środków na koncie pacjenta
    if current_balance < visit_price:
        payment.status = "FAILED"
        payment.is_active = False
        db.session.commit()
        return False, {
            "reason": "INSUFFICIENT_FUNDS",
            "message": (
                f"Niewystarczające środki na koncie (koszt wizyty: {visit_price:.2f} PLN, "
                f"dostępne saldo: {current_balance:.2f} PLN)."
            ),
        }

    # Pobranie środków z salda i potwierdzenie rezerwacji
    new_balance = current_balance - visit_price
    patient.balance = new_balance

    payment.status = "PAID"
    payment.paid_at = now
    payment.is_active = True

    reservation.status = "CONFIRMED"
    reservation.hold_expires_at = None

    spec_name = reservation.therapist_specialization.specialization.name
    therapist_name = reservation.therapist_specialization.therapist.user.full_name
    method_label = "BLIK" if normalized_method == "BLIK" else "Karta płatnicza"

    db.session.add(
        WalletTransaction(
            patient_id=patient_id,
            reservation_id=reservation.reservation_id,
            payment_id=payment.payment_id,
            transaction_type="PAYMENT",
            amount=-visit_price,
            balance_before=current_balance,
            balance_after=new_balance,
            description=(
                f"Opłata ({method_label}) za wizytę: {spec_name} — {therapist_name} "
                f"({reservation.start_at.strftime('%d.%m.%Y %H:%M')})"
            ),
            created_at=now,
        )
    )

    summary = _build_booking_success_summary(
        reservation=reservation,
        amount_charged=visit_price,
        current_balance=new_balance,
        payment_method_label=method_label,
    )
    db.session.commit()
    return True, {"summary": summary}


# ==============================================================================
# 4. AUTOMATYCZNE ZWROTY ŚRODKÓW PO ODWOŁANIU WIZYTY PRZEZ TERAPEUTĘ
# ==============================================================================
def refund_reservation_if_paid(
    reservation: Reservation,
    cancellation_reason: str,
) -> tuple[bool, Decimal]:
    """
    Wywoływana podczas odwoływania pojedynczej wizyty lub całego dnia przez terapeutę:
    - Anuluje rezerwację i zapisuje powód widoczny dla pacjenta.
    - Jeżeli wizyta była opłacona online (status == 'PAID') i nie była jeszcze zwrócona,
      zwraca pełną kwotę na saldo pacjenta i zapisuje transakcję REFUND.
    - Jeżeli wizyta była nieopłacona (PENDING) lub płatna na miejscu (PAY_ON_SITE),
      anuluje płatność bez przelewania środków.
    Uwaga: funkcja nie wywołuje db.session.commit() — zatwierdzenie transakcji następuje
    w funkcji nadrzędnej (cancel_single_reservation / cancel_therapist_day).
    """
    now = datetime.now()
    reservation.status = "CANCELLED"
    reservation.is_active = False
    reservation.hold_expires_at = None
    reservation.cancelled_at = now
    reservation.cancellation_reason = cancellation_reason

    paid_payment = db.session.scalars(
        db.select(Payment)
        .where(
            Payment.reservation_id == reservation.reservation_id,
            Payment.status == "PAID",
        )
        .with_for_update()
    ).first()

    other_payments = db.session.scalars(
        db.select(Payment).where(
            Payment.reservation_id == reservation.reservation_id,
            Payment.status.in_(["PENDING", "PAY_ON_SITE"]),
        )
    ).all()
    for p in other_payments:
        p.status = "CANCELLED"
        p.is_code_used = True
        p.is_active = False

    if paid_payment is None:
        return False, Decimal("0.00")

    # Ochrona przed podwójnym zwrotem za tę samą rezerwację
    existing_refund = db.session.scalars(
        db.select(WalletTransaction).where(
            WalletTransaction.reservation_id == reservation.reservation_id,
            WalletTransaction.transaction_type == "REFUND",
        )
    ).first()

    if existing_refund is not None:
        return False, Decimal("0.00")

    patient = db.session.scalars(
        db.select(Patient)
        .where(Patient.patient_id == reservation.patient_id)
        .with_for_update()
    ).first()

    if patient is None:
        return False, Decimal("0.00")

    refund_amount = Decimal(paid_payment.amount)
    balance_before = Decimal(patient.balance)
    balance_after = balance_before + refund_amount

    patient.balance = balance_after
    paid_payment.status = "REFUNDED"
    paid_payment.refunded_at = now
    paid_payment.is_active = False

    spec_name = reservation.therapist_specialization.specialization.name
    therapist_name = reservation.therapist_specialization.therapist.user.full_name

    db.session.add(
        WalletTransaction(
            patient_id=patient.patient_id,
            reservation_id=reservation.reservation_id,
            payment_id=paid_payment.payment_id,
            transaction_type="REFUND",
            amount=refund_amount,
            balance_before=balance_before,
            balance_after=balance_after,
            description=(
                f"Zwrot środków za wizytę odwołaną przez terapeutę: {spec_name} — {therapist_name} "
                f"({reservation.start_at.strftime('%d.%m.%Y %H:%M')})"
            ),
            created_at=now,
        )
    )

    return True, refund_amount


# ==============================================================================
# 5. ODCZYT HISTORII TRANSAKCJI DO PANELU PACJENTA
# ==============================================================================
def get_patient_wallet_transactions(patient_id: int, limit: int = 25) -> list[dict[str, Any]]:
    """Zwraca listę ostatnich operacji finansowych pacjenta (bonus, płatności, zwroty)."""
    rows = db.session.scalars(
        db.select(WalletTransaction)
        .where(WalletTransaction.patient_id == patient_id)
        .order_by(WalletTransaction.created_at.desc(), WalletTransaction.transaction_id.desc())
        .limit(limit)
    ).all()

    type_labels = {
        "INITIAL_BONUS": "Saldo początkowe",
        "PAYMENT": "Płatność za wizytę",
        "REFUND": "Zwrot środków",
    }

    result: list[dict[str, Any]] = []
    for tx in rows:
        amount_dec = Decimal(tx.amount)
        result.append(
            {
                "transaction_id": tx.transaction_id,
                "created_at_label": tx.created_at.strftime("%d.%m.%Y %H:%M"),
                "type_code": tx.transaction_type,
                "type_label": type_labels.get(tx.transaction_type, tx.transaction_type),
                "description": tx.description,
                "amount": amount_dec,
                "amount_formatted": f"{'+' if amount_dec > 0 else ''}{amount_dec:.2f} PLN",
                "is_positive": amount_dec > 0,
                "balance_after_formatted": f"{Decimal(tx.balance_after):.2f} PLN",
            }
        )
    return result