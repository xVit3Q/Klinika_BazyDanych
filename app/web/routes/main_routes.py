from flask import Blueprint, redirect, render_template, url_for
from flask_login import current_user

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def index():
    """Strona startowa — przekierowuje zalogowanych do ich paneli."""
    if current_user.is_authenticated:
        if current_user.is_admin:
            return redirect(url_for("admin.dashboard"))
        if current_user.is_patient:
            return redirect(url_for("patient.dashboard"))

    return render_template("index.html")