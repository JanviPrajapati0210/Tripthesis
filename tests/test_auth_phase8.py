from datetime import timedelta

import pytest
from werkzeug.security import check_password_hash

import app as app_module
from services.database import database
from tests.test_trip_persistence import sample_results, valid_itinerary


@pytest.fixture
def client(tmp_path):
    old_url = database.url
    database.configure(f"sqlite:///{(tmp_path / 'auth-tests.sqlite3').as_posix()}")
    database.initialize()
    app_module.app.config.update(TESTING=True, SECRET_KEY="auth-test-secret")
    with app_module._limits_lock:
        app_module._limit_events.clear()
    yield app_module.app.test_client()
    database.configure(old_url)


def csrf(client, path="/login"):
    client.get(path)
    with client.session_transaction() as current:
        return current["csrf_token"]


def register_user(client, email="janvi@example.com", password="secure-password-123"):
    token = csrf(client, "/register")
    return client.post("/register", data={
        "csrf_token": token, "display_name": "Janvi P", "email": email, "password": password,
    })


def create_user(email="user@example.com"):
    return database.create_user(email, "Test User", "test-only-hash")


def test_registration_normalizes_email_hashes_password_and_logs_user_in(client):
    response = register_user(client, "  JANVI@Example.COM ")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/trips")
    user = database.get_user_by_email_for_login("janvi@example.com")
    assert user is not None
    assert user["email"] == "janvi@example.com"
    assert user["password_hash"] != "secure-password-123"
    assert check_password_hash(user["password_hash"], "secure-password-123")
    with client.session_transaction() as current:
        assert current["user_id"] == user["id"]
    public_user = client.get("/api/trips").get_json()
    assert "password_hash" not in str(public_user)


def test_duplicate_registration_is_rejected_case_insensitively(client):
    assert register_user(client, "janvi@example.com").status_code == 302
    with client.session_transaction() as current:
        current.clear()
    response = client.post("/register", data={
        "csrf_token": csrf(client, "/register"), "display_name": "Another User",
        "email": "JANVI@example.com", "password": "another-password-123",
    })
    assert response.status_code == 409
    assert b"already exists" in response.data
    assert len(database.list(database.get_user_by_email_for_login("janvi@example.com")["id"])) == 0


def test_login_clears_old_session_data_and_logout_clears_authentication(client):
    user = create_user("login@example.com")
    # Replace the test-only hash with a real hash via registration for this login flow.
    from werkzeug.security import generate_password_hash
    with database.session_factory.begin() as db_session:
        from services.database import User
        db_session.get(User, user["id"]).password_hash = generate_password_hash("login-password-123")
    token = csrf(client)
    with client.session_transaction() as current:
        current["stale_value"] = "must disappear"
    response = client.post("/login", data={
        "csrf_token": token, "email": "LOGIN@example.com", "password": "login-password-123",
    })
    assert response.status_code == 302
    with client.session_transaction() as current:
        assert current["user_id"] == user["id"]
        assert "stale_value" not in current
    assert client.get("/api/trips").status_code == 200
    logout_token = csrf(client, "/")
    assert client.post("/logout").status_code == 400
    assert client.post("/logout", data={"csrf_token": logout_token}).status_code == 302
    assert client.get("/api/trips").status_code == 401
    assert client.get("/trips").status_code == 302


def test_invalid_login_has_same_safe_message_for_unknown_and_wrong_password(client):
    create_user("known@example.com")
    token = csrf(client)
    unknown = client.post("/login", data={"csrf_token": token, "email": "missing@example.com", "password": "wrong-password-123"})
    wrong = client.post("/login", data={"csrf_token": token, "email": "known@example.com", "password": "wrong-password-123"})
    assert unknown.status_code == wrong.status_code == 401
    assert b"Email or password is incorrect" in unknown.data
    assert b"Email or password is incorrect" in wrong.data


def test_login_rate_limit_and_session_lifetime(client):
    token = csrf(client)
    for _ in range(app_module.RATE_LIMITS["login"][0]):
        assert client.post("/login", data={"csrf_token": token, "email": "x@example.com", "password": "wrong-password-123"}).status_code == 401
    assert client.post("/login", data={"csrf_token": token, "email": "x@example.com", "password": "wrong-password-123"}).status_code == 429
    assert app_module.app.permanent_session_lifetime == timedelta(hours=12)
    assert app_module.app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app_module.app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_unauthenticated_planning_and_trip_endpoints_are_protected(client):
    with client.session_transaction() as current:
        current.clear()
    assert client.get("/api/trips").status_code == 401
    assert client.get("/stream-events").status_code == 401
    assert client.get("/trips").status_code == 302
    token = csrf(client, "/")
    assert client.post("/plan-stream", data={"csrf_token": token}).status_code == 302


def test_user_cannot_list_open_delete_or_refine_another_users_trip(client, monkeypatch):
    user_a = create_user("user-a@example.com")
    user_b = create_user("user-b@example.com")
    with client.session_transaction() as current:
        current["user_id"] = user_a["id"]
    trip_b = database.create(user_b["id"], {"destination": "Goa", "origin": "Pune", "duration_days": 1,
        "num_travelers": 1, "budget_level": "budget", "travel_style": "solo"}, sample_results())
    token = csrf(client, "/")
    assert client.get("/api/trips").get_json()["trips"] == []
    assert client.get(f"/api/trips/{trip_b['id']}").status_code == 404
    assert client.get(f"/trips/{trip_b['id']}").status_code == 404
    assert client.delete(f"/api/trips/{trip_b['id']}", headers={"X-CSRF-Token": token}).status_code == 404
    monkeypatch.setattr(app_module.itinerary_agent, "refine", lambda **kwargs: pytest.fail("must reject before refinement"))
    response = client.post("/refine-itinerary", json={
        "trip_id": trip_b["id"], "destination": "Goa", "duration_days": 1,
        "travel_style": "solo", "feedback": "Change it", "itinerary": valid_itinerary(),
    }, headers={"X-CSRF-Token": token})
    assert response.status_code == 404
    assert database.get(trip_b["id"], user_b["id"]) is not None


def test_sse_replay_key_is_scoped_to_authenticated_user(client, monkeypatch):
    user_a = create_user("sse-a@example.com")
    user_b = create_user("sse-b@example.com")
    request_key = "same-browser-key"
    trip_b = database.create(user_b["id"], {"destination": "Secret Destination", "origin": "X",
        "duration_days": 1, "num_travelers": 1, "budget_level": "budget", "travel_style": "solo"},
        {**sample_results("Secret Destination"), "flights": {"secret-marker": "user-b-only"}}, request_key=request_key)
    calls = []
    plan_a = sample_results("User A destination")
    plan_a["feasibility"]["geographic_analysis"] = {"road_routes_status": "unavailable", "days": [], "pins": []}
    def fake_plan(user_input, on_result=None):
        calls.append(True)
        for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            on_result(name, plan_a[name])
        return plan_a
    monkeypatch.setattr(app_module, "plan_trip", fake_plan)
    with client.session_transaction() as current:
        current["user_id"] = user_a["id"]
        current["user_input"] = {"destination": "User A destination"}
        current["planning_request_key"] = request_key

    body = client.get("/stream-events").get_data(as_text=True)
    assert "user-b-only" not in body
    assert "User A destination" in body
    assert len(calls) == 1
    assert len(database.list(user_a["id"])) == 1
    assert database.get(trip_b["id"], user_b["id"]) is not None


def test_existing_phase7_database_migrates_without_auto_assigning_trips(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from services.database import TripDatabase
    from alembic import command
    from alembic.config import Config
    from pathlib import Path
    db_path = tmp_path / "legacy.sqlite3"
    url = f"sqlite:///{db_path.as_posix()}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("""CREATE TABLE trips (
            id VARCHAR(36) PRIMARY KEY, request_key VARCHAR(64), destination VARCHAR(100) NOT NULL,
            origin VARCHAR(100) NOT NULL, duration_days INTEGER NOT NULL, num_travelers INTEGER NOT NULL,
            budget_level VARCHAR(32) NOT NULL, travel_style VARCHAR(32) NOT NULL, results JSON NOT NULL,
            created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"""))
        connection.execute(text("""INSERT INTO trips VALUES
            ('00000000-0000-0000-0000-000000000001', NULL, 'Legacy Goa', 'Pune', 2, 2,
             'budget', 'couple', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""))
    engine.dispose()

    legacy_db = TripDatabase(url)
    migration_config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    migration_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(migration_config, "head")
    legacy_db.initialize()
    inspector = inspect(legacy_db.engine)
    assert any(foreign_key["referred_table"] == "users"
               for foreign_key in inspector.get_foreign_keys("trips"))
    owner = legacy_db.create_user("legacy-owner@example.com", "Legacy Owner", "hash")
    assert legacy_db.get("00000000-0000-0000-0000-000000000001", owner["id"]) is None
    assert legacy_db.list(owner["id"]) == []
    assert legacy_db.assign_legacy_trips(owner["id"]) == 1
    assert legacy_db.get("00000000-0000-0000-0000-000000000001", owner["id"])["destination"] == "Legacy Goa"


def test_fresh_database_alembic_migration_creates_user_and_trip_schema(tmp_path):
    from alembic import command
    from alembic.config import Config
    from pathlib import Path
    from sqlalchemy import create_engine, inspect

    url = f"sqlite:///{(tmp_path / 'fresh-migration.sqlite3').as_posix()}"
    migration_config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    migration_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(migration_config, "head")
    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        assert {"users", "trips", "alembic_version"}.issubset(inspector.get_table_names())
        assert "user_id" in {column["name"] for column in inspector.get_columns("trips")}
    finally:
        engine.dispose()
