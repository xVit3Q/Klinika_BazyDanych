from flask import Blueprint, render_template
from flask_login import login_required

from app.web import role_required

patient_bp = Blueprint("patient", __name__, url_prefix="/patient")


@patient_bp.route("/")
@login_required
@role_required("patient", "admin")
def dashboard():
    """Główny widok panelu pacjenta (dostępny też jako podgląd z panelu admina)."""
    return render_template("patient/dashboard.html")