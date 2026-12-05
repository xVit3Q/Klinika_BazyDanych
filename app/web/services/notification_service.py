from datetime import datetime
from sqlalchemy import func, update
from sqlalchemy.exc import SQLAlchemyError

from app.database import db
from app.database.models import Notification


def create_notification(
    user_id: int | None,
    title: str,
    message: str,
    category: str = "INFO",
    commit: bool = False,
) -> Notification | None:
    """Dodaje nowe powiadomienie dla wskazanego użytkownika."""
    if not user_id:
        return None

    notif = Notification(
        user_id=int(user_id),
        category=category,
        title=title.strip(),
        message=message.strip(),
        is_read=False,
        created_at=datetime.now(),
    )
    db.session.add(notif)
    if commit:
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return None
    return notif


def get_unread_notifications_count(user_id: int) -> int:
    """Zwraca liczbę nieprzeczytanych aktualności danego użytkownika."""
    count = db.session.scalar(
        db.select(func.count(Notification.notification_id)).where(
            Notification.user_id == int(user_id),
            Notification.is_read.is_(False),
        )
    )
    return int(count or 0)


def get_user_notifications(user_id: int, limit: int = 60) -> list[Notification]:
    """Pobiera listę ostatnich aktualności użytkownika (najnowsze na górze)."""
    return list(
        db.session.scalars(
            db.select(Notification)
            .where(Notification.user_id == int(user_id))
            .order_by(Notification.is_read.asc(), Notification.created_at.desc())
            .limit(limit)
        ).all()
    )


def mark_notification_as_read(notification_id: int, user_id: int) -> bool:
    """Oznacza pojedyncze powiadomienie jako przeczytane."""
    notif = db.session.scalars(
        db.select(Notification).where(
            Notification.notification_id == int(notification_id),
            Notification.user_id == int(user_id),
        )
    ).first()
    if notif is None:
        return False

    if not notif.is_read:
        notif.is_read = True
        db.session.commit()
    return True


def mark_all_notifications_as_read(user_id: int) -> int:
    """Oznacza wszystkie nieprzeczytane powiadomienia użytkownika jako przeczytane."""
    result = db.session.execute(
        update(Notification)
        .where(
            Notification.user_id == int(user_id),
            Notification.is_read.is_(False),
        )
        .values(is_read=True)
    )
    db.session.commit()
    return int(result.rowcount or 0)