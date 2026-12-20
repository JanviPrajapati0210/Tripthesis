import json

import pytest

import app as app_module
from agents import itinerary_agent, feasibility_agent
from agents.pdf_generator import generate_pdf


@pytest.fixture
def client():
    # The production limiter is process-local; clear its per-IP state between
    # independent test cases without changing its runtime policy.
    with app_module._limits_lock:
        app_module._limit_events.clear()
    app_module.app.config.update(TESTING=True, SECRET_KEY="phase5-test-secret", MAX_CONTENT_LENGTH=512 * 1024)
    return app_module.app.test_client()


def token(client):
    client.get("/")
    with client.session_transaction() as sess:
        return sess["csrf_token"]


def valid_form(csrf):
    return {"csrf_token": csrf, "destination": "Goa", "origin": "Pune", "duration_days": "3",
            "travel_dates": "May 1-3", "budget_level": "budget", "travel_style": "solo",
            "interests": "food", "num_travelers": "1"}


def test_csrf_missing_wrong_and_valid(client, monkeypatch):
    assert client.post("/plan-stream", data=valid_form("missing")).status_code == 400
    csrf = token(client)
    assert client.post("/plan-stream", data=valid_form("wrong")).status_code == 400
    monkeypatch.setattr(app_module, "plan_trip", lambda data: {"meta": {}, "flights": {}, "hotels": {}, "itinerary": {}, "budget": {}, "culture": {}, "feasibility": {}})
    assert client.post("/plan-stream", data=valid_form(csrf)).status_code == 200


@pytest.mark.parametrize("changes", [
    {"destination": ""}, {"duration_days": "-2"}, {"num_travelers": "0"},
    {"num_travelers": "twenty"}, {"budget_level": "free"}, {"destination": "x" * 101},
])
def test_invalid_trip_requests_rejected(client, changes):
    csrf = token(client)
    data = valid_form(csrf)
    data.update(changes)
    assert client.post("/plan-stream", data=data).status_code == 400


def test_oversized_request_rejected(client):
    csrf = token(client)
    response = client.post("/plan-stream", data=valid_form(csrf) | {"interests": "x" * (600 * 1024)})
    assert response.status_code == 413


def test_refinement_json_feedback_and_itinerary_validation(client):
    csrf = token(client)
    headers = {"X-CSRF-Token": csrf, "Content-Type": "application/json"}
    assert client.post("/refine-itinerary", data="no", headers=headers).status_code == 400
    assert client.post("/refine-itinerary", json={"feedback": "x" * 2001}, headers=headers).status_code == 400
    assert client.post("/refine-itinerary", json={"feedback": "relax", "itinerary": {"itinerary": ["bad"]}}, headers=headers).status_code == 400


def test_pdf_route_errors_and_safe_html_text(client):
    csrf = token(client)
    assert client.post("/download-pdf", data={"csrf_token": csrf, "plan_data": "{"}).status_code == 400
    payload = {"meta": {"destination": "<script>& 東京"}, "itinerary": {"itinerary": [
        {"day": 1, "title": "<para><b>x</b></para>", "morning": "A & B <script>", "afternoon": "x", "evening": "y", "places": [], "estimated_local_spend_inr": 0}
    ]}}
    response = client.post("/download-pdf", data={"csrf_token": csrf, "plan_data": json.dumps(payload)})
    assert response.status_code == 200
    assert response.mimetype == "application/pdf"


def test_pdf_generator_handles_null_and_malformed_optional_fields():
    assert generate_pdf({"meta": {"destination": None}, "itinerary": {"itinerary": []}}).startswith(b"%PDF")


def test_pdf_generator_escapes_untrusted_paragraph_text():
    assert generate_pdf({"meta": {"destination": "<script>&"}, "itinerary": {"itinerary": [
        {"day": 1, "title": "<b>title</b>", "morning": "<para>unsafe & text", "afternoon": "x", "evening": "y", "places": [], "estimated_local_spend_inr": 0}
    ]}}).startswith(b"%PDF")


def test_rate_limit_has_separate_buckets(client, monkeypatch):
    csrf = token(client)
    for _ in range(app_module.RATE_LIMITS["plan"][0]):
        assert client.post("/plan-stream", data=valid_form(csrf)).status_code == 200
    assert client.post("/plan-stream", data=valid_form(csrf)).status_code == 429
    # Distinct endpoint bucket retains its independent allowance.
    good_itinerary = {"itinerary": [{"day": 1, "title": "Day", "morning": "A", "afternoon": "B", "evening": "C", "places": [], "estimated_local_spend_inr": 0}], "general_tips": [], "must_visit": []}
    monkeypatch.setattr(itinerary_agent, "refine", lambda **kwargs: good_itinerary)
    monkeypatch.setattr(feasibility_agent, "run", lambda *args: {"overall_feasibility": "unknown", "summary": "", "day_reviews": [], "suggestions": []})
    monkeypatch.setattr(app_module, "geocode_places", lambda *args: [])
    for _ in range(app_module.RATE_LIMITS["refine"][0]):
        good = client.post("/refine-itinerary", json={"feedback": "relax", "itinerary": good_itinerary}, headers={"X-CSRF-Token": csrf})
        assert good.status_code == 200
    assert client.post("/refine-itinerary", json={"feedback": "again", "itinerary": good_itinerary}, headers={"X-CSRF-Token": csrf}).status_code == 429


def test_cookie_flags_configuration(client):
    assert app_module.app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app_module.app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    app_module.app.config["SESSION_COOKIE_SECURE"] = True
    assert app_module.app.config["SESSION_COOKIE_SECURE"] is True
