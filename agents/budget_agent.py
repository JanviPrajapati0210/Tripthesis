from agents.base import call_agent
from agents.budget_calculator import calculate_budget

SYSTEM_PROMPT = """
You are a travel budget estimation expert for an AI travel assistant.

Suggest realistic individual category estimate ranges and notes. Do not
calculate trip totals; Python calculates totals from your category ranges.
Always respond in valid JSON with this exact structure:

{
  "currency": "INR",
  "duration_days": 5,
  "budget_breakdown": {
    "flights": {"min": 3500, "max": 7000, "note": "Round trip economy"},
    "accommodation": {"min": 8000, "max": 25000, "note": "For full stay"},
    "food": {"min": 3000, "max": 8000, "note": "₹600-1600/day"},
    "local_transport": {"min": 1500, "max": 3000, "note": "Scooter or taxi"},
    "activities": {"min": 2000, "max": 5000, "note": "Entry fees, water sports"},
    "shopping_misc": {"min": 1000, "max": 5000, "note": "Souvenirs, toiletries"}
  },
  "total": {"budget_trip": 0, "comfortable_trip": 0, "luxury_trip": 0},
  "money_saving_tips": ["Eat at local shacks instead of tourist restaurants"]
}

Respond ONLY with JSON. No extra text before or after.
"""

def run(destination: str, duration_days: int, budget_level: str, num_travelers: int) -> dict:
    """
    Returns a detailed budget breakdown as a structured dict.
    """
    user_message = f"""
    Estimate the budget for this trip:
    - Destination: {destination}
    - Duration: {duration_days} days
    - Budget level preference: {budget_level}
    - Number of travelers: {num_travelers}
    
    Give a realistic, itemized cost breakdown in INR.
    """

    estimates = call_agent(SYSTEM_PROMPT, user_message, label="Budget")
    if "error" in estimates:
        return estimates
    try:
        return calculate_budget(estimates, duration_days, num_travelers)
    except ValueError:
        return {"error": "Budget agent returned invalid cost estimates.", "code": "invalid_budget_estimate"}
