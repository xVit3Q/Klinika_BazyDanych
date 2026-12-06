import sys
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import create_app


@pytest.fixture(scope="session")
def base_url():
    """Uruchamia instancję aplikacji Flask w tle na potrzeby testów E2E."""
    app = create_app(initialize_db_on_startup=False)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    server = make_server("127.0.0.1", 5055, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield "http://127.0.0.1:5055"

    server.shutdown()