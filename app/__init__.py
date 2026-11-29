import click
from flask import Flask
from sqlalchemy.exc import SQLAlchemyError

from config import Config
from app.database import db, init_database
from app.web import login_manager
from app.web.routes.main_routes import main_bp
from app.web.routes.auth_routes import auth_bp


def create_app(config_class: type[Config] = Config) -> Flask:
    """Fabryka aplikacji Flask łącząca warstwę bazy danych i warstwę webową."""
    app = Flask(
        __name__,
        template_folder="web/templates",
        static_folder="web/static",
    )
    app.config.from_object(config_class)

    # Inicjalizacja rozszerzeń (baza danych oraz sesje logowania)
    db.init_app(app)
    login_manager.init_app(app)

    # Rejestracja modułów widoków (Blueprints)
    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp)

    # Rejestracja komendy CLI: flask init-db
    @app.cli.command("init-db")
    def init_db_command() -> None:
        """Tworzy wszystkie tabele w bazie danych MySQL na podstawie modeli ERD."""
        init_database()
        click.echo("Sukces: Wszystkie tabele z diagramu ERD zostały utworzone w bazie MySQL.")

    # Automatyczna próba utworzenia tabel przy starcie aplikacji
    with app.app_context():
        try:
            init_database()
        except SQLAlchemyError as exc:
            app.logger.warning(
                "Nie udało się automatycznie zainicjalizować tabel przy starcie "
                "(sprawdź połączenie z MySQL i plik .env): %s",
                exc,
            )

    return app