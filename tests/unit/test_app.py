from datetime import timedelta

from app import create_app


class TestAppFactory:
    def test_create_app(self):
        """Test that app factory creates a Flask app."""
        app = create_app()

        assert app is not None
        assert app.name == 'app'

    def test_app_has_blueprints(self):
        """Test that app has registered blueprints."""
        app = create_app()

        blueprint_names = [bp.name for bp in app.blueprints.values()]

        assert 'admin' in blueprint_names
        assert 'setup' in blueprint_names
        assert 'webhook' in blueprint_names

    def test_app_config(self, monkeypatch):
        """Test app configuration including empty and whitespace SECRET_KEY fallback."""
        monkeypatch.setenv('SECRET_KEY', '')
        app = create_app()

        assert app.template_folder.endswith('templates')
        assert app.config['SESSION_REFRESH_EACH_REQUEST'] is False
        assert app.config['PERMANENT_SESSION_LIFETIME'] == timedelta(hours=24)
        assert bool(app.config['SECRET_KEY']) is True

        monkeypatch.setenv('SECRET_KEY', '   ')
        app_ws = create_app()
        assert bool(app_ws.config['SECRET_KEY'].strip()) is True

    def test_index_route(self):
        """Test index route."""
        app = create_app()
        client = app.test_client()
        response = client.get('/')
        assert response.status_code == 200

    def test_robots_txt_route(self):
        """Test robots.txt route."""
        app = create_app()
        client = app.test_client()
        response = client.get('/robots.txt')
        assert response.status_code in [200, 404]
        if response.status_code == 200:
            assert response.mimetype == 'text/plain'

    def test_favicon_route(self):
        """Test favicon.ico route."""
        app = create_app()
        client = app.test_client()
        response = client.get('/favicon.ico')
        assert response.status_code in [200, 404]
        if response.status_code == 200:
            assert 'image' in response.mimetype
