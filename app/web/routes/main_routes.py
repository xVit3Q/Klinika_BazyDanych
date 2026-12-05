import os

from flask import Blueprint, current_app, render_template

from app.clinic_settings import (
    CLINIC_SCHEDULE_TABLE,
    SPECIALIZATIONS_TABLE,
    get_specialization_config,
)
from app.web.services.staff_service import (
    get_active_specializations,
    get_all_therapists,
)

main_bp = Blueprint("main", __name__)


def _get_therapist_avatar_version(therapist_id: int) -> int | None:
    """Zwraca znacznik czasu modyfikacji zdjęcia profilowego lub None, jeśli nie istnieje."""
    avatar_path = os.path.join(
        current_app.static_folder,
        "img",
        "therapists",
        f"therapist_{therapist_id}.jpg",
    )
    if os.path.isfile(avatar_path):
        return int(os.path.getmtime(avatar_path))
    return None


def get_home_context() -> dict:
    """Pobiera specjalizacje i aktywnych specjalistów do wyświetlenia na stronie głównej."""
    specializations = []
    therapists = []

    try:
        for spec in get_active_specializations():
            cfg = get_specialization_config(spec.name)
            price = cfg["price"]
            specializations.append(
                {
                    "name": spec.name,
                    "duration_minutes": cfg["duration_minutes"],
                    "price": f"{int(price)}" if price == int(price) else f"{price:.2f}",
                    "description": cfg.get("description", ""),
                }
            )
        therapists = get_all_therapists(include_inactive=False)
        for th in therapists:
            th.avatar_version = _get_therapist_avatar_version(th.therapist_id)
    except Exception:
        pass

    if not specializations:
        for item in SPECIALIZATIONS_TABLE:
            price = item["price"]
            specializations.append(
                {
                    "name": item["name"],
                    "duration_minutes": item["duration_minutes"],
                    "price": f"{int(price)}" if price == int(price) else f"{price:.2f}",
                    "description": item.get("description", ""),
                }
            )

    return {
        "specializations": specializations,
        "therapists": therapists,
        "hold_minutes": CLINIC_SCHEDULE_TABLE["reservation_hold_minutes"],
    }


@main_bp.route("/")
def index():
    """Strona startowa kliniki."""
    return render_template("index.html", **get_home_context())