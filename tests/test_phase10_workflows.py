import json

import pytest

import app as app_module
from agents import feasibility_agent, itinerary_agent
from services.database import database


@pytest.fixture
def workflow_client(tmp_path):
    old_url = database.url
    database.configure(f"sqlite:///{(tmp_path / 'phase10-workflows.sqlite3').as_posix()}")
    database.initialize()
    app_module.app.config.update(TESTING=True, SECRET_KEY="phase10-workflow-test")
    with app_module._limits_lock:
        app_module._limit_events.clear()
    client = app_module.app.test_client()
    yield client
    database.configure(old_url)


def _csrf(client):
    client.get("/")
    with client.session_transaction() as current:
        return current["csrf_token"]


def _valid_itinerary(title="Day one"):
    return {
        "itinerary": [{"day": 1, "title": title, "morning": "Visit the fort",
                       "afternoon": "Lunch by the harbour", "evening": "Walk the old town",
                       "places": ["Old Fort"], "estimated_local_spend_inr": 0}],
        "general_tips": [], "must_visit": ["Old Fort"],
    }


def _plan():
    return {
        "meta": {"destination": "Goa", "origin": "Pune", "travel_dates": "May",
                 "duration_days": 1, "num_travelers": 2, "budget_level": "budget",
                 "travel_style": "couple"},
        "flights": {"suggested_routes": [], "best_time_to_book": "Compare options",
                    "airlines": [], "travel_tips": []},
        "hotels": {"recommended_areas": [], "budget_breakdown": {}, "top_picks": [], "booking_tips": []},
        "itinerary": _valid_itinerary(),
        "feasibility": {"overall_feasibility": "medium", "summary": "Review local distances.",
                        "day_reviews": [], "suggestions": [], "geographic_warnings": [],
                        "geographic_analysis": {"provider": "OSRM", "road_routes_status": "complete",
                            "pins": [{"name": "Old Fort", "lat": 15.5, "lon": 73.8,
                                      "day": 1, "color": "#7c6aff"}], "days": []}},
        "budget": {"currency": "INR", "budget_breakdown": {"activities": {"min": 0, "max": 0, "note": "estimate"}},
                   "total": {"budget_trip": 0, "comfortable_trip": 0, "luxury_trip": 0},
                   "per_person": {"budget_trip": 0, "comfortable_trip": 0, "luxury_trip": 0},
                   "estimate_status": "complete", "money_saving_tips": []},
        "culture": {"must_try_food": [], "cultural_tips": [], "hidden_gems": [], "things_to_avoid": []},
    }


def test_new_user_stream_history_refine_and_pdf_workflow(workflow_client, monkeypatch):
    client = workflow_client
    token = _csrf(client)
    registration = client.post("/register", data={
        "csrf_token": token, "display_name": "Trip Tester", "email": "trip@example.com",
        "password": "trip-test-password-123",
    })
    assert registration.status_code == 302
    token = _csrf(client)

    plan = _plan()
    agent_names = ("flights", "hotels", "itinerary", "budget", "culture", "feasibility")

    def fake_plan(user_input, on_result=None):
        for name in agent_names:
            on_result(name, plan[name])
        return plan

    monkeypatch.setattr(app_module, "plan_trip", fake_plan)
    started = client.post("/plan-stream", data={
        "csrf_token": token, "destination": "Goa", "origin": "Pune", "duration_days": "1",
        "travel_dates": "May", "budget_level": "budget", "travel_style": "couple",
        "interests": "history", "num_travelers": "2",
    })
    assert started.status_code == 200
    assert b"Starting agents" in started.data

    raw_events = client.get("/stream-events").get_data(as_text=True)
    events = [json.loads(line[6:]) for line in raw_events.splitlines() if line.startswith("data: ")]
    assert [event["agent"] for event in events].count("done") == 1
    assert next(event for event in events if event["agent"] == "map")["data"]["pins"] == plan["feasibility"]["geographic_analysis"]["pins"]
    trip_id = events[-1]["data"]["meta"]["persistence"]["trip_id"]
    with client.session_transaction() as current:
        owner_id = current["user_id"]
    saved = database.get(trip_id, owner_id)
    assert saved is not None
    assert client.get("/trips").status_code == 200
    opened = client.get(f"/trips/{trip_id}")
    assert opened.status_code == 200
    assert b"Interactive Map" in opened.data
    assert b"Old Fort" in opened.data
    assert b"Estimated per person" in opened.data
    assert b"Refine this itinerary" in opened.data
    assert b"Download PDF" in opened.data

    revised = _valid_itinerary("A gentler day")
    monkeypatch.setattr(itinerary_agent, "refine", lambda **kwargs: revised)
    monkeypatch.setattr(app_module, "analyze_geography_bounded", lambda *args: plan["feasibility"]["geographic_analysis"])
    monkeypatch.setattr(feasibility_agent, "run", lambda *args, **kwargs: plan["feasibility"])
    response = client.post("/refine-itinerary", json={
        "trip_id": trip_id, "destination": "Goa", "duration_days": 1,
        "travel_style": "couple", "feedback": "Make the day gentler", "itinerary": plan["itinerary"],
    }, headers={"X-CSRF-Token": token})
    assert response.status_code == 200
    assert database.get(trip_id, saved["user_id"])["results"]["itinerary"] == revised
    assert len(database.list(saved["user_id"])) == 1

    token = _csrf(client)
    pdf = client.post("/download-pdf", data={
        "csrf_token": token, "plan_data": json.dumps(database.get(trip_id, saved["user_id"])["results"]),
    })
    assert pdf.status_code == 200
    assert pdf.mimetype == "application/pdf"
    assert pdf.data.startswith(b"%PDF")


def test_dashboard_has_valid_form_structure_and_accessible_duplicate_submit_guard(workflow_client):
    response = workflow_client.get("/")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert html.count("<form") == html.count("</form>")
    assert 'id="plan-form"' in html
    assert 'id="plan-status" role="status" aria-live="polite"' in html
    assert 'name="interests"' in html and "required" in html


def test_sse_orchestration_exception_returns_safe_errors_and_one_done(workflow_client, monkeypatch):
    user_id = database.create_user("stream-error@example.com", "Stream Error", "hash")["id"]
    with workflow_client.session_transaction() as current:
        current["user_id"] = user_id
        current["user_input"] = {"destination": "Goa", "origin": "Pune", "duration_days": 1,
                                 "travel_dates": "May", "travel_style": "couple", "num_travelers": 2,
                                 "budget_level": "budget"}
        current["planning_request_key"] = "stream-error-request"
    monkeypatch.setattr(app_module, "plan_trip", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("private provider detail")))
    body = workflow_client.get("/stream-events").get_data(as_text=True)
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert events[-1]["agent"] == "done"
    assert sum(event["agent"] == "done" for event in events) == 1
    assert {event["agent"] for event in events if event.get("data", {}).get("error")} == {
        "flights", "hotels", "itinerary", "budget", "culture", "feasibility",
    }
    assert "private provider detail" not in body


def test_result_template_escapes_hostile_map_and_llm_text(workflow_client):
    with workflow_client.session_transaction() as current:
        user_id = current.get("user_id")
    user_id = user_id or database.create_user("render@example.com", "Render Tester", "hash")["id"]
    with workflow_client.session_transaction() as current:
        current["user_id"] = user_id
    data = _plan()
    data["feasibility"]["geographic_analysis"]["pins"][0]["name"] = "<script>alert(1)</script>"
    data["culture"]["cultural_tips"] = ["<img src=x onerror=alert(1)>"]
    saved = database.create(user_id, data["meta"], data)
    response = workflow_client.get(f"/trips/{saved['id']}")
    assert response.status_code == 200
    assert b"\\u003cscript\\u003ealert(1)\\u003c/script\\u003e" in response.data
    assert b"&lt;img src=x onerror=alert(1)&gt;" in response.data
    assert b"<script>alert(1)</script>" not in response.data


def test_pdf_handles_markup_unicode_and_long_content_across_agent_sections():
    from agents.pdf_generator import generate_pdf, safe_text, budget_metric

    data = _plan()
    data["meta"]["destination"] = "Kochi <script> & Montréal 東京"
    data["flights"]["travel_tips"] = ["<b>Literal</b> & safe " + "long detail " * 120]
    data["hotels"]["recommended_areas"] = [{
        "area": "<para>Fort Kochi & waterfront</para>", "why": "Walkable & calm " * 80,
        "hotel_type": "Boutique",
    }]
    data["hotels"]["booking_tips"] = ["<script>not markup</script>"]
    data["itinerary"]["itinerary"][0]["morning"] = "See <b>literal markup</b> & murals — café stop ☕"
    data["itinerary"]["itinerary"][0]["places"] = ["Fort & Palace", "<para>Market</para>"]
    data["culture"]["must_try_food"] = [{
        "dish": "Dosa & chai", "description": "Unicode: Montréal 東京 • " + "long description " * 90,
        "where_to_try": "Market <b>lane</b>",
    }]
    data["culture"]["cultural_tips"] = ["<script>literal</script> & polite"]
    data["culture"]["hidden_gems"] = [{"place": "Museum <place>", "why": "Visit & read"}]
    data["culture"]["things_to_avoid"] = ["Avoid markup <x> & noise"]
    data["budget"]["money_saving_tips"] = ["Compare fares & avoid <script>promises</script>"]
    data["feasibility"]["geographic_warnings"] = ["Distance <estimate> & not traffic-aware"]

    pdf = generate_pdf(data)
    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 2000
    assert safe_text(None) == ""
    assert safe_text("a\x00b & <c>") == "ab &amp; &lt;c&gt;"
    assert budget_metric(None) == "Unavailable"
    assert budget_metric(0) == "INR 0"


def test_save_plan_persists_in_database_without_storing_trip_in_cookie(workflow_client):
    client = workflow_client
    user_id = database.create_user("save-plan@example.com", "Save Plan", "hash")["id"]
    with client.session_transaction() as current:
        current["user_id"] = user_id
        current["planning_request_key"] = "save-plan-key"
        current["user_input"] = {"destination": "Goa", "origin": "Pune", "duration_days": 1,
                                 "num_travelers": 2, "budget_level": "budget", "travel_style": "couple"}
    csrf = _csrf(client)
    response = client.post("/save-plan", json=_plan(), headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    trip_id = response.get_json()["trip_id"]
    assert database.get(trip_id, user_id) is not None
    with client.session_transaction() as current:
        assert "travel_plan" not in current


def test_pdf_saved_trip_id_is_scoped_to_authenticated_owner(workflow_client):
    client = workflow_client
    owner_a = database.create_user("pdf-a@example.com", "PDF A", "hash")["id"]
    owner_b = database.create_user("pdf-b@example.com", "PDF B", "hash")["id"]
    plan = _plan()
    saved_b = database.create(owner_b, plan["meta"], plan)
    plan["meta"]["persistence"] = {"status": "saved", "trip_id": saved_b["id"]}
    with client.session_transaction() as current:
        current["user_id"] = owner_a
    csrf = _csrf(client)
    response = client.post("/download-pdf", data={
        "csrf_token": csrf, "plan_data": json.dumps(plan),
    })
    assert response.status_code == 404
    assert response.get_json()["code"] == "trip_not_found"
