"""
feasibility_agent.py

--- CONCEPT: Agent-reviews-agent ---
Every other agent in this system generates content in isolation — the
itinerary agent has no idea if the places it lists are actually near
each other, or if it's cramming too much into one day.

This agent's ONLY job is to read the itinerary agent's output and
critique it: flag days that are geographically scattered, overpacked,
or logically inconsistent. This is what makes the system "multi-agent"
in a meaningful sense — not just 5 agents that never see each other's
output, but one agent whose entire job is to reason about another
agent's result.
"""

from agents.base import call_agent
from agents.schemas import ItineraryResponse
import json

SYSTEM_PROMPT = """
You are a travel-feasibility reviewer for an AI travel assistant.

You will be given a day-by-day itinerary (as JSON) that another agent
already generated. Your ONLY job is to critically review it — you do
NOT rewrite the itinerary, you only assess it.

Check for:
- Geographic feasibility: are the places listed for a single day
  realistically close enough to visit in one day, given the destination?
- Pacing: is any day overpacked (too many activities) or too sparse for
  the stated travel style?
- Logical consistency: do the morning/afternoon/evening activities make
  sense in sequence (e.g. not scheduling a sunset activity in the
  morning slot)?
- Realistic time budget: does the day's activities fit in a reasonable
  waking day (roughly 8am-10pm) without being rushed?

Always respond in valid JSON with this exact structure:

{
  "overall_feasibility": "high" | "medium" | "low",
  "summary": "One or two sentence overall verdict.",
  "day_reviews": [
    {
      "day": 1,
      "status": "ok" | "minor_issue" | "flagged",
      "note": "Short explanation. If status is 'ok', a brief confirmation is enough."
    }
  ],
  "suggestions": ["Actionable suggestion 1", "Actionable suggestion 2"]
}

Be honest and specific — if everything looks fine, say so plainly rather
than inventing issues. Respond ONLY with JSON. No extra text before or after.
"""


def run(destination: str, itinerary_result: dict, travel_style: str,
        geographic_findings: dict | None = None) -> dict:
    """
    Reviews an already-generated itinerary for feasibility issues.

    itinerary_result: the dict returned by itinerary_agent.run() —
    must contain an "itinerary" list to be reviewable.
    """
    if not itinerary_result or "error" in itinerary_result or not itinerary_result.get("itinerary"):
        findings = geographic_findings or {
            "provider": "OSRM", "travel_mode": "driving", "road_routes_status": "unavailable",
            "unavailable_reason": "Geographic analysis was unavailable.", "days": [],
        }
        return {
            "overall_feasibility": "unknown",
            "summary": "No itinerary was available to review.",
            "day_reviews": [],
            "suggestions": [],
            "geographic_analysis": findings,
            "geographic_warnings": geographic_warnings(findings),
        }

    # Internal callers such as refinement can pass a dictionary directly.
    # Validate it before using it as context for another model call.
    try:
        itinerary_result = ItineraryResponse.model_validate(itinerary_result).model_dump(mode="json")
    except Exception:
        return {
            "overall_feasibility": "unknown",
            "summary": "The itinerary was invalid and could not be reviewed.",
            "day_reviews": [],
            "suggestions": [],
            "error": "Itinerary data was invalid.",
            "code": "invalid_agent_input",
        }

    geographic_findings = geographic_findings or {
        "provider": "OSRM", "travel_mode": "driving", "road_routes_status": "unavailable",
        "unavailable_reason": "Geographic analysis was unavailable or exceeded its deadline.",
        "days": [],
    }
    user_message = f"""
    Review this {destination} itinerary for a {travel_style} trip:

    {json.dumps(itinerary_result, indent=2)}

    Geographic findings (road distance and estimated driving duration are estimates;
    straight-line distances are not road distances; no traffic or activity duration
    information is available):
    {json.dumps(geographic_findings, indent=2)}

    Assess feasibility day by day.
    Treat incomplete or unavailable findings as uncertainty. Do not call a day
    impossible solely from a high estimated driving duration. Add concise
    geographic warnings for long legs, missing locations, partial routing, or
    unavailable analysis, using cautious language.
    """

    result = call_agent(SYSTEM_PROMPT, user_message, label="Feasibility")
    if "error" in result:
        return result
    result["geographic_analysis"] = geographic_findings
    result["geographic_warnings"] = geographic_warnings(geographic_findings)
    return result


def geographic_warnings(findings: dict) -> list[str]:
    """Create deterministic, cautious warnings from provider statuses and metrics."""
    warnings = []
    status = findings.get("road_routes_status", "unavailable")
    if status == "unavailable":
        warnings.append("Geographic route data is unavailable; review travel between places manually.")
    elif status == "partial":
        warnings.append("Route information is partial; some legs or locations could not be assessed.")
    for day in findings.get("days", []):
        number = day.get("day", "?")
        for location in day.get("missing_or_unavailable", []):
            warnings.append(f"Day {number}: location '{location}' could not be fully geocoded; review its placement.")
        for leg in day.get("road_route_legs", []):
            if leg.get("status") != "success":
                warnings.append(f"Day {number}: route from '{leg.get('origin', '?')}' to '{leg.get('destination', '?')}' is {leg.get('status', 'unavailable')}; review this leg.")
            elif leg.get("estimated_driving_duration_minutes", 0) >= 120:
                warnings.append(f"Day {number}: the estimated drive from '{leg.get('origin')}' to '{leg.get('destination')}' is lengthy and may be potentially impractical; review the schedule.")
    return warnings
