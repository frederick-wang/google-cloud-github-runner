"""
Flask application factory and root routes.
"""
import logging
import os
import secrets
from datetime import timedelta
from flask import Flask, render_template, send_from_directory


def create_app():
    """Application factory pattern for creating Flask app."""
    app = Flask(__name__, template_folder='templates')

    # Configure secret key for sessions (treat empty or whitespace env string as unset)
    app.config['SECRET_KEY'] = (os.environ.get('SECRET_KEY') or '').strip() or secrets.token_hex(32)

    # Disable debug mode in production
    app.config['DEBUG'] = False
    app.config['TESTING'] = False

    # Security configurations
    app.config['SESSION_COOKIE_SECURE'] = os.environ.get('SESSION_COOKIE_SECURE', 'true').lower() != 'false'
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    # Renewal is throttled in the admin blueprint instead of re-issuing the
    # whole signed session cookie on every 10-second dashboard poll.
    app.config['SESSION_REFRESH_EACH_REQUEST'] = False
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=24)
    app.config['MAX_CONTENT_LENGTH'] = 64 * 1024  # 64 KB

    # Configure logging
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    # Root route
    @app.route('/')
    def index():
        """Serve the index page."""
        return render_template('index.html')

    @app.route('/robots.txt')
    def robots():
        """Serve robots.txt file."""
        return send_from_directory(os.path.join(app.root_path, 'static'), 'robots.txt', mimetype='text/plain')

    @app.route('/favicon.ico')
    def favicon():
        """Serve favicon.ico file."""
        icon_path = os.path.join(app.root_path, 'static', 'img')
        return send_from_directory(icon_path, 'favicon.ico', mimetype='image/vnd.microsoft.icon')

    # Register blueprints
    from app.routes.admin import admin_bp
    from app.routes.setup import setup_bp
    from app.routes.webhook import webhook_bp

    app.register_blueprint(admin_bp)
    app.register_blueprint(setup_bp)
    app.register_blueprint(webhook_bp)

    return app
