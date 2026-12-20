from pathlib import Path

import pytest

import app as app_module
from services.database import TripDatabase, default_database_url


@pytest.fixture
def deployment_client(tmp_path, monkeypatch):
    old_url = app_module.database.url
    app_module.database.configure(f"sqlite:///{(tmp_path / 'phase9-health.sqlite3').as_posix()}")
    app_module.database.initialize()
    app_module.app.config.update(TESTING=True, SECRET_KEY="phase9-test-secret")
    with app_module._limits_lock:
        app_module._limit_events.clear()
    yield app_module.app.test_client()
    app_module.database.configure(old_url)


def test_production_configuration_requires_strong_secret_and_disables_debug():
    with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY"):
        app_module.application_settings({"APP_ENV": "production", "FLASK_SECRET_KEY": "short"})
    with pytest.raises(RuntimeError, match="FLASK_DEBUG"):
        app_module.application_settings({
            "APP_ENV": "production", "FLASK_SECRET_KEY": "s" * 40,
            "GROQ_API_KEY": "test-key", "DATABASE_URL": "postgresql://db/test", "FLASK_DEBUG": "1",
        })
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        app_module.application_settings({
            "APP_ENV": "production", "FLASK_SECRET_KEY": "s" * 40, "GROQ_API_KEY": "test-key",
        })
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        app_module.application_settings({
            "APP_ENV": "production", "FLASK_SECRET_KEY": "s" * 40, "DATABASE_URL": "postgresql://db/test",
        })
    config = app_module.application_settings({
        "RENDER": "true", "FLASK_SECRET_KEY": "s" * 40, "GROQ_API_KEY": "test-key",
        "DATABASE_URL": "postgresql+psycopg://user:pass@db.example/trips",
    })
    assert config["DEBUG"] is False
    assert config["SESSION_COOKIE_SECURE"] is True
    assert config["SESSION_COOKIE_HTTPONLY"] is True
    assert config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_local_configuration_preserves_http_development_and_session_lifetime():
    config = app_module.application_settings({"FLASK_SECRET_KEY": "local-secret"})
    assert config["SESSION_COOKIE_SECURE"] is False
    assert config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 12 * 60 * 60


def test_health_endpoint_checks_database(deployment_client):
    response = deployment_client.get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "components": {"database": "ok"}}


def test_health_database_failure_is_safe(deployment_client, monkeypatch):
    monkeypatch.setattr(app_module.database, "check_connection", lambda: (_ for _ in ()).throw(RuntimeError("secret DSN")))
    response = deployment_client.get("/health")
    assert response.status_code == 503
    assert "secret DSN" not in response.get_data(as_text=True)
    assert response.get_json() == {"status": "unavailable", "components": {"database": "unavailable"}}


def test_postgresql_url_normalization_for_render_style_urls(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@example.invalid/trips")
    assert default_database_url() == "postgresql+psycopg://user:pass@example.invalid/trips"
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@example.invalid/trips")
    assert default_database_url() == "postgresql+psycopg://user:pass@example.invalid/trips"


def test_database_connectivity_query_uses_configured_engine(tmp_path):
    database = TripDatabase(f"sqlite:///{(tmp_path / 'connectivity.sqlite3').as_posix()}")
    try:
        assert database.check_connection() is True
    finally:
        database.engine.dispose()


def test_procfile_uses_migrations_port_gunicorn_and_single_worker():
    procfile = (Path(__file__).resolve().parents[1] / "Procfile").read_text(encoding="utf-8")
    assert "alembic upgrade head" in procfile
    assert "0.0.0.0:$PORT" in procfile
    assert "--workers 1" in procfile
    assert "app:app" in procfile


def test_flask_init_db_command_applies_alembic_migrations(tmp_path):
    old_url = app_module.database.url
    app_module.database.configure(f"sqlite:///{(tmp_path / 'cli-migration.sqlite3').as_posix()}")
    try:
        result = app_module.app.test_cli_runner().invoke(args=["init-db"])
        assert result.exit_code == 0, result.output
        assert "migrations applied" in result.output
        assert app_module.database.check_connection() is True
    finally:
        app_module.database.configure(old_url)

