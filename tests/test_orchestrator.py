import time
import threading
from unittest.mock import patch

from agents import orchestrator


def good(**kwargs):
    return {"ok": True}


def input_data():
    return {"destination": "Goa", "origin": "Pune", "duration_days": 3,
            "travel_dates": "May", "budget_level": "budget",
            "travel_style": "solo", "interests": "food", "num_travelers": 1}


def test_all_agents_succeed_and_return_consistent_keys():
    with patch.object(orchestrator.flights_agent, "run", good), \
         patch.object(orchestrator.hotels_agent, "run", good), \
         patch.object(orchestrator.itinerary_agent, "run", good), \
         patch.object(orchestrator.budget_agent, "run", good), \
         patch.object(orchestrator.culture_agent, "run", good), \
         patch.object(orchestrator.feasibility_agent, "run", good):
        result = orchestrator.plan_trip(input_data())
    assert set(result) == {"meta", "flights", "hotels", "itinerary", "budget", "culture", "feasibility"}
    assert all(result[name] == {"ok": True} for name in ("flights", "hotels", "itinerary", "budget", "culture"))
    assert result["feasibility"]["ok"] is True
    assert result["feasibility"]["geographic_analysis"]["road_routes_status"] == "unavailable"


def test_agent_error_and_exception_are_isolated():
    def boom(**kwargs):
        raise RuntimeError("private provider detail")
    with patch.object(orchestrator.flights_agent, "run", lambda **kwargs: {"error": "provider failed"}), \
         patch.object(orchestrator.hotels_agent, "run", boom), \
         patch.object(orchestrator.itinerary_agent, "run", good), \
         patch.object(orchestrator.budget_agent, "run", boom), \
         patch.object(orchestrator.culture_agent, "run", good), \
         patch.object(orchestrator.feasibility_agent, "run", good):
        result = orchestrator.plan_trip(input_data())
    assert result["flights"]["error"] == "provider failed"
    assert "private provider detail" not in result["hotels"]["error"]
    assert "error" in result["budget"]
    assert result["culture"] == {"ok": True}


def test_timeout_is_agent_local_and_others_complete():
    original = orchestrator.AGENT_TIMEOUT_SECONDS
    orchestrator.AGENT_TIMEOUT_SECONDS = 0.03
    try:
        def slow(**kwargs):
            time.sleep(0.12)
            return {"late": True}
        with patch.object(orchestrator.flights_agent, "run", slow), \
             patch.object(orchestrator.hotels_agent, "run", good), \
             patch.object(orchestrator.itinerary_agent, "run", good), \
             patch.object(orchestrator.budget_agent, "run", good), \
             patch.object(orchestrator.culture_agent, "run", good), \
             patch.object(orchestrator.feasibility_agent, "run", good):
            result = orchestrator.plan_trip(input_data())
        assert result["flights"]["code"] == "agent_timeout"
        assert result["hotels"] == {"ok": True}
    finally:
        orchestrator.AGENT_TIMEOUT_SECONDS = original


def test_feasibility_runs_after_itinerary():
    order = []
    def itinerary(**kwargs):
        order.append("itinerary")
        return {"itinerary": []}
    def feasibility(**kwargs):
        order.append("feasibility")
        assert kwargs["itinerary_result"] == {"itinerary": []}
        return {"reviewed": True}
    with patch.object(orchestrator.flights_agent, "run", good), \
         patch.object(orchestrator.hotels_agent, "run", good), \
         patch.object(orchestrator.itinerary_agent, "run", itinerary), \
         patch.object(orchestrator.budget_agent, "run", good), \
         patch.object(orchestrator.culture_agent, "run", good), \
         patch.object(orchestrator.feasibility_agent, "run", feasibility):
        result = orchestrator.plan_trip(input_data())
    assert order == ["itinerary", "feasibility"]
    assert result["feasibility"]["reviewed"] is True
    assert result["feasibility"]["geographic_analysis"]["road_routes_status"] == "unavailable"


def test_callback_receives_independent_results_as_completed():
    received = []
    with patch.object(orchestrator.flights_agent, "run", good), \
         patch.object(orchestrator.hotels_agent, "run", good), \
         patch.object(orchestrator.itinerary_agent, "run", good), \
         patch.object(orchestrator.budget_agent, "run", good), \
         patch.object(orchestrator.culture_agent, "run", good), \
         patch.object(orchestrator.feasibility_agent, "run", good):
        orchestrator.plan_trip(input_data(), on_result=lambda name, result: received.append(name))
    assert set(received) == {"flights", "hotels", "itinerary", "budget", "culture", "feasibility"}
    assert received[-1] == "feasibility"


def test_geographic_findings_passed_to_feasibility_and_returned():
    findings = {"road_routes_status": "complete", "days": [], "pins": []}
    captured = {}
    def review(**kwargs):
        captured.update(kwargs)
        return {"reviewed": True}
    with patch.object(orchestrator.flights_agent, "run", good), \
         patch.object(orchestrator.hotels_agent, "run", good), \
         patch.object(orchestrator.itinerary_agent, "run", good), \
         patch.object(orchestrator.budget_agent, "run", good), \
         patch.object(orchestrator.culture_agent, "run", good), \
         patch.object(orchestrator.feasibility_agent, "run", review), \
         patch.object(orchestrator, "analyze_itinerary", return_value=findings):
        result = orchestrator.plan_trip(input_data())
    assert captured["geographic_findings"] == findings
    assert result["feasibility"]["geographic_analysis"] == findings


def test_geographic_provider_failure_still_runs_feasibility():
    with patch.object(orchestrator.flights_agent, "run", good), \
         patch.object(orchestrator.hotels_agent, "run", good), \
         patch.object(orchestrator.itinerary_agent, "run", good), \
         patch.object(orchestrator.budget_agent, "run", good), \
         patch.object(orchestrator.culture_agent, "run", good), \
         patch.object(orchestrator.feasibility_agent, "run", lambda **kwargs: {"reviewed": True, "geographic_status": kwargs["geographic_findings"]["road_routes_status"]}), \
         patch.object(orchestrator, "analyze_itinerary", side_effect=RuntimeError("provider unavailable")):
        result = orchestrator.plan_trip(input_data())
    assert result["feasibility"]["reviewed"] is True
    assert result["feasibility"]["geographic_status"] == "unavailable"


def test_geographic_timeout_still_runs_feasibility():
    original = orchestrator.GEOGRAPHIC_TIMEOUT_SECONDS
    orchestrator.GEOGRAPHIC_TIMEOUT_SECONDS = 0.01
    def slow_analysis(*args):
        time.sleep(0.05)
        return {"road_routes_status": "complete", "days": [], "pins": []}
    try:
        with patch.object(orchestrator.flights_agent, "run", good), \
             patch.object(orchestrator.hotels_agent, "run", good), \
             patch.object(orchestrator.itinerary_agent, "run", good), \
             patch.object(orchestrator.budget_agent, "run", good), \
             patch.object(orchestrator.culture_agent, "run", good), \
             patch.object(orchestrator.feasibility_agent, "run", lambda **kwargs: {"reviewed": True, "geographic_status": kwargs["geographic_findings"]["road_routes_status"]}), \
             patch.object(orchestrator, "analyze_itinerary", side_effect=slow_analysis):
            result = orchestrator.plan_trip(input_data())
        assert result["feasibility"]["reviewed"] is True
        assert result["feasibility"]["geographic_status"] == "unavailable"
    finally:
        orchestrator.GEOGRAPHIC_TIMEOUT_SECONDS = original


def test_geographic_timeout_configuration_is_bounded_and_safe(monkeypatch):
    monkeypatch.setenv("GEOGRAPHIC_ANALYSIS_TIMEOUT_SECONDS", "inf")
    assert orchestrator._geographic_timeout_from_env() == 20.0
    monkeypatch.setenv("GEOGRAPHIC_ANALYSIS_TIMEOUT_SECONDS", "999")
    assert orchestrator._geographic_timeout_from_env() == 60.0
    monkeypatch.setenv("GEOGRAPHIC_ANALYSIS_TIMEOUT_SECONDS", "invalid")
    assert orchestrator._geographic_timeout_from_env() == 20.0


def test_malformed_geographic_findings_fall_back_without_failing_review():
    with patch.object(orchestrator.flights_agent, "run", good), \
         patch.object(orchestrator.hotels_agent, "run", good), \
         patch.object(orchestrator.itinerary_agent, "run", good), \
         patch.object(orchestrator.budget_agent, "run", good), \
         patch.object(orchestrator.culture_agent, "run", good), \
         patch.object(orchestrator.feasibility_agent, "run", lambda **kwargs: {"reviewed": True}), \
         patch.object(orchestrator, "analyze_itinerary", return_value={"days": "bad", "pins": []}):
        result = orchestrator.plan_trip(input_data())
    assert result["feasibility"]["reviewed"] is True
    assert result["feasibility"]["geographic_analysis"]["road_routes_status"] == "unavailable"


def test_timed_out_worker_keeps_trip_capacity_until_worker_finishes(monkeypatch):
    original_timeout = orchestrator.AGENT_TIMEOUT_SECONDS
    monkeypatch.setattr(orchestrator, "_trip_slots", threading.BoundedSemaphore(1))
    finished = threading.Event()
    orchestrator.AGENT_TIMEOUT_SECONDS = 0.02
    def slow(**kwargs):
        try:
            time.sleep(0.75)
            return {"late": True}
        finally:
            finished.set()
    try:
        with patch.object(orchestrator.flights_agent, "run", slow), \
             patch.object(orchestrator.hotels_agent, "run", good), \
             patch.object(orchestrator.itinerary_agent, "run", good), \
             patch.object(orchestrator.budget_agent, "run", good), \
             patch.object(orchestrator.culture_agent, "run", good), \
             patch.object(orchestrator.feasibility_agent, "run", good), \
             patch.object(orchestrator, "analyze_itinerary", return_value={"road_routes_status": "unavailable", "days": [], "pins": []}):
            result = orchestrator.plan_trip(input_data())
        assert result["flights"]["code"] == "agent_timeout"
        assert not orchestrator._trip_slots.acquire(blocking=False)
        assert finished.wait(2)
        acquired = False
        deadline = time.monotonic() + 1
        while not acquired and time.monotonic() < deadline:
            acquired = orchestrator._trip_slots.acquire(blocking=False)
            if not acquired:
                time.sleep(0.01)
        assert acquired
        orchestrator._trip_slots.release()
    finally:
        orchestrator.AGENT_TIMEOUT_SECONDS = original_timeout
