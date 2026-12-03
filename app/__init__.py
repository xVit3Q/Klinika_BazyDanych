import os
from decimal import Decimal

from dotenv import load_dotenv
from flask import Flask, redirect, url_for
from flask_login import current_user

from app.database import db
from app.web import login_manager


def _resolve_database_uri() -> str:
    """Buduje adres połączenia z bazą danych bezpośrednio ze zmiennych w pliku .env."""
    explicit_uri = os.getenv("SQLALCHEMY_DATABASE_URI") or os.getenv("DATABASE_URL")
    if explicit_uri:
        return explicit_uri

    db_user = os.getenv("DB_USER", "root")
    db_pass = os.getenv("DB_PASSWORD", "")
    db_host = os.getenv("DB_HOST", "127.0.0.1")
    db_port = os.getenv("DB_PORT", "3306")
    db_name = os.getenv("DB_NAME", "klinika_db")
    return f"mysql+pymysql://{db_user}:{db_pass}@{db_host}:{db_port}/{db_name}"


def create_app(initialize_db_on_startup: bool = True) -> Flask:
    """Fabryka głównej instancji aplikacji Flask."""
    load_dotenv()

    app = Flask(
        __name__,
        template_folder="web/templates",
        static_folder="web/static",
    )

    # 1. Konfiguracja aplikacji
    try:
        from app.config import Config
        app.config.from_object(Config)
    except ImportError:
        app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-key-klinika")
        app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
        app.config["ADMIN_LOGIN"] = os.getenv("ADMIN_LOGIN", "admin")
        app.config["ADMIN_PASSWORD"] = os.getenv("ADMIN_PASSWORD", "admin123")

    # Ustawienie adresu bazy danych zgodnie z plikiem .env (DB_NAME=klinika_db)
    app.config["SQLALCHEMY_DATABASE_URI"] = _resolve_database_uri()

    # 2. Inicjalizacja rozszerzeń SQLAlchemy oraz Flask-Login
    db.init_app(app)
    login_manager.init_app(app)

    # 3. Rejestracja wszystkich modułów tras (Blueprints)
    from app.web.routes.admin_routes import admin_bp
    from app.web.routes.auth_routes import auth_bp
    from app.web.routes.patient_routes import patient_bp
    from app.web.routes.therapist_routes import therapist_bp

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
                    from app.web.services.payment_service import ensure_patient_wallet_ready

                    patient = ensure_patient_wallet_ready(current_user.patient.patient_id)
                    if patient is not None:
                        header_patient_balance = f"{Decimal(patient.balance):.2f}"

                elif current_user.is_therapist and current_user.therapist is not None:
                    from app.web.services.payment_service import ensure_therapist_wallet_ready

                    therapist = ensure_therapist_wallet_ready(current_user.therapist.therapist_id)
                    if therapist is not None:
                        header_therapist_balance = f"{Decimal(therapist.balance):.2f}"
        except Exception:
            db.session.rollback()

        return {
            "header_patient_balance": header_patient_balance,
            "header_therapist_balance": header_therapist_balance,
        }

    if initialize_db_on_startup:
    # 6. Inicjalizacja struktury bazy danych przy starcie aplikacji
        with app.app_context():
            try:
                from app.database import init_database

                init_database(seed_holidays=False)

            except Exception as exc:
                db.session.rollback()
                app.logger.warning(
                    "Nie udało się automatycznie zainicjalizować bazy przy starcie "
                    "(sprawdź połączenie z MySQL i plik .env): %s",
                    exc,
                )

    return app