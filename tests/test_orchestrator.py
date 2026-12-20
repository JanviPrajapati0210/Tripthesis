import time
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
    assert all(result[name] == {"ok": True} for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"))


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
    assert result["feasibility"] == {"reviewed": True}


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
