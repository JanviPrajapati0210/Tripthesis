import json

import pytest


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    from app import app
    app.config.update(TESTING=True, SECRET_KEY="test-secret")
    return app.test_client()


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
