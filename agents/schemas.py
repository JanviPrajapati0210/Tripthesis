"""Validated response contracts for the six travel planning agents."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator


class ResponseModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class FlightRoute(ResponseModel):
    route: StrictStr = Field(min_length=1)
    duration: StrictStr = Field(min_length=1)
    type: StrictStr = Field(min_length=1)
    estimated_cost_inr: StrictStr = Field(min_length=1)


class FlightsResponse(ResponseModel):
    suggested_routes: list[FlightRoute]
    best_time_to_book: StrictStr
    airlines: list[StrictStr]
    travel_tips: list[StrictStr]


class HotelArea(ResponseModel):
    area: StrictStr = Field(min_length=1)
    why: StrictStr = Field(min_length=1)
    hotel_type: StrictStr = Field(min_length=1)


class HotelPick(ResponseModel):
    name: StrictStr = Field(min_length=1)
    area: StrictStr = Field(min_length=1)
    tier: Literal["budget", "mid_range", "luxury"]
    highlights: list[StrictStr]


class HotelBudgetBands(ResponseModel):
    budget: StrictStr
    mid_range: StrictStr
    luxury: StrictStr


class HotelsResponse(ResponseModel):
    recommended_areas: list[HotelArea]
    budget_breakdown: HotelBudgetBands
    top_picks: list[HotelPick]
    booking_tips: list[StrictStr]


class ItineraryDay(ResponseModel):
    day: StrictInt = Field(ge=1, le=30)
    title: StrictStr = Field(min_length=1)
    morning: StrictStr = Field(min_length=1)
    afternoon: StrictStr = Field(min_length=1)
    evening: StrictStr = Field(min_length=1)
    places: list[StrictStr]
    estimated_local_spend_inr: StrictInt = Field(ge=0)


class ItineraryResponse(ResponseModel):
    itinerary: list[ItineraryDay] = Field(min_length=1, max_length=30)
    general_tips: list[StrictStr]
    must_visit: list[StrictStr]

    @field_validator("itinerary")
    @classmethod
    def days_must_be_unique_and_sequential(cls, days):
        numbers = [day.day for day in days]
        if numbers != list(range(1, len(days) + 1)):
            raise ValueError("itinerary days must be sequential starting at 1")
        return days


class BudgetLine(ResponseModel):
    min: StrictInt | None = Field(ge=0)
    max: StrictInt | None = Field(ge=0)
    note: StrictStr

    @field_validator("max")
    @classmethod
    def max_not_less_than_min(cls, value, info):
        minimum = info.data.get("min")
        if value is not None and minimum is not None and value < minimum:
            raise ValueError("max must be greater than or equal to min")
        return value

    @field_validator("max")
    @classmethod
    def estimate_has_at_least_one_bound(cls, value, info):
        if value is None and info.data.get("min") is None:
            raise ValueError("at least one estimate bound must be provided")
        return value


class BudgetTotals(ResponseModel):
    budget_trip: StrictInt | None = Field(ge=0)
    comfortable_trip: StrictInt | None = Field(ge=0)
    luxury_trip: StrictInt | None = Field(ge=0)


class BudgetResponse(ResponseModel):
    currency: Literal["INR"]
    duration_days: StrictInt = Field(ge=1, le=30)
    budget_breakdown: dict[StrictStr, BudgetLine] = Field(min_length=1)
    total: BudgetTotals
    money_saving_tips: list[StrictStr]
    travelers: StrictInt = Field(default=1, ge=1, le=20)
    per_person: BudgetTotals = Field(default_factory=lambda: BudgetTotals(
        budget_trip=0, comfortable_trip=0, luxury_trip=0))
    estimate_status: Literal["complete", "partial"] = "complete"
    verified: Literal[False] = False


class BudgetEstimateResponse(ResponseModel):
    """LLM-only input: category ranges and explanatory notes, no trusted totals."""
    currency: Literal["INR"]
    duration_days: StrictInt = Field(ge=1, le=30)
    budget_breakdown: dict[StrictStr, BudgetLine] = Field(min_length=1)
    total: BudgetTotals | None = None
    money_saving_tips: list[StrictStr]


class FoodRecommendation(ResponseModel):
    dish: StrictStr = Field(min_length=1)
    description: StrictStr = Field(min_length=1)
    where_to_try: StrictStr = Field(min_length=1)


class LocalPhrase(ResponseModel):
    phrase: StrictStr = Field(min_length=1)
    meaning: StrictStr = Field(min_length=1)


class HiddenGem(ResponseModel):
    place: StrictStr = Field(min_length=1)
    why: StrictStr = Field(min_length=1)


class CultureResponse(ResponseModel):
    must_try_food: list[FoodRecommendation]
    cultural_tips: list[StrictStr]
    local_phrases: list[LocalPhrase]
    hidden_gems: list[HiddenGem]
    best_local_markets: list[StrictStr]
    things_to_avoid: list[StrictStr]


class FeasibilityDayReview(ResponseModel):
    day: StrictInt = Field(ge=1, le=30)
    status: Literal["ok", "minor_issue", "flagged"]
    note: StrictStr = Field(min_length=1)


class FeasibilityResponse(ResponseModel):
    overall_feasibility: Literal["high", "medium", "low", "unknown"]
    summary: StrictStr
    day_reviews: list[FeasibilityDayReview]
    suggestions: list[StrictStr]
    geographic_warnings: list[StrictStr] = Field(default_factory=list)
    geographic_analysis: dict | None = None


AGENT_RESPONSE_MODELS = {
    "Flights": FlightsResponse,
    "Hotels": HotelsResponse,
    "Itinerary": ItineraryResponse,
    "Itinerary Refinement": ItineraryResponse,
    "Budget": BudgetEstimateResponse,
    "Culture": CultureResponse,
    "Feasibility": FeasibilityResponse,
}


def validate_agent_response(label: str, payload: dict) -> dict:
    """Validate without changing the public dictionary-shaped response API."""
    model = AGENT_RESPONSE_MODELS.get(label)
    if model is None:
        return payload
    validated = model.model_validate(payload)
    return validated.model_dump(mode="json")
