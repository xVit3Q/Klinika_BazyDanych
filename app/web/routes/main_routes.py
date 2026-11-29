from flask import Blueprint, jsonify, render_template
from app.web.services.system_service import get_system_diagnostics

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def index():
    """Strona startowa prezentująca status połączenia z MySQL i strukturę tabel ERD."""
    diagnostics = get_system_diagnostics()
    return render_template("index.html", diagnostics=diagnostics)


@main_bp.route("/health")
def health_check():
    """Endpoint diagnostyczny JSON potwierdzający połączenie z bazą MySQL."""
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