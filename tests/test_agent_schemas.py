import json
from types import SimpleNamespace
from unittest.mock import patch

from agents.base import call_agent
from agents.schemas import (
    BudgetResponse, CultureResponse, FeasibilityResponse, FlightsResponse,
    HotelsResponse, ItineraryResponse,
)


VALID = {
    "Flights": {"suggested_routes": [{"route": "A to B", "duration": "1h", "type": "Direct", "estimated_cost_inr": "1000-2000"}], "best_time_to_book": "Early", "airlines": ["Airline"], "travel_tips": []},
    "Hotels": {"recommended_areas": [{"area": "Central", "why": "Convenient", "hotel_type": "Hotel"}], "budget_breakdown": {"budget": "low", "mid_range": "mid", "luxury": "high"}, "top_picks": [{"name": "Example", "area": "Central", "tier": "mid_range", "highlights": []}], "booking_tips": []},
    "Itinerary": {"itinerary": [{"day": 1, "title": "Day", "morning": "Visit A", "afternoon": "Visit B", "evening": "Dinner", "places": ["A", "B"], "estimated_local_spend_inr": 0}], "general_tips": [], "must_visit": []},
    "Budget": {"currency": "INR", "duration_days": 1, "budget_breakdown": {"food": {"min": 0, "max": 0, "note": "estimate"}}, "total": {"budget_trip": 0, "comfortable_trip": 0, "luxury_trip": 0}, "money_saving_tips": []},
    "Culture": {"must_try_food": [], "cultural_tips": [], "local_phrases": [], "hidden_gems": [], "best_local_markets": [], "things_to_avoid": []},
    "Feasibility": {"overall_feasibility": "medium", "summary": "Review", "day_reviews": [{"day": 1, "status": "ok", "note": "Fine"}], "suggestions": []},
}


def test_all_six_schemas_accept_valid_public_shapes():
    models = [FlightsResponse, HotelsResponse, ItineraryResponse, BudgetResponse, CultureResponse, FeasibilityResponse]
    for model, label in zip(models, VALID):
        actual = model.model_validate(VALID[label]).model_dump(mode="json")
        assert all(actual[key] == value for key, value in VALID[label].items())


def test_schema_rejects_missing_fields_wrong_types_and_invalid_values():
    missing = dict(VALID["Flights"])
    del missing["airlines"]
    wrong_type = {**VALID["Itinerary"], "itinerary": "not a list"}
    bad_enum = {**VALID["Feasibility"], "overall_feasibility": "certain"}
    for model, data in ((FlightsResponse, missing), (ItineraryResponse, wrong_type), (FeasibilityResponse, bad_enum)):
        try:
            model.model_validate(data)
        except Exception:
            pass
        else:
            raise AssertionError(f"{model.__name__} accepted invalid response")


def test_call_agent_rejects_schema_invalid_json_without_returning_partial_data():
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"suggested_routes": []})))])
    with patch("agents.base.client") as client:
        client.chat.completions.create.return_value = response
        result = call_agent("prompt", "request", "Flights")
    assert result["code"] == "invalid_model_response"
    assert "error" in result
    assert "suggested_routes" not in result
    assert client.chat.completions.create.call_count == 2


def test_call_agent_returns_validated_response_shape():
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(VALID["Flights"])))])
    with patch("agents.base.client") as client:
        client.chat.completions.create.return_value = response
        result = call_agent("prompt", "request", "Flights")
    assert result == VALID["Flights"]
    assert client.chat.completions.create.call_count == 1


def test_feasibility_geographic_fields_are_optional_and_validated():
    base = VALID["Feasibility"]
    assert FeasibilityResponse.model_validate(base).geographic_warnings == []
    with_geo = {**base, "geographic_warnings": ["Potentially impractical route"],
                "geographic_analysis": {"road_routes_status": "partial"}}
    parsed = FeasibilityResponse.model_validate(with_geo)
    assert parsed.geographic_warnings == with_geo["geographic_warnings"]
    assert parsed.geographic_analysis == with_geo["geographic_analysis"]
