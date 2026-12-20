import json
from pathlib import Path

import pytest


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    from app import app
    from services.database import database
    old_url = database.url
    database.configure(f"sqlite:///{(tmp_path / 'stream-tests.sqlite3').as_posix()}")
    database.initialize()
    app.config.update(TESTING=True, SECRET_KEY="test-secret")
    user = database.create_user("stream@example.com", "Stream Test", "test-hash")
    test_client = app.test_client()
    with test_client.session_transaction() as current:
        current["user_id"] = user["id"]
    yield test_client
    database.configure(old_url)


def test_sse_streams_success_and_final_completion(client, monkeypatch):
    import app as app_module
    def fake_plan(user_input, on_result=None):
        names = ("flights", "hotels", "itinerary", "budget", "culture", "feasibility")
        result = {name: {"ok": True} for name in names}
        result["meta"] = {"destination": "Goa"}
        for name in names:
            on_result(name, result[name])
        return result
    monkeypatch.setattr(app_module, "plan_trip", fake_plan)
    monkeypatch.setattr(app_module, "geocode_places", lambda *args: [])
    with client.session_transaction() as session:
        session["user_input"] = {"destination": "Goa"}
    response = client.get("/stream-events")
    body = response.get_data(as_text=True)
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert any(e["agent"] == "flights" and e["data"]["ok"] for e in events)
    assert events[-1]["agent"] == "done"


def test_sse_streams_failed_agent_and_still_completes(client, monkeypatch):
    import app as app_module
    def fake_plan(user_input, on_result=None):
        result = {name: {"error": "agent failed"} if name == "hotels" else {"ok": True}
                  for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility")}
        result["meta"] = {"destination": "Goa"}
        for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            on_result(name, result[name])
        return result
    monkeypatch.setattr(app_module, "plan_trip", fake_plan)
    monkeypatch.setattr(app_module, "geocode_places", lambda *args: [])
    with client.session_transaction() as session:
        session["user_input"] = {"destination": "Goa"}
    body = client.get("/stream-events").get_data(as_text=True)
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert any(e["agent"] == "hotels" and e["data"]["error"] == "agent failed" for e in events)
    assert events[-1]["agent"] == "done"


def test_sse_reuses_feasibility_geography_for_compatible_map_event(client, monkeypatch):
    import app as app_module
    pins = [{"name": "Fort", "lat": 15.5, "lon": 73.8, "day": 1, "color": "#7c6aff"}]
    def fake_plan(user_input, on_result=None):
        result = {name: {"ok": True} for name in ("flights", "hotels", "itinerary", "budget", "culture")}
        result["feasibility"] = {
            "overall_feasibility": "high", "summary": "Looks reasonable.",
            "day_reviews": [], "suggestions": [],
            "geographic_analysis": {"pins": pins, "road_routes_status": "complete", "days": []},
            "geographic_warnings": [],
        }
        result["meta"] = {"destination": "Goa"}
        for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            on_result(name, result[name])
        return result
    monkeypatch.setattr(app_module, "plan_trip", fake_plan)
    monkeypatch.setattr(app_module, "geocode_places", lambda *args: pytest.fail("duplicate geocoding"))
    with client.session_transaction() as session:
        session["user_input"] = {"destination": "Goa"}

    body = client.get("/stream-events").get_data(as_text=True)
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    map_event = next(e for e in events if e["agent"] == "map")
    assert map_event == {"agent": "map", "data": {"pins": pins}}
    assert events[-1]["agent"] == "done"


def test_sse_actual_orchestration_preserves_partial_geography_and_event_order(client, monkeypatch):
    import app as app_module
    from agents import orchestrator
    pins = [{"name": "Old Goa", "lat": 15.5, "lon": 73.8, "day": 1, "color": "#7c6aff"}]
    findings = {
        "provider": "OSRM", "travel_mode": "driving", "road_routes_status": "partial",
        "pins": pins,
        "days": [{"day": 1, "requested_places": 2, "geocoded_places": 2,
                  "consecutive_straight_line_distances_km": [12.0],
                  "total_straight_line_distance_km": 12.0,
                  "road_route_legs": [{"origin": "Old Goa", "destination": "Beach",
                                       "status": "unavailable", "estimated_driving_duration_minutes": None}],
                  "total_road_distance_km": None,
                  "total_estimated_driving_duration_minutes": None,
                  "missing_or_unavailable": []}],
    }
    def ok(**kwargs):
        return {"ok": True}
    def itinerary(**kwargs):
        return {"itinerary": []}
    def review(**kwargs):
        return {"overall_feasibility": "medium", "summary": "Review the route.",
                "day_reviews": [], "suggestions": [],
                "geographic_analysis": kwargs["geographic_findings"],
                "geographic_warnings": ["Partial route information"]}

    monkeypatch.setattr(orchestrator.flights_agent, "run", ok)
    monkeypatch.setattr(orchestrator.hotels_agent, "run", ok)
    monkeypatch.setattr(orchestrator.itinerary_agent, "run", itinerary)
    monkeypatch.setattr(orchestrator.budget_agent, "run", ok)
    monkeypatch.setattr(orchestrator.culture_agent, "run", ok)
    monkeypatch.setattr(orchestrator.feasibility_agent, "run", review)
    monkeypatch.setattr(orchestrator, "analyze_itinerary", lambda *args: findings)
    monkeypatch.setattr(app_module, "geocode_places", lambda *args: pytest.fail("duplicate geographic analysis"))
    with client.session_transaction() as session:
        session["user_input"] = {"destination": "Goa", "duration_days": 1}

    body = client.get("/stream-events").get_data(as_text=True)
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    names = [event["agent"] for event in events]
    feasibility_event = next(event for event in events if event["agent"] == "feasibility")
    map_event = next(event for event in events if event["agent"] == "map")
    assert names.index("itinerary") < names.index("feasibility") < names.index("map") < names.index("done")
    assert feasibility_event["data"]["geographic_analysis"] == findings
    assert feasibility_event["data"]["geographic_warnings"] == ["Partial route information"]
    assert map_event["data"] == {"pins": pins}


def test_streaming_geographic_warnings_use_html_escaping():
    template = Path("templates/stream.html").read_text(encoding="utf-8")
    assert "function escapeGeographicText" in template
    assert "escapeGeographicText(w)" in template
    assert "day.total_road_distance_km == null ? 'Unavailable'" in template
