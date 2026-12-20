"""Deterministic arithmetic for explicitly estimated trip budget ranges."""
from math import isfinite

from pydantic import ValidationError

from agents.schemas import BudgetResponse


def _amount(value, field):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a nonnegative number or null")
    if not isfinite(value) or value < 0 or int(value) != value:
        raise ValueError(f"{field} must be a finite nonnegative whole number")
    return int(value)


def calculate_budget(llm_estimates: dict, duration_days: int, num_travelers: int) -> dict:
    """Replace model totals with range sums; values remain estimates, not quotes.

    Each supplied category min/max is treated as an aggregate trip amount for
    all travelers (matching the current prompt's full-trip examples). Missing
    bounds remain null. A total is null when any category is missing a bound.
    Per-person values are total divided by traveler count, rounded up to INR.
    """
    if isinstance(num_travelers, bool) or not isinstance(num_travelers, int) or not 1 <= num_travelers <= 20:
        raise ValueError("num_travelers must be an integer from 1 to 20")
    if isinstance(duration_days, bool) or not isinstance(duration_days, int) or not 1 <= duration_days <= 30:
        raise ValueError("duration_days must be an integer from 1 to 30")
    source = dict(llm_estimates)
    try:
        parsed = BudgetResponse.model_validate({
            "currency": source.get("currency", "INR"),
            "duration_days": source.get("duration_days", duration_days),
            "budget_breakdown": source.get("budget_breakdown"),
            "total": {"budget_trip": 0, "comfortable_trip": 0, "luxury_trip": 0},
            "money_saving_tips": source.get("money_saving_tips", []),
            "travelers": num_travelers,
            "per_person": {"budget_trip": 0, "comfortable_trip": 0, "luxury_trip": 0},
            "estimate_status": "complete", "verified": False,
        })
    except ValidationError as exc:
        raise ValueError("Budget estimates have invalid fields or values") from exc
    bounds = {"min": [], "max": []}
    for category, estimate in parsed.budget_breakdown.items():
        for bound in ("min", "max"):
            value = _amount(getattr(estimate, bound), f"{category}.{bound}")
            bounds[bound].append(value)
    totals = {}
    per_person = {}
    missing = False
    for key, bound in (("budget_trip", "min"), ("comfortable_trip", "max"), ("luxury_trip", "max")):
        values = bounds[bound]
        total = None if any(value is None for value in values) else sum(values)
        totals[key] = total
        per_person[key] = None if total is None else (total + num_travelers - 1) // num_travelers
        missing = missing or total is None
    result = parsed.model_dump(mode="json")
    result["total"] = totals
    result["per_person"] = per_person
    result["travelers"] = num_travelers
    result["duration_days"] = duration_days
    result["estimate_status"] = "partial" if missing else "complete"
    result["verified"] = False
    result["cost_basis"] = "LLM-generated estimates; not provider-verified prices"
    return result
