from typing import Generic, Optional, Type, TypeVar
from app.database import db
from app.database.models import (
    Payment,
    Patient,
    Reservation,
    Schedule,
    Specialization,
    Therapist,
    TherapistSpecialization,
    User,
)

ModelType = TypeVar("ModelType", bound=db.Model)


class BaseRepository(Generic[ModelType]):
    """Bazowe repozytorium udostępniające uniwersalne operacje CRUD dla modeli ERD."""

    def __init__(self, model: Type[ModelType]) -> None:
        self.model = model

    def get_by_id(self, entity_id: int) -> Optional[ModelType]:
        return db.session.get(self.model, entity_id)

    def get_all(self, only_active: bool = True) -> list[ModelType]:
        query = db.select(self.model)
        if only_active and hasattr(self.model, "is_active"):
            query = query.where(self.model.is_active.is_(True))
        return list(db.session.scalars(query).all())

    def create(self, **kwargs) -> ModelType:
        instance = self.model(**kwargs)
        db.session.add(instance)
        db.session.commit()
        return instance

    def update(self, instance: ModelType, **kwargs) -> ModelType:
        for key, value in kwargs.items():
            if hasattr(instance, key):
                setattr(instance, key, value)
        db.session.commit()
        return instance

    def soft_delete(self, instance: ModelType) -> ModelType:
        """Logiczne usunięcie rekordu (ustawienie is_active = False zgodnie ze schematem ERD)."""
        if hasattr(instance, "is_active"):
            instance.is_active = False
            db.session.commit()
        return instance

    def hard_delete(self, instance: ModelType) -> None:
        db.session.delete(instance)
        db.session.commit()


class UserRepository(BaseRepository[User]):
    def __init__(self) -> None:
        super().__init__(User)

    def get_by_email(self, email: str) -> Optional[User]:
        stmt = db.select(User).where(User.email == email.strip().lower())
        return db.session.scalar(stmt)


class PatientRepository(BaseRepository[Patient]):
    def __init__(self) -> None:
        super().__init__(Patient)


class TherapistRepository(BaseRepository[Therapist]):
    def __init__(self) -> None:
        super().__init__(Therapist)


class SpecializationRepository(BaseRepository[Specialization]):
    def __init__(self) -> None:
        super().__init__(Specialization)


class TherapistSpecializationRepository(BaseRepository[TherapistSpecialization]):
    def __init__(self) -> None:
        super().__init__(TherapistSpecialization)


class ScheduleRepository(BaseRepository[Schedule]):
    def __init__(self) -> None:
        super().__init__(Schedule)


class ReservationRepository(BaseRepository[Reservation]):
    def __init__(self) -> None:
        super().__init__(Reservation)


class PaymentRepository(BaseRepository[Payment]):
    def __init__(self) -> None:
        super().__init__(Payment)