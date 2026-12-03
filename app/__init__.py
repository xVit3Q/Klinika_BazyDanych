from decimal import Decimal

from flask import Flask, redirect, url_for
from flask_login import current_user

from config import Config
from .database import db
from .web import login_manager


def create_app(initialize_db_on_startup: bool = True) -> Flask:
    """Fabryka głównej instancji aplikacji Flask."""
    app = Flask(
        __name__,
        template_folder="web/templates",
        static_folder="web/static",
    )

    # 1. Załadowanie całej konfiguracji z config.py (w katalogu głównym projektu)
    app.config.from_object(Config)

    # 2. Inicjalizacja rozszerzeń SQLAlchemy oraz Flask-Login
    db.init_app(app)
    login_manager.init_app(app)

    # 3. Rejestracja wszystkich modułów tras (Blueprints)
    from .web.routes.admin_routes import admin_bp
    from .web.routes.auth_routes import auth_bp
    from .web.routes.patient_routes import patient_bp
    from .web.routes.therapist_routes import therapist_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(patient_bp)
    app.register_blueprint(therapist_bp)

    # 4. Strona główna (/) — przekierowanie do logowania lub aktywnego panelu
    @app.route("/")
    def root_index():
        if current_user.is_authenticated:
            if current_user.is_admin:
                return redirect(url_for("admin.dashboard"))
            if current_user.is_therapist:
                return redirect(url_for("therapist.dashboard"))
            if current_user.is_patient:
                return redirect(url_for("patient.dashboard"))
        return redirect(url_for("auth.login"))

    # 5. Globalny wstrzykiwacz salda do górnego paska nawigacji (base.html)
    @app.context_processor
    def inject_header_wallet():
        """Udostępnia aktualne saldo pacjenta lub terapeuty na każdej podstronie."""
        header_patient_balance = None
        header_therapist_balance = None

        try:
            if current_user.is_authenticated:
                if current_user.is_patient and current_user.patient is not None:
                    from .web.services.payment_service import ensure_patient_wallet_ready

                    patient = ensure_patient_wallet_ready(current_user.patient.patient_id)
                    if patient is not None:
                        header_patient_balance = f"{Decimal(patient.balance):.2f}"

                elif current_user.is_therapist and current_user.therapist is not None:
                    from .web.services.payment_service import ensure_therapist_wallet_ready

                    therapist = ensure_therapist_wallet_ready(current_user.therapist.therapist_id)
                    if therapist is not None:
                        header_therapist_balance = f"{Decimal(therapist.balance):.2f}"
        except Exception:
            db.session.rollback()

        return {
            "header_patient_balance": header_patient_balance,
            "header_therapist_balance": header_therapist_balance,
        }

    # 6. Inicjalizacja struktury bazy danych przy starcie aplikacji (pomijana w seed.py)
    if initialize_db_on_startup:
        with app.app_context():
            try:
                from .database import init_database

                init_database()
            except Exception as exc:
                db.session.rollback()
                app.logger.warning(
                    "Nie udało się automatycznie zainicjalizować bazy przy starcie "
                    "(sprawdź połączenie z MySQL i plik .env): %s",
                    exc,
                )

    return app