import click
from flask import Flask
from sqlalchemy.exc import SQLAlchemyError

from config import Config
from app.database import db, init_database
from app.web import login_manager
from app.web.routes.main_routes import main_bp
from app.web.routes.auth_routes import auth_bp
from app.web.routes.admin_routes import admin_bp
from app.web.routes.patient_routes import patient_bp
from app.web.services.auth_service import ensure_admin_account
from app.web.services.staff_service import ensure_initial_specializations


def create_app(config_class: type[Config] = Config) -> Flask:
    """Fabryka aplikacji Flask łącząca warstwę bazy danych i warstwę webową."""
    app = Flask(
        __name__,
        template_folder="web/templates",
        static_folder="web/static",
    )
    app.config.from_object(config_class)

    # Inicjalizacja rozszerzeń
    db.init_app(app)
    login_manager.init_app(app)

    # Rejestracja modułów widoków (Blueprints)
    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(patient_bp)

    # Komenda CLI: flask init-db
    @app.cli.command("init-db")
    def init_db_command() -> None:
        """Tworzy wszystkie tabele w bazie MySQL, konto admina oraz bazowe specjalizacje."""
        init_database()
        ensure_admin_account()
        ensure_initial_specializations()
        click.echo("Sukces: Tabele ERD, konto administratora i specjalizacje zostały przygotowane.")

    # Automatyczna inicjalizacja tabel i danych startowych przy starcie
    with app.app_context():
        try:
            init_database()
            ensure_admin_account()
            ensure_initial_specializations()
        except SQLAlchemyError as exc:
            app.logger.warning(
                "Nie udało się automatycznie zainicjalizować bazy przy starcie "
                "(sprawdź połączenie z MySQL i plik .env): %s",
                exc,
            )

    return app