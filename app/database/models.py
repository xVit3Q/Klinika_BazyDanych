from datetime import datetime, timezone
from decimal import Decimal

from flask import current_app
from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app.database import db


def utc_now() -> datetime:
    """Zwraca bieżący czas UTC bez strefy czasowej (zgodny z typem DATETIME w MySQL)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(UserMixin, db.Model):
    """Encja użytkowników systemu (konta logowania administratora, pacjentów i terapeutów)."""

    __tablename__ = "users"

    user_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    first_name = db.Column(db.String(100), nullable=False)
    last_name = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Relacje 1 do 0..1 z kontem pacjenta oraz kontem terapeuty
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
        """Wymagane przez Flask-Login, ponieważ klucz główny nazywa się user_id."""
        return str(self.user_id)

    def set_password(self, raw_password: str) -> None:
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password: str) -> bool:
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
        if self.is_admin:
            return ["admin"]
        assigned_roles = []
        if self.is_patient:
            assigned_roles.append("patient")
        if self.is_therapist:
            assigned_roles.append("therapist")
        if not assigned_roles:
            assigned_roles.append("staff")
        return assigned_roles

    def __repr__(self) -> str:
        return f"<User user_id={self.user_id} email={self.email!r}>"


class Patient(db.Model):
    """Encja profilu pacjenta powiązana z kontem użytkownika."""

    __tablename__ = "patients"

    patient_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.user_id"), unique=True, nullable=False)
    balance = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    user = db.relationship("User", back_populates="patient")
    reservations = db.relationship("Reservation", back_populates="patient", lazy="select")
    payments = db.relationship("Payment", back_populates="patient", lazy="select")
    wallet_transactions = db.relationship(
        "WalletTransaction",
        back_populates="patient",
        order_by="WalletTransaction.created_at.desc(), WalletTransaction.transaction_id.desc()",
        lazy="select",
    )


class Therapist(db.Model):
    """Encja profilu terapeuty / lekarza powiązana z kontem użytkownika."""

    __tablename__ = "therapists"

    therapist_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    license_number = db.Column(db.String(50), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    user = db.relationship("User", back_populates="therapist")
    schedules = db.relationship(
        "Schedule",
        back_populates="therapist",
        lazy="select",
    )
    therapist_specializations = db.relationship(
        "TherapistSpecialization",
        back_populates="therapist",
        lazy="select",
    )

    def __repr__(self) -> str:
        return f"<Therapist therapist_id={self.therapist_id} license={self.license_number!r}>"


class Specialization(db.Model):
    """Słownik specjalizacji medycznych i terapeutycznych oferowanych przez klinikę."""

    __tablename__ = "specializations"

    specialization_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    description = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    therapist_specializations = db.relationship(
        "TherapistSpecialization",
        back_populates="specialization",
        lazy="select",
    )

    def __repr__(self) -> str:
        return f"<Specialization specialization_id={self.specialization_id} name={self.name!r}>"


class TherapistSpecialization(db.Model):
    """Tabela łącząca terapeutów ze specjalizacjami wraz z indywidualną ceną usługi."""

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
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (
        db.UniqueConstraint(
            "therapist_id",
            "specialization_id",
            name="uq_therapist_specialization",
        ),
    )

    therapist = db.relationship("Therapist", back_populates="therapist_specializations")
    specialization = db.relationship(
        "Specialization",
        back_populates="therapist_specializations",
    )
    reservations = db.relationship(
        "Reservation",
        back_populates="therapist_specialization",
        lazy="select",
    )

    def __repr__(self) -> str:
        return (
            f"<TherapistSpecialization id={self.therapist_specialization_id} "
            f"therapist_id={self.therapist_id} specialization_id={self.specialization_id}>"
        )


class Schedule(db.Model):
    """Harmonogram dostępności (bloki czasowe pracy) danego terapeuty."""

    __tablename__ = "schedule"

    schedule_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    therapist_id = db.Column(
        db.Integer,
        db.ForeignKey("therapists.therapist_id", ondelete="RESTRICT"),
        nullable=False,
    )
    start_at = db.Column(db.DateTime, nullable=False)
    end_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    therapist = db.relationship("Therapist", back_populates="schedules")
    reservations = db.relationship(
        "Reservation",
        back_populates="schedule",
        lazy="select",
    )

    def __repr__(self) -> str:
        return (
            f"<Schedule schedule_id={self.schedule_id} "
            f"therapist_id={self.therapist_id} {self.start_at} - {self.end_at}>"
        )


class Reservation(db.Model):
    """Rezerwacje terminów wizyt pacjentów wraz z 15-minutową blokadą PENDING."""

    __tablename__ = "reservations"

    reservation_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    patient_id = db.Column(db.Integer, db.ForeignKey("patients.patient_id"), nullable=False)
    schedule_id = db.Column(db.Integer, db.ForeignKey("schedule.schedule_id"), nullable=False)
    therapist_specialization_id = db.Column(
        db.Integer,
        db.ForeignKey("therapist_specializations.therapist_specialization_id"),
        nullable=False,
    )
    start_at = db.Column(db.DateTime, nullable=False)
    end_at = db.Column(db.DateTime, nullable=False)
    status = db.Column(db.String(30), nullable=False, default="PENDING")
    price_at_booking = db.Column(db.Numeric(10, 2), nullable=False)
    hold_expires_at = db.Column(db.DateTime, nullable=True)
    cancellation_reason = db.Column(db.String(255), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    patient = db.relationship("Patient", back_populates="reservations")
    schedule = db.relationship("Schedule", back_populates="reservations")
    therapist_specialization = db.relationship(
        "TherapistSpecialization",
        back_populates="reservations",
    )
    payments = db.relationship("Payment", back_populates="reservation", lazy="select")

    @property
    def is_hold_active(self) -> bool:
        """Zwraca True, jeśli rezerwacja jest w statusie PENDING i nie minęło 15 minut."""
        return (
            self.is_active
            and self.status == "PENDING"
            and self.hold_expires_at is not None
            and self.hold_expires_at > datetime.now()
        )


class Payment(db.Model):
    """Próby płatności oraz rozliczenia przypisane do rezerwacji pacjenta."""

    __tablename__ = "payments"

    payment_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    reservation_id = db.Column(db.Integer, db.ForeignKey("reservations.reservation_id"), nullable=False)
    patient_id = db.Column(db.Integer, db.ForeignKey("patients.patient_id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    method = db.Column(db.String(20), nullable=False, default="ON_SITE")
    verification_code = db.Column(db.String(10), nullable=True)
    is_code_used = db.Column(db.Boolean, nullable=False, default=False)
    status = db.Column(db.String(30), nullable=False, default="PENDING")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    paid_at = db.Column(db.DateTime, nullable=True)
    refunded_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    reservation = db.relationship("Reservation", back_populates="payments")
    patient = db.relationship("Patient", back_populates="payments")


class WalletTransaction(db.Model):
    """Historia wszystkich operacji finansowych na wirtualnym koncie pacjenta."""

    __tablename__ = "wallet_transactions"

    transaction_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    patient_id = db.Column(db.Integer, db.ForeignKey("patients.patient_id"), nullable=False)
    reservation_id = db.Column(db.Integer, db.ForeignKey("reservations.reservation_id"), nullable=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.payment_id"), nullable=True)
    transaction_type = db.Column(db.String(30), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    balance_before = db.Column(db.Numeric(10, 2), nullable=False)
    balance_after = db.Column(db.Numeric(10, 2), nullable=False)
    description = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    patient = db.relationship("Patient", back_populates="wallet_transactions")
    reservation = db.relationship("Reservation")
    payment = db.relationship("Payment")