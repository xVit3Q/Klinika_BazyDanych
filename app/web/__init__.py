from functools import wraps
from typing import Callable, Optional
from flask import abort
from flask_login import LoginManager, current_user
from sqlalchemy.exc import SQLAlchemyError

from app.database.models import User
from app.database.repositories import UserRepository

login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Zaloguj się, aby uzyskać dostęp do tej strony."
login_manager.login_message_category = "warning"


@login_manager.user_loader
def load_user(user_id: str) -> Optional[User]:
    """Ładuje zalogowanego użytkownika z bazy danych na podstawie ID w sesji."""
    try:
        repo = UserRepository()
        return repo.get_by_id(int(user_id))
    except (ValueError, SQLAlchemyError):
        return None


def role_required(*allowed_roles: str) -> Callable:
    """
    Dekorator ograniczający dostęp do widoku na podstawie roli użytkownika
    wynikającej z relacji w ERD ('patient', 'therapist', 'staff').
    """

    def decorator(view_func: Callable) -> Callable:
        @wraps(view_func)
        def wrapped_view(*args, **kwargs):
            if not current_user.is_authenticated:
                return login_manager.unauthorized()
            if not any(role in current_user.roles for role in allowed_roles):
                abort(403)
            return view_func(*args, **kwargs)

        return wrapped_view

    return decorator