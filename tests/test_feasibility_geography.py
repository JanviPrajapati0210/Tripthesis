from unittest.mock import patch

from agents import feasibility_agent


def valid_itinerary():
    return {
        "itinerary": [{
            "day": 1,
            "morning": "Visit the fort",
            "afternoon": "Explore the market",
            "evening": "Dinner",
            "places": ["Fort", "Market"],
            "title": "Old Goa",
            "estimated_local_spend_inr": 1000,
        }],
        "general_tips": [],
        "must_visit": [],
    }


def test_reviewer_receives_incomplete_findings_and_keeps_them_in_result():
    findings = {
        "road_routes_status": "partial",
        "days": [{
            "day": 1,
            "missing_or_unavailable": ["Market"],
            "road_route_legs": [{"origin": "Fort", "destination": "Market", "status": "unavailable"}],
        }],
    }
    with patch.object(feasibility_agent, "call_agent", return_value={
        "overall_feasibility": "medium", "summary": "Review the route.",
        "day_reviews": [], "suggestions": [],
    }) as call:
        result = feasibility_agent.run("Goa", valid_itinerary(), "solo", findings)

    assert "Geographic findings" in call.call_args.args[1]
    assert result["geographic_analysis"] == findings
    assert any("partial" in warning.lower() for warning in result["geographic_warnings"])
    assert any("Market" in warning for warning in result["geographic_warnings"])


def test_reviewer_can_return_qualitative_result_when_geography_unavailable():
    unavailable = {"road_routes_status": "unavailable", "days": []}
    with patch.object(feasibility_agent, "call_agent", return_value={
        "overall_feasibility": "high", "summary": "Pacing looks reasonable.",
        "day_reviews": [], "suggestions": [],
    }):
        result = feasibility_agent.run("Goa", valid_itinerary(), "solo", unavailable)

    assert result["overall_feasibility"] == "high"
    assert result["geographic_analysis"] == unavailable
    assert "unavailable" in result["geographic_warnings"][0].lower()


def test_long_route_warning_uses_cautious_language():
    findings = {"road_routes_status": "complete", "days": [{
        "day": 2,
        "missing_or_unavailable": [],
        "road_route_legs": [{
            "origin": "A", "destination": "B", "status": "success",
            "estimated_driving_duration_minutes": 140,
        }],
    }]}
    warnings = feasibility_agent.geographic_warnings(findings)
    assert len(warnings) == 1
    assert "potentially impractical" in warnings[0]
