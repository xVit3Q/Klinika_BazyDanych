import secrets
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import joinedload

from app.clinic_settings import PAYMENT_SIMULATION_TABLE
from app.database import db
from app.database.models import (
    Patient,
    Payment,
    Reservation,
    Therapist,
    TherapistSpecialization,
    WalletTransaction,
)
from app.web.services.schedule_service import POLISH_WEEKDAYS
from app.web.services.notification_service import create_notification


# ==============================================================================
# 1. INICJALIZACJA PORTFELI PACJENTÓW I TERAPEUTÓW (400 – 10 000 PLN)
# ==============================================================================
def generate_random_initial_balance() -> Decimal:
    min_val = int(PAYMENT_SIMULATION_TABLE["initial_balance_min"])
    max_val = int(PAYMENT_SIMULATION_TABLE["initial_balance_max"])
    random_amount = min_val + secrets.randbelow(max_val - min_val + 1)
    return Decimal(f"{random_amount}.00")


def initialize_patient_wallet(patient: Patient, commit: bool = False) -> Decimal:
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
            therapist_id=None,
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
    patient = db.session.scalars(
        db.select(Patient).where(Patient.patient_id == patient_id)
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


def initialize_therapist_wallet(therapist: Therapist, commit: bool = False) -> Decimal:
    existing_bonus = db.session.scalars(
        db.select(WalletTransaction).where(
            WalletTransaction.therapist_id == therapist.therapist_id,
            WalletTransaction.transaction_type == "INITIAL_BONUS",
        )
    ).first()

    if existing_bonus is not None:
        return Decimal(therapist.balance or Decimal("0.00"))

    initial_amount = generate_random_initial_balance()
    therapist.balance = initial_amount

    db.session.add(
        WalletTransaction(
            patient_id=None,
            therapist_id=therapist.therapist_id,
            reservation_id=None,
            payment_id=None,
            transaction_type="INITIAL_BONUS",
            amount=initial_amount,
            balance_before=Decimal("0.00"),
            balance_after=initial_amount,
            description="Początkowe środki na koncie terapeuty",
            created_at=datetime.now(),
        )
    )

    if commit:
        db.session.commit()
    return initial_amount


def ensure_therapist_wallet_ready(therapist_id: int) -> Therapist | None:
    therapist = db.session.scalars(
        db.select(Therapist).where(Therapist.therapist_id == therapist_id)
    ).first()

    if therapist is None:
        return None

    has_any_tx = db.session.scalars(
        db.select(WalletTransaction.transaction_id).where(
            WalletTransaction.therapist_id == therapist.therapist_id
        )
    ).first()

    if has_any_tx is None and (therapist.balance is None or Decimal(therapist.balance) == Decimal("0.00")):
        initialize_therapist_wallet(therapist, commit=True)

    return therapist


# ==============================================================================
# 2. GENEROWANIE JEDNORAZOWYCH KODÓW AUTORYZACJI (BLIK 4 CYFRY / KARTA 6 CYFR)
# ==============================================================================
def _generate_numeric_code(length: int) -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(length))


def create_payment_verification_code(
    patient_id: int,
    reservation_id: int,
    method: str,
) -> tuple[bool, dict[str, Any]]:
    normalized_method = method.strip().upper()
    if normalized_method not in {"BLIK", "CARD"}:
        return False, {"message": "Nieobsługiwana metoda płatności elektronicznej."}

    now = datetime.now()

    reservation = db.session.scalars(
        db.select(Reservation)
        .where(Reservation.reservation_id == reservation_id)
        .with_for_update()
    ).first()

    if reservation is None or reservation.patient_id != patient_id:
        return False, {"message": "Nie znaleziono rezerwacji przypisanej do Twojego konta."}

    if reservation.status != "PENDING" or not reservation.is_active:
        return False, {"message": "Ta rezerwacja nie oczekuje już na płatność."}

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
# 3. PRZETWARZANIE PŁATNOŚCI (PACJENT -> TERAPEUTA) ORAZ ROZLICZENIE NA MIEJSCU
# ==============================================================================
def _build_booking_success_summary(
    reservation: Reservation,
    amount_charged: Decimal,
    current_balance: Decimal,
    payment_method_label: str,
) -> dict[str, Any]:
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
    Atomowo finalizuje płatność:
    - Dla ON_SITE: potwierdza rezerwację bez zmiany sald (status PAY_ON_SITE).
    - Dla BLIK / CARD: pobiera kwotę z salda pacjenta i przekazuje tę samą kwotę
      na wirtualne saldo terapeuty, zapisując obie operacje w wallet_transactions.
    """
    normalized_method = method.strip().upper()
    if normalized_method not in {"BLIK", "CARD", "ON_SITE"}:
        return False, {"message": "Wybrano nieprawidłową metodę płatności."}

    now = datetime.now()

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

    patient = db.session.scalars(
        db.select(Patient)
        .where(Patient.patient_id == patient_id)
        .with_for_update()
    ).first()

    if patient is None:
        return False, {"message": "Nie znaleziono profilu pacjenta."}

    therapist_id = reservation.therapist_specialization.therapist_id
    ensure_therapist_wallet_ready(therapist_id)
    therapist = db.session.scalars(
        db.select(Therapist)
        .where(Therapist.therapist_id == therapist_id)
        .with_for_update()
    ).first()

    visit_price = Decimal(reservation.price_at_booking)
    current_patient_balance = Decimal(patient.balance)

    # WARIANT A: PŁATNOŚĆ NA MIEJSCU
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

        if therapist is not None and therapist.user_id:
            spec_name = reservation.therapist_specialization.specialization.name
            patient_name = patient.user.full_name
            visit_date_str = reservation.start_at.strftime("%d.%m.%Y")
            visit_time_str = (
                f"{reservation.start_at.strftime('%H:%M')}–{reservation.end_at.strftime('%H:%M')}"
            )
            create_notification(
                user_id=therapist.user_id,
                category="INFO",
                title=f"Nowa wizyta — płatność na miejscu ({spec_name})",
                message=(
                    f"Pacjent {patient_name} zarezerwował wizytę w dniu {visit_date_str} "
                    f"({visit_time_str}) z płatnością na miejscu w gabinecie ({visit_price:.2f} PLN). "
                    f"Pamiętaj o pobraniu należności i kliknięciu „Potwierdź wpłatę” w zakładce "
                    f"„Zakończone wizyty” po odbyciu konsultacji."
                ),
                commit=False,
            )

        summary = _build_booking_success_summary(
            reservation=reservation,
            amount_charged=Decimal("0.00"),
            current_balance=current_patient_balance,
            payment_method_label="Płatność na miejscu w klinice",
        )
        db.session.commit()
        return True, {"summary": summary}

    # WARIANT B: BLIK / KARTA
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

    if current_patient_balance < visit_price:
        payment.status = "FAILED"
        payment.is_active = False
        db.session.commit()
        return False, {
            "reason": "INSUFFICIENT_FUNDS",
            "message": (
                f"Niewystarczające środki na koncie (koszt wizyty: {visit_price:.2f} PLN, "
                f"dostępne saldo: {current_patient_balance:.2f} PLN)."
            ),
        }

    # Pobranie od pacjenta i przekazanie na konto terapeuty
    new_patient_balance = current_patient_balance - visit_price
    patient.balance = new_patient_balance

    therapist_balance_before = Decimal(therapist.balance) if therapist else Decimal("0.00")
    therapist_balance_after = therapist_balance_before + visit_price
    if therapist is not None:
        therapist.balance = therapist_balance_after

    payment.status = "PAID"
    payment.paid_at = now
    payment.is_active = True

    reservation.status = "CONFIRMED"
    reservation.hold_expires_at = None

    spec_name = reservation.therapist_specialization.specialization.name
    therapist_name = reservation.therapist_specialization.therapist.user.full_name
    patient_name = patient.user.full_name
    method_label = "BLIK" if normalized_method == "BLIK" else "Karta płatnicza"

    db.session.add(
        WalletTransaction(
            patient_id=patient_id,
            therapist_id=None,
            reservation_id=reservation.reservation_id,
            payment_id=payment.payment_id,
            transaction_type="PAYMENT",
            amount=-visit_price,
            balance_before=current_patient_balance,
            balance_after=new_patient_balance,
            description=(
                f"Opłata ({method_label}) za wizytę: {spec_name} — {therapist_name} "
                f"({reservation.start_at.strftime('%d.%m.%Y %H:%M')})"
            ),
            created_at=now,
        )
    )

    if therapist is not None:
        db.session.add(
            WalletTransaction(
                patient_id=None,
                therapist_id=therapist.therapist_id,
                reservation_id=reservation.reservation_id,
                payment_id=payment.payment_id,
                transaction_type="THERAPIST_INCOME",
                amount=visit_price,
                balance_before=therapist_balance_before,
                balance_after=therapist_balance_after,
                description=(
                    f"Wpływ ({method_label}) za wizytę pacjenta {patient_name}: {spec_name} "
                    f"({reservation.start_at.strftime('%d.%m.%Y %H:%M')})"
                ),
                created_at=now,
            )
        )

    summary = _build_booking_success_summary(
        reservation=reservation,
        amount_charged=visit_price,
        current_balance=new_patient_balance,
        payment_method_label=method_label,
    )
    db.session.commit()
    return True, {"summary": summary}


def settle_on_site_payment(therapist_id: int, reservation_id: int) -> tuple[bool, str]:
    """
    Rozlicza płatność 'Na miejscu' po odbyciu wizyty:
    oznacza płatność jako opłaconą, zwiększa saldo terapeuty
    i dopisuje przychód do historii transakcji terapeuty.
    """
    now = datetime.now()
    ensure_therapist_wallet_ready(therapist_id)

    reservation = db.session.scalars(
        db.select(Reservation)
        .where(Reservation.reservation_id == reservation_id)
        .with_for_update()
    ).first()

    if (
        reservation is None
        or reservation.therapist_specialization.therapist_id != therapist_id
        or not reservation.is_active
        or reservation.status != "CONFIRMED"
        or reservation.end_at >= now
    ):
        return False, "Nie znaleziono zakończonej wizyty do rozliczenia."

    already_paid = any(
        p.status in ("PAID", "PAID_ON_SITE") for p in reservation.payments
    )
    if already_paid:
        return False, "Ta wizyta została już wcześniej oznaczona jako opłacona."

    on_site_payment = db.session.scalars(
        db.select(Payment)
        .where(
            Payment.reservation_id == reservation.reservation_id,
            Payment.method == "ON_SITE",
            Payment.is_active.is_(True),
        )
        .with_for_update()
    ).first()

    amount = (
        Decimal(on_site_payment.amount)
        if on_site_payment is not None and on_site_payment.amount is not None
        else Decimal(reservation.price_at_booking or Decimal("0.00"))
    )

    if on_site_payment is None:
        on_site_payment = Payment(
            reservation_id=reservation.reservation_id,
            patient_id=reservation.patient_id,
            amount=amount,
            method="ON_SITE",
            verification_code=None,
            is_code_used=True,
            status="PAID",
            paid_at=now,
            is_active=True,
            created_at=now,
        )
        db.session.add(on_site_payment)
        db.session.flush()
    else:
        on_site_payment.status = "PAID"
        on_site_payment.paid_at = now

    therapist = db.session.scalars(
        db.select(Therapist)
        .where(Therapist.therapist_id == therapist_id)
        .with_for_update()
    ).first()

    if therapist is None:
        return False, "Nie znaleziono profilu terapeuty."

    bal_before = Decimal(therapist.balance or Decimal("0.00"))
    bal_after = bal_before + amount
    therapist.balance = bal_after

    spec_name = reservation.therapist_specialization.specialization.name
    patient_name = (
        reservation.patient.user.full_name
        if reservation.patient and reservation.patient.user
        else f"Pacjent #{reservation.patient_id}"
    )

    db.session.add(
        WalletTransaction(
            patient_id=None,
            therapist_id=therapist.therapist_id,
            reservation_id=reservation.reservation_id,
            payment_id=on_site_payment.payment_id,
            transaction_type="THERAPIST_INCOME",
            amount=amount,
            balance_before=bal_before,
            balance_after=bal_after,
            description=(
                f"Wpływ (Płatność na miejscu) za wizytę pacjenta {patient_name}: {spec_name} "
                f"({reservation.start_at.strftime('%d.%m.%Y %H:%M')})"
            ),
            created_at=now,
        )
    )

    db.session.commit()
    return True, f"Potwierdzono przyjęcie wpłaty na miejscu ({amount:.2f} PLN) i doliczono do salda."


# ==============================================================================
# 4. OBSŁUGA ZWROTÓW (PACJENT >=24H LUB TERAPEUTA/ADMIN ZAWSZE)
# ==============================================================================
def refund_reservation_if_paid(
    reservation: Reservation,
    cancellation_reason: str,
    force_refund: bool = True,
) -> tuple[bool, Decimal]:
    """
    Anuluje rezerwację i obsługuje przepływ pieniędzy:
    - Gdy force_refund=True (odwołanie przez terapeutę/administratora zawsze
      lub przez pacjenta >= 24h przed wizytą): jeśli wizyta była opłacona online (PAID),
      zwraca środki na saldo pacjenta oraz odejmuje tę samą kwotę ze salda terapeuty.
    - Gdy force_refund=False (odwołanie przez pacjenta < 24h przed wizytą):
      wizyta zostaje anulowana bez zwrotu środków i bez obciążania terapeuty.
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

    if paid_payment is None or not force_refund:
        return False, Decimal("0.00")

    # Idempotentność — ochrona przed wielokrotnym zwrotem tej samej wizyty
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

    therapist_id = reservation.therapist_specialization.therapist_id
    therapist = db.session.scalars(
        db.select(Therapist)
        .where(Therapist.therapist_id == therapist_id)
        .with_for_update()
    ).first()

    if patient is None:
        return False, Decimal("0.00")

    refund_amount = Decimal(paid_payment.amount)
    pat_before = Decimal(patient.balance or Decimal("0.00"))
    pat_after = pat_before + refund_amount
    patient.balance = pat_after

    paid_payment.status = "REFUNDED"
    paid_payment.refunded_at = now
    paid_payment.is_active = False

    spec_name = reservation.therapist_specialization.specialization.name
    therapist_name = reservation.therapist_specialization.therapist.user.full_name
    patient_name = patient.user.full_name

    db.session.add(
        WalletTransaction(
            patient_id=patient.patient_id,
            therapist_id=None,
            reservation_id=reservation.reservation_id,
            payment_id=paid_payment.payment_id,
            transaction_type="REFUND",
            amount=refund_amount,
            balance_before=pat_before,
            balance_after=pat_after,
            description=(
                f"Zwrot środków za odwołaną wizytę: {spec_name} — {therapist_name} "
                f"({reservation.start_at.strftime('%d.%m.%Y %H:%M')})"
            ),
            created_at=now,
        )
    )

    # Odjęcie środków z konta terapeuty niezależnie od czasu pozostałego do wizyty
    therapist_received_income = db.session.scalars(
        db.select(WalletTransaction).where(
            WalletTransaction.reservation_id == reservation.reservation_id,
            WalletTransaction.transaction_type == "THERAPIST_INCOME",
        )
    ).first()

    if therapist is not None and therapist_received_income is not None:
        th_before = Decimal(therapist.balance or Decimal("0.00"))
        th_after = th_before - refund_amount
        therapist.balance = th_after

        db.session.add(
            WalletTransaction(
                patient_id=None,
                therapist_id=therapist.therapist_id,
                reservation_id=reservation.reservation_id,
                payment_id=paid_payment.payment_id,
                transaction_type="THERAPIST_REFUND_DEDUCTION",
                amount=-refund_amount,
                balance_before=th_before,
                balance_after=th_after,
                description=(
                    f"Korekta ze względu na zwrot dla pacjenta {patient_name}: {spec_name} "
                    f"({reservation.start_at.strftime('%d.%m.%Y %H:%M')})"
                ),
                created_at=now,
            )
        )

    return True, refund_amount


# ==============================================================================
# 5. NARZĘDZIE TESTOWE ADMINISTRATORA DO KOREKTY SALD
# ==============================================================================
def adjust_wallet_balance_for_testing(
    account_type: str,
    profile_id: int,
    operation: str,
    amount: Decimal,
    note: str = "",
) -> tuple[bool, str]:
    """
    Pozwala administratorowi w trybie testowym dodać lub odjąć środki z salda
    wybranego pacjenta lub terapeuty (z blokadą zejścia poniżej 0.00 PLN).
    """
    if amount <= Decimal("0.00"):
        return False, "Kwota operacji testowej musi być większa od 0.00 PLN."

    now = datetime.now()
    reason_suffix = f" ({note.strip()})" if note.strip() else ""

    if account_type == "patient":
        ensure_patient_wallet_ready(profile_id)
        patient = db.session.scalars(
            db.select(Patient).where(Patient.patient_id == profile_id).with_for_update()
        ).first()
        if patient is None:
            return False, "Nie znaleziono wybranego pacjenta."

        bal_before = Decimal(patient.balance)
        if operation == "subtract":
            if bal_before < amount:
                return (
                    False,
                    f"Saldo pacjenta ({bal_before:.2f} PLN) jest mniejsze niż odjemowana kwota ({amount:.2f} PLN).",
                )
            delta = -amount
            label = "Odjęcie testowe przez administratora"
        else:
            delta = amount
            label = "Doładowanie testowe przez administratora"

        bal_after = bal_before + delta
        patient.balance = bal_after

        db.session.add(
            WalletTransaction(
                patient_id=patient.patient_id,
                therapist_id=None,
                transaction_type="ADMIN_ADJUSTMENT",
                amount=delta,
                balance_before=bal_before,
                balance_after=bal_after,
                description=f"{label}{reason_suffix}",
                created_at=now,
            )
        )
        db.session.commit()
        return True, f"Zaktualizowano saldo pacjenta {patient.user.full_name}: {bal_before:.2f} -> {bal_after:.2f} PLN."

    if account_type == "therapist":
        ensure_therapist_wallet_ready(profile_id)
        therapist = db.session.scalars(
            db.select(Therapist).where(Therapist.therapist_id == profile_id).with_for_update()
        ).first()
        if therapist is None:
            return False, "Nie znaleziono wybranego terapeuty."

        bal_before = Decimal(therapist.balance)
        if operation == "subtract":
            if bal_before < amount:
                return (
                    False,
                    f"Saldo terapeuty ({bal_before:.2f} PLN) jest mniejsze niż odjemowana kwota ({amount:.2f} PLN).",
                )
            delta = -amount
            label = "Odjęcie testowe przez administratora"
        else:
            delta = amount
            label = "Doładowanie testowe przez administratora"

        bal_after = bal_before + delta
        therapist.balance = bal_after

        db.session.add(
            WalletTransaction(
                patient_id=None,
                therapist_id=therapist.therapist_id,
                transaction_type="ADMIN_ADJUSTMENT",
                amount=delta,
                balance_before=bal_before,
                balance_after=bal_after,
                description=f"{label}{reason_suffix}",
                created_at=now,
            )
        )
        db.session.commit()
        return True, f"Zaktualizowano saldo terapeuty {therapist.user.full_name}: {bal_before:.2f} -> {bal_after:.2f} PLN."

    return False, "Nieprawidłowy typ konta."


# ==============================================================================
# 6. HISTORIA TRANSAKCJI PACJENTA (Z UWZGLĘDNIENIEM NIEUDANYCH PRÓB) I TERAPEUTY
# ==============================================================================
def get_patient_wallet_transactions(patient_id: int, limit: int = 40) -> list[dict[str, Any]]:
    """
    Zwraca kompletną historię operacji finansowych pacjenta:
    - zaksięgowane operacje z wallet_transactions (INITIAL_BONUS, PAYMENT, REFUND, ADMIN_ADJUSTMENT)
    - oraz ewentualne nieudane próby płatności (FAILED) z tabeli payments.
    """
    tx_rows = db.session.scalars(
        db.select(WalletTransaction)
        .where(WalletTransaction.patient_id == patient_id)
        .options(
            joinedload(WalletTransaction.reservation)
            .joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.specialization),
            joinedload(WalletTransaction.reservation)
            .joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
        )
        .order_by(WalletTransaction.created_at.desc(), WalletTransaction.transaction_id.desc())
        .limit(limit)
    ).unique().all()

    failed_payments = db.session.scalars(
        db.select(Payment)
        .where(
            Payment.patient_id == patient_id,
            Payment.status == "FAILED",
        )
        .options(
            joinedload(Payment.reservation)
            .joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.specialization),
            joinedload(Payment.reservation)
            .joinedload(Reservation.therapist_specialization)
            .joinedload(TherapistSpecialization.therapist)
            .joinedload(Therapist.user),
        )
        .order_by(Payment.created_at.desc())
        .limit(15)
    ).unique().all()

    type_labels = {
        "INITIAL_BONUS": "Saldo początkowe",
        "PAYMENT": "Płatność za wizytę",
        "REFUND": "Zwrot środków",
        "ADMIN_ADJUSTMENT": "Korekta administracyjna",
    }

    combined: list[dict[str, Any]] = []

    for tx in tx_rows:
        amount_dec = Decimal(tx.amount)
        visit_info = "—"
        if tx.reservation is not None:
            spec = tx.reservation.therapist_specialization.specialization.name
            th = tx.reservation.therapist_specialization.therapist.user.full_name
            visit_info = f"{spec} ({th}, {tx.reservation.start_at.strftime('%d.%m.%Y %H:%M')})"

        combined.append(
            {
                "sort_dt": tx.created_at,
                "created_at_label": tx.created_at.strftime("%d.%m.%Y %H:%M"),
                "type_code": tx.transaction_type,
                "type_label": type_labels.get(tx.transaction_type, tx.transaction_type),
                "status_label": "Zrealizowana",
                "status_badge": "success" if amount_dec >= 0 else "info",
                "visit_info": visit_info,
                "description": tx.description,
                "amount_formatted": f"{'+' if amount_dec > 0 else ''}{amount_dec:.2f} PLN",
                "is_positive": amount_dec > 0,
                "is_failed": False,
                "balance_after_formatted": f"{Decimal(tx.balance_after):.2f} PLN",
            }
        )

    for fp in failed_payments:
        amount_dec = Decimal(fp.amount)
        visit_info = "—"
        if fp.reservation is not None:
            spec = fp.reservation.therapist_specialization.specialization.name
            th = fp.reservation.therapist_specialization.therapist.user.full_name
            visit_info = f"{spec} ({th}, {fp.reservation.start_at.strftime('%d.%m.%Y %H:%M')})"

        combined.append(
            {
                "sort_dt": fp.created_at,
                "created_at_label": fp.created_at.strftime("%d.%m.%Y %H:%M"),
                "type_code": "FAILED_ATTEMPT",
                "type_label": f"Próba płatności ({fp.method})",
                "status_label": "Nieudana",
                "status_badge": "danger",
                "visit_info": visit_info,
                "description": "Nieudana autoryzacja płatności (nie pobrano środków z salda)",
                "amount_formatted": f"{amount_dec:.2f} PLN",
                "is_positive": False,
                "is_failed": True,
                "balance_after_formatted": "Bez zmian",
            }
        )

    combined.sort(key=lambda item: item["sort_dt"], reverse=True)
    return combined[:limit]


def get_therapist_wallet_transactions(therapist_id: int, limit: int = 40) -> list[dict[str, Any]]:
    """Zwraca historię operacji finansowych na wirtualnym koncie terapeuty."""
    rows = db.session.scalars(
        db.select(WalletTransaction)
        .where(WalletTransaction.therapist_id == therapist_id)
        .order_by(WalletTransaction.created_at.desc(), WalletTransaction.transaction_id.desc())
        .limit(limit)
    ).all()

    type_labels = {
        "INITIAL_BONUS": "Saldo początkowe",
        "THERAPIST_INCOME": "Przychód z wizyty",
        "THERAPIST_REFUND_DEDUCTION": "Zwrot za odwołaną wizytę",
        "ADMIN_ADJUSTMENT": "Korekta administracyjna",
    }

    result: list[dict[str, Any]] = []
    for tx in rows:
        amount_dec = Decimal(tx.amount)
        result.append(
            {
                "created_at_label": tx.created_at.strftime("%d.%m.%Y %H:%M"),
                "type_label": type_labels.get(tx.transaction_type, tx.transaction_type),
                "description": tx.description,
                "amount_formatted": f"{'+' if amount_dec > 0 else ''}{amount_dec:.2f} PLN",
                "is_positive": amount_dec > 0,
                "balance_after_formatted": f"{Decimal(tx.balance_after):.2f} PLN",
            }
        )
    return result