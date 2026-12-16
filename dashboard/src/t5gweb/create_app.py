"""initialize t5gweb application"""

import logging
import os

from flask import Flask
from prometheus_flask_exporter import PrometheusMetrics

from . import api, t5gweb, ui
from .database import create_postgres_tables


def create_app(test_config=None):
    """Factory function to create and configure the Flask application

    Creates a Flask application instance with all necessary configuration,
    blueprints, database initialization, and Prometheus metrics. The app
    can be configured either from environment variables and config files,
    or from a test configuration dictionary.

    Args:
        test_config: Optional dictionary of configuration values for testing.
            If None, loads configuration from environment and config.py.
            Defaults to None.

    Returns:
        Flask: Configured Flask application instance with registered blueprints
            and initialized extensions
    """
    # create and configure the app
    app = Flask(__name__, instance_relative_config=True)
    app.config["SECRET_KEY"] = os.environ.get("secret_key")
    app.config.from_prefixed_env()
    ui.login_manager.init_app(app)
    if test_config is None:
        # load the instance config, if it exists, when not testing
        app.config.from_pyfile("config.py", silent=True)
    else:
        # load the test config if passed in
        app.config.from_mapping(test_config)

    # ensure the instance folder exists
    try:
        os.makedirs(app.instance_path)
    except OSError:
        pass

    # Show the INFO logs of the t5gweb.* loggers (e.g. "t5gweb.api"); other
    # loggers keep printing warnings only.
    logging.basicConfig()
    logging.getLogger("t5gweb").setLevel(logging.INFO)

    # Create database tables
    create_postgres_tables()

    metrics = PrometheusMetrics(app)
    metrics.info("app_info", "App Info", version="1.230428")

    t5gweb.init_app(app)
    app.register_blueprint(api.BP)
    app.register_blueprint(ui.BP)
    return app
