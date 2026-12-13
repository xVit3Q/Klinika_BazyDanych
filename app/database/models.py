from datetime import datetime, timezone
from decimal import Decimal

from flask import current_app
from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app.database import db


def utc_now() -> datetime:
    """Zwraca bieżący czas UTC bez strefy czasowej (zgodny z typem DATETIME w MySQL)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ==============================================================================
# 1. UŻYTKOWNICY SYSTEMU (ADMINISTRATOR, PACJENCI, TERAPEUCI)
# ==============================================================================
class User(UserMixin, db.Model):
    """Główna tabela kont logowania wszystkich użytkowników aplikacji."""

    __tablename__ = "users"

    user_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    first_name = db.Column(db.String(100), nullable=False, index=True)
    last_name = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Relacje 1:1 z profilami ról (pacjent oraz terapeuta)
    patient = db.relationship(
        "Patient",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    therapist = db.relationship(
        "Therapist",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )

    def get_id(self) -> str:
        """Identyfikator wymagany przez bibliotekę Flask-Login."""
        return str(self.user_id)

    def set_password(self, raw_password: str) -> None:
        """Zapisuje bezpieczny skrót (hash) hasła użytkownika."""
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password: str) -> bool:
        """Weryfikuje podane hasło z zapisanym w bazie hashem."""
        return check_password_hash(self.password_hash, raw_password)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"

    @property
    def is_admin(self) -> bool:
        admin_login = current_app.config.get("ADMIN_LOGIN", "admin").strip().lower()
        return self.email.strip().lower() == admin_login

    @property
    def is_patient(self) -> bool:
        return self.patient is not None and self.patient.is_active

    @property
    def is_therapist(self) -> bool:
        return self.therapist is not None and self.therapist.is_active

    @property
    def roles(self) -> list[str]:
        """Zwraca listę aktywnych ról przypisanych do konta."""
        if self.is_admin:
            return ["admin"]
        assigned_roles: list[str] = []
        if self.is_patient:
            assigned_roles.append("patient")
        if self.is_therapist:
            assigned_roles.append("therapist")
        if not assigned_roles:
            assigned_roles.append("staff")
        return assigned_roles

    def __repr__(self) -> str:
        return f"<User user_id={self.user_id} email={self.email!r}>"


# ==============================================================================
# 2. PROFIL PACJENTA ORAZ PROFIL TERAPEUTY
# ==============================================================================
class Patient(db.Model):
    """Profil pacjenta przechowujący dane kontaktowe oraz wirtualne saldo."""

    __tablename__ = "patients"

    patient_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.user_id"), unique=True, nullable=False)
    balance = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    phone = db.Column(db.String(20), nullable=True)
    date_of_birth = db.Column(db.Date, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Relacje z użytkownikiem, wizytami, płatnościami i historią portfela
    user = db.relationship("User", back_populates="patient")
    reservations = db.relationship("Reservation", back_populates="patient", lazy="select")
    payments = db.relationship("Payment", back_populates="patient", lazy="select")
    wallet_transactions = db.relationship(
        "WalletTransaction",
        back_populates="patient",
        order_by="WalletTransaction.created_at.desc(), WalletTransaction.transaction_id.desc()",
        lazy="select",
    )

    def __repr__(self) -> str:
        return f"<Patient patient_id={self.patient_id} user_id={self.user_id}>"


class Therapist(db.Model):
    """Profil terapeuty / lekarza wraz z numerem licencji, numerem telefonu i saldem."""

    __tablename__ = "therapists"

    therapist_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    license_number = db.Column(db.String(50), nullable=False, unique=True)
    phone_number = db.Column(db.String(20), nullable=True)
    balance = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Relacje z kontem użytkownika, grafikiem, specjalizacjami oraz księgą transakcji
    user = db.relationship("User", back_populates="therapist")
    schedules = db.relationship("Schedule", back_populates="therapist", lazy="select")
    therapist_specializations = db.relationship(
        "TherapistSpecialization",
        back_populates="therapist",
        lazy="select",
    )
    wallet_transactions = db.relationship(
        "WalletTransaction",
        back_populates="therapist",
        order_by="WalletTransaction.created_at.desc(), WalletTransaction.transaction_id.desc()",
        lazy="select",
    )

    def __repr__(self) -> str:
        return f"<Therapist therapist_id={self.therapist_id} license={self.license_number!r}>"


# ==============================================================================
# 3. SPECJALIZACJE ORAZ CENNIK USŁUG TERAPEUTÓW
# ==============================================================================
class Specialization(db.Model):
    """Słownik specjalizacji oferowanych w klinice."""

    __tablename__ = "specializations"

    specialization_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    description = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    therapist_specializations = db.relationship(
        "TherapistSpecialization",
        back_populates="specialization",
        lazy="select",
    )

    def __repr__(self) -> str:
        return f"<Specialization specialization_id={self.specialization_id} name={self.name!r}>"


class TherapistSpecialization(db.Model):
    """Tabela łącząca terapeutę ze specjalizacją oraz ceną pojedynczej wizyty."""

    __tablename__ = "therapist_specializations"

    therapist_specialization_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    therapist_id = db.Column(
        db.Integer,
        db.ForeignKey("therapists.therapist_id", ondelete="RESTRICT"),
        nullable=False,
    )
    specialization_id = db.Column(
        db.Integer,
        db.ForeignKey("specializations.specialization_id", ondelete="RESTRICT"),
        nullable=False,
    )
    price = db.Column(db.Numeric(10, 2), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (
        db.UniqueConstraint(
            "therapist_id",
            "specialization_id",
            name="uq_therapist_specialization",
        ),
        db.CheckConstraint("price >= 0", name="chk_ts_price"),
    )

    therapist = db.relationship("Therapist", back_populates="therapist_specializations")
    specialization = db.relationship("Specialization", back_populates="therapist_specializations")
    reservations = db.relationship("Reservation", back_populates="therapist_specialization", lazy="select")


# ==============================================================================
# 4. GRAFIK PRACY TERAPEUTÓW ORAZ REZERWACJE WIZYT
# ==============================================================================
class Schedule(db.Model):
    """Bloki godzinowe dostępności terapeuty (uwaga: nazwa tabeli w liczbie pojedynczej 'schedule')."""

    __tablename__ = "schedule"

    schedule_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    therapist_id = db.Column(
        db.Integer,
        db.ForeignKey("therapists.therapist_id", ondelete="RESTRICT"),
        nullable=False,
    )
    start_at = db.Column(db.DateTime, nullable=False)
    end_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (
        db.CheckConstraint("end_at > start_at", name="chk_schedule_dates"),
    )

    therapist = db.relationship("Therapist", back_populates="schedules")
    reservations = db.relationship("Reservation", back_populates="schedule", lazy="select")


class Reservation(db.Model):
    """Rezerwacje terminów wizyt wraz z obsługą 15-minutowej blokady PENDING i anulowań."""

    __tablename__ = "reservations"

    reservation_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    patient_id = db.Column(db.Integer, db.ForeignKey("patients.patient_id"), nullable=False, index=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("schedule.schedule_id"), nullable=False, index=True)
    therapist_specialization_id = db.Column(
        db.Integer,
        db.ForeignKey("therapist_specializations.therapist_specialization_id"),
        nullable=False,
        index=True,
    )
    start_at = db.Column(db.DateTime, nullable=False, index=True)
    end_at = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(30), nullable=False, default="PENDING", index=True)
    price_at_booking = db.Column(db.Numeric(10, 2), nullable=False)
    reserved_until = db.Column(db.DateTime, nullable=True)
    cancellation_reason = db.Column(db.String(255), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (
        db.CheckConstraint("end_at > start_at", name="chk_reservation_dates"),
        db.CheckConstraint("price_at_booking > 0", name="chk_reservation_price"),
        db.CheckConstraint(
            "status IN ('PENDING', 'CONFIRMED', 'CANCELLED', 'EXPIRED', 'COMPLETED')",
            name="chk_reservation_status",
        ),
        db.Index("ix_reservations_status_end_start", "status", "end_at", "start_at"),
    )
    patient = db.relationship("Patient", back_populates="reservations")
    schedule = db.relationship("Schedule", back_populates="reservations")
    therapist_specialization = db.relationship(
        "TherapistSpecialization",
        back_populates="reservations",
    )
    payments = db.relationship("Payment", back_populates="reservation", lazy="select")

    @property
    def is_hold_active(self) -> bool:
        """Sprawdza, czy 15-minutowa rezerwacja tymczasowa jest nadal ważna."""
        return (
            self.is_active
            and self.status == "PENDING"
            and self.reserved_until is not None
            and self.reserved_until > datetime.now()
        )


# ==============================================================================
# 5. PŁATNOŚCI ORAZ KSIĘGA TRANSAKCJI WIRTUALNYCH PORTFELI
# ==============================================================================
class Payment(db.Model):
    """Próby autoryzacji płatności (BLIK, KARTA, NA MIEJSCU) dla danej rezerwacji."""

    __tablename__ = "payments"

    payment_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    reservation_id = db.Column(db.Integer, db.ForeignKey("reservations.reservation_id"), nullable=False)
    patient_id = db.Column(db.Integer, db.ForeignKey("patients.patient_id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    method = db.Column(db.String(20), nullable=False, default="ON_SITE")
    verification_code = db.Column(db.String(10), nullable=True)
    is_code_used = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(30), nullable=False, default="PENDING")
    transaction_reference = db.Column(db.String(255), nullable=True, unique=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    paid_at = db.Column(db.DateTime, nullable=True)
    refunded_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    reservation = db.relationship("Reservation", back_populates="payments")
    patient = db.relationship("Patient", back_populates="payments")


class WalletTransaction(db.Model):
    """Wspólna księga operacji finansowych na kontach pacjentów oraz terapeutów."""

    __tablename__ = "wallet_transactions"

    transaction_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    patient_id = db.Column(db.Integer, db.ForeignKey("patients.patient_id"), nullable=True)
    therapist_id = db.Column(db.Integer, db.ForeignKey("therapists.therapist_id"), nullable=True)
    reservation_id = db.Column(db.Integer, db.ForeignKey("reservations.reservation_id"), nullable=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.payment_id"), nullable=True)
    transaction_type = db.Column(db.String(30), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    balance_before = db.Column(db.Numeric(10, 2), nullable=False)
    balance_after = db.Column(db.Numeric(10, 2), nullable=False)
    description = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    patient = db.relationship("Patient", back_populates="wallet_transactions")
    therapist = db.relationship("Therapist", back_populates="wallet_transactions")
    reservation = db.relationship("Reservation")
    payment = db.relationship("Payment")


class DayOff(db.Model):
    """
    Tabela dni wolnych od pracy:
    - day_type='HOLIDAY', therapist_id=None -> święta państwowe (z biblioteki holidays)
    - day_type='VACATION', therapist_id=<id> -> przyszłe urlopy indywidualnych terapeutów
    """

    __tablename__ = "days_off"

    day_off_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    therapist_id = db.Column(
        db.Integer,
        db.ForeignKey("therapists.therapist_id"),
        nullable=True,
        index=True,
    )
    off_date = db.Column(db.Date, nullable=False, index=True)
    day_type = db.Column(db.String(20), nullable=False, default="HOLIDAY")
    name = db.Column(db.String(150), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    therapist = db.relationship("Therapist", backref=db.backref("days_off", lazy="dynamic"))


class Notification(db.Model):
    """Powiadomienia o zmianach w wizytach, odwołaniach, zwrotach oraz wygasłych rezerwacjach."""

    __tablename__ = "notifications"

    notification_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Kategorie: CANCELLED, RESCHEDULED, NEW_BOOKING, REFUND, EXPIRED, INFO
    category = db.Column(db.String(32), nullable=False, default="INFO")
    title = db.Column(db.String(160), nullable=False)
    message = db.Column(db.Text, nullable=False)
    is_read = db.Column(db.Boolean, nullable=False, default=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, index=True)

    user = db.relationship("User", backref=db.backref("notifications", lazy="dynamic"))