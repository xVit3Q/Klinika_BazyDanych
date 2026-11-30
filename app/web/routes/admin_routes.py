from flask import Blueprint, jsonify, render_template
from flask_login import login_required

from app.web import role_required
from app.web.services.system_service import get_system_diagnostics

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/")
@login_required
@role_required("admin")
def dashboard():
    """Główny widok panelu administratora wraz ze statusem bazy danych."""
    diagnostics = get_system_diagnostics()
    return render_template("admin/dashboard.html", diagnostics=diagnostics)


@admin_bp.route("/health")
@login_required
@role_required("admin")
def health_check():
    """Endpoint diagnostyczny JSON dostępny wyłącznie dla administratora."""
    diagnostics = get_system_diagnostics()
    db_status = diagnostics["db_status"]
    http_code = 200 if db_status["connected"] and db_status["all_tables_ready"] else 503
    return jsonify(
        {
            "status": "ok" if http_code == 200 else "degraded",
            "database": diagnostics["db_name"],
            "connected": db_status["connected"],
            "mysql_version": db_status["mysql_version"],
            "all_tables_ready": db_status["all_tables_ready"],
            "tables": db_status["tables"],
            "error": db_status["error"],
        }
    ), http_code