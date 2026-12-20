import json

import pytest

import app as app_module
from services.database import database
from sqlalchemy.exc import IntegrityError


@pytest.fixture
def client(tmp_path):
    old_url = database.url
    database.configure(f"sqlite:///{(tmp_path / 'trip-tests.sqlite3').as_posix()}")
    database.initialize()
    app_module.app.config.update(TESTING=True, SECRET_KEY="trip-test-secret")
    with app_module._limits_lock:
        app_module._limit_events.clear()
    user_id = create_owner()
    test_client = app_module.app.test_client()
    with test_client.session_transaction() as current:
        current["user_id"] = user_id
        current.permanent = True
    yield test_client
    database.configure(old_url)


def csrf_token(client):
    client.get("/")
    with client.session_transaction() as current:
        return current["csrf_token"]


def create_owner(email="owner@example.com"):
    return database.create_user(email, "Test Owner", "test-hash")["id"]


def client_user_id(client):
    with client.session_transaction() as current:
        return current["user_id"]


def sample_results(destination="Goa"):
    return {
        "meta": {"destination": destination, "origin": "Pune", "duration_days": 2,
                 "travel_dates": "May", "num_travelers": 3, "budget_level": "budget", "travel_style": "friends group"},
        "flights": {"suggested_routes": [], "best_time_to_book": "", "airlines": [], "travel_tips": []},
        "hotels": {"recommended_areas": [], "budget_breakdown": {"budget": "", "mid_range": "", "luxury": ""}, "top_picks": [], "booking_tips": []},
        "itinerary": {"itinerary": [{"day": 1, "title": "Day", "morning": "A", "afternoon": "B", "evening": "C", "places": ["Fort"], "estimated_local_spend_inr": 0}], "general_tips": [], "must_visit": []},
        "feasibility": {"overall_feasibility": "medium", "summary": "", "day_reviews": [], "suggestions": [], "geographic_analysis": {"road_routes_status": "unavailable", "days": [], "pins": []}, "geographic_warnings": []},
        "budget": {"budget_breakdown": {}, "total": {}, "money_saving_tips": []},
        "culture": {"must_try_food": [], "cultural_tips": [], "hidden_gems": [], "things_to_avoid": []},
    }


def valid_itinerary():
    return {"itinerary": [{"day": 1, "title": "Day", "morning": "A", "afternoon": "B",
                           "evening": "C", "places": ["A", "B"], "estimated_local_spend_inr": 0}],
            "general_tips": [], "must_visit": []}


def test_trip_database_create_get_list_update_and_delete(tmp_path):
    old_url = database.url
    database.configure(f"sqlite:///{(tmp_path / 'crud.sqlite3').as_posix()}")
    try:
        user_id = create_owner()
        saved = database.create(user_id, {"destination": "Goa", "origin": "Pune", "duration_days": 2,
                                 "num_travelers": 3, "budget_level": "budget", "travel_style": "friends group"},
                                sample_results())
        assert saved["id"]
        assert saved["user_id"] == user_id
        assert saved["results"]["itinerary"]["itinerary"][0]["places"] == ["Fort"]
        assert database.get(saved["id"], user_id)["destination"] == "Goa"
        assert [item["id"] for item in database.list(user_id)] == [saved["id"]]
        changed = sample_results("Panaji")
        changed["itinerary"] = {"itinerary": [{"day": 1, "places": ["Revised"]}]}
        updated = database.update_results(saved["id"], user_id, changed)
        assert updated["destination"] == "Panaji"
        assert updated["results"]["itinerary"]["itinerary"][0]["places"] == ["Revised"]
        assert database.delete(saved["id"], user_id) is True
        assert database.get(saved["id"], user_id) is None
        assert database.delete(saved["id"], user_id) is False
        with pytest.raises(IntegrityError):
            database.create("00000000-0000-0000-0000-000000000000", {"destination": "No owner"}, sample_results())
    finally:
        database.configure(old_url)


def test_request_key_prevents_duplicate_trip_records(tmp_path):
    old_url = database.url
    database.configure(f"sqlite:///{(tmp_path / 'idempotent.sqlite3').as_posix()}")
    try:
        user_id = create_owner()
        other_user_id = create_owner("other@example.com")
        user_input = {"destination": "Goa", "origin": "Pune", "duration_days": 2,
                      "num_travelers": 3, "budget_level": "budget", "travel_style": "friends group"}
        first = database.create(user_id, user_input, sample_results(), request_key="same-request")
        second = database.create(user_id, user_input, sample_results("Other"), request_key="same-request")
        other_owner_trip = database.create(other_user_id, user_input, sample_results("Other User"), request_key="same-request")
        assert second["id"] == first["id"]
        assert second["results"]["meta"]["destination"] == "Goa"
        assert len(database.list(user_id)) == 1
        assert len(database.list(other_user_id)) == 1
        assert other_owner_trip["id"] != first["id"]
    finally:
        database.configure(old_url)


def test_trip_management_endpoints_and_invalid_ids(client):
    user_id = client_user_id(client)
    saved = database.create(user_id, {"destination": "Goa", "origin": "Pune", "duration_days": 2,
                             "num_travelers": 3, "budget_level": "budget", "travel_style": "friends group"},
                            sample_results())
    token = csrf_token(client)
    assert client.get("/api/trips/not-an-id").status_code == 400
    assert client.get("/api/trips/00000000-0000-0000-0000-000000000000").status_code == 404
    listing = client.get("/api/trips").get_json()["trips"]
    assert listing[0]["id"] == saved["id"]
    assert client.get(f"/api/trips/{saved['id']}").get_json()["trip"]["results"] == sample_results()
    assert client.get(f"/trips/{saved['id']}").status_code == 200
    assert client.get("/trips").status_code == 200
    assert client.delete(f"/api/trips/{saved['id']}").status_code == 400
    assert client.delete(f"/api/trips/{saved['id']}", headers={"X-CSRF-Token": token}).status_code == 200
    assert client.get(f"/api/trips/{saved['id']}").status_code == 404


def test_synchronous_plan_is_persisted_with_trip_id(client, monkeypatch):
    plan = sample_results()
    monkeypatch.setattr(app_module, "plan_trip", lambda user_input: plan)
    token = csrf_token(client)
    response = client.post("/plan", data={
        "csrf_token": token, "destination": "Goa", "origin": "Pune", "duration_days": "2",
        "travel_dates": "May", "budget_level": "budget", "travel_style": "solo",
        "interests": "food", "num_travelers": "2",
    })
    assert response.status_code == 200
    assert b"Trip saved to history" in response.data
    saved = database.list(client_user_id(client))
    assert len(saved) == 1
    assert saved[0]["destination"] == "Goa"


def test_database_failure_is_not_reported_as_saved(client, monkeypatch):
    plan = sample_results()
    monkeypatch.setattr(database, "create", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("private db detail")))
    result = app_module._persist_generated_plan({"destination": "Goa"}, plan, "failure-key", client_user_id(client))
    assert result["meta"]["persistence"]["status"] == "failed"
    assert "trip_id" not in result["meta"]["persistence"]
    assert "private db detail" not in json.dumps(result)


def test_sse_plan_persistence_exposes_id_in_done_event(client, monkeypatch):
    plan = sample_results()
    plan.update({"flights": {}, "hotels": {}, "budget": {}, "culture": {},
                 "feasibility": {"overall_feasibility": "high", "geographic_analysis": {"pins": []}}})
    calls = []
    def fake_plan(user_input, on_result=None):
        calls.append(1)
        for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            on_result(name, plan[name])
        return plan
    monkeypatch.setattr(app_module, "plan_trip", fake_plan)
    token = csrf_token(client)
    response = client.post("/plan-stream", data={
        "csrf_token": token, "destination": "Goa", "origin": "Pune", "duration_days": "2",
        "travel_dates": "May", "budget_level": "budget", "travel_style": "solo",
        "interests": "food", "num_travelers": "2",
    })
    assert response.status_code == 200
    body = client.get("/stream-events").get_data(as_text=True)
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    done = events[-1]
    assert done["agent"] == "done"
    trip_id = done["data"]["meta"]["persistence"]["trip_id"]
    assert database.get(trip_id, client_user_id(client)) is not None
    replay_body = client.get("/stream-events").get_data(as_text=True)
    replay_events = [json.loads(line[6:]) for line in replay_body.splitlines() if line.startswith("data: ")]
    assert replay_events[-1]["data"]["meta"]["persistence"]["trip_id"] == trip_id
    assert len(calls) == 1
    assert len(database.list(client_user_id(client))) == 1


def test_refinement_updates_existing_trip_without_creating_another(client, monkeypatch):
    user_id = client_user_id(client)
    saved = database.create(user_id, {"destination": "Goa", "origin": "Pune", "duration_days": 1,
                             "num_travelers": 2, "budget_level": "budget", "travel_style": "solo"},
                            sample_results())
    token = csrf_token(client)
    monkeypatch.setattr(app_module.itinerary_agent, "refine", lambda **kwargs: valid_itinerary())
    findings = {"road_routes_status": "unavailable", "pins": [], "days": []}
    monkeypatch.setattr(app_module, "analyze_geography_bounded", lambda *args: findings)
    monkeypatch.setattr(app_module.feasibility_agent, "run", lambda *args, **kwargs: {
        "overall_feasibility": "medium", "summary": "Review", "day_reviews": [], "suggestions": [],
    })
    response = client.post("/refine-itinerary", json={
        "trip_id": saved["id"], "destination": "Goa", "duration_days": 1, "travel_style": "solo",
        "feedback": "Make it relaxed", "itinerary": valid_itinerary(),
    }, headers={"X-CSRF-Token": token})
    assert response.status_code == 200
    assert response.get_json()["persistence"]["trip_id"] == saved["id"]
    assert len(database.list(user_id)) == 1
    assert database.get(saved["id"], user_id)["results"]["itinerary"] == valid_itinerary()


def test_refinement_database_failure_keeps_previous_trip_result(client, monkeypatch):
    user_id = client_user_id(client)
    saved = database.create(user_id, {"destination": "Goa", "origin": "Pune", "duration_days": 1,
                             "num_travelers": 2, "budget_level": "budget", "travel_style": "solo"},
                            sample_results())
    previous = database.get(saved["id"], user_id)["results"]
    token = csrf_token(client)
    monkeypatch.setattr(app_module.itinerary_agent, "refine", lambda **kwargs: valid_itinerary())
    monkeypatch.setattr(app_module, "analyze_geography_bounded", lambda *args: {
        "road_routes_status": "unavailable", "pins": [], "days": []})
    monkeypatch.setattr(app_module.feasibility_agent, "run", lambda *args, **kwargs: {
        "overall_feasibility": "medium", "summary": "Review", "day_reviews": [], "suggestions": []})
    monkeypatch.setattr(database, "update_results", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("db down")))
    response = client.post("/refine-itinerary", json={
        "trip_id": saved["id"], "destination": "Goa", "duration_days": 1, "travel_style": "solo",
        "feedback": "Make it relaxed", "itinerary": valid_itinerary(),
    }, headers={"X-CSRF-Token": token})
    assert response.status_code == 503
    assert database.get(saved["id"], user_id)["results"] == previous
