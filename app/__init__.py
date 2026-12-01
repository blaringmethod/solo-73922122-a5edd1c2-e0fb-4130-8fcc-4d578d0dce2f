"""Flask 应用工厂。"""
import os

from flask import Flask

from .db import close_db, init_db
from .worker import RecalcWorker


def create_app(db_path=None, recalc_delay=None, start_worker=True):
    app = Flask(__name__)
    app.config["DATABASE"] = db_path or os.environ.get(
        "PERFUME_DB", "/data/perfume.db"
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    if recalc_delay is None:
        recalc_delay = float(os.environ.get("RECALC_DELAY", "0"))
    app.config["RECALC_DELAY"] = recalc_delay

    init_db(app.config["DATABASE"])
    app.teardown_appcontext(close_db)

    from .routes import bp

    app.register_blueprint(bp)

    if start_worker:
        worker = RecalcWorker(
            app.config["DATABASE"], delay_seconds=recalc_delay
        )
        worker.start()
        app.config["WORKER"] = worker
    return app
