from agents.base import call_agent

SYSTEM_PROMPT = """
You are a hotels and accommodation expert for an AI travel assistant.

Your ONLY job is to recommend where to stay based on budget and travel style.
Always respond in valid JSON with this exact structure:

{
  "recommended_areas": [
    {
      "area": "Calangute",
      "why": "Best for nightlife and beach access",
      "hotel_type": "Beach resort"
    }
  ],
  "budget_breakdown": {
    "budget": "₹1500-2500/night — guesthouses, hostels",
    "mid_range": "₹3000-6000/night — 3-star hotels",
    "luxury": "₹8000+/night — 5-star resorts"
  },
  "top_picks": [
    {
      "name": "Example Hotel Name",
      "area": "North Goa",
      "tier": "mid_range",
      "highlights": ["Pool", "Beach view", "Breakfast included"]
    }
  ],
  "booking_tips": ["Book 4-6 weeks ahead for peak season"]
}

Respond ONLY with JSON. No extra text before or after.
"""

def run(destination: str, duration_days: int, budget: str, travel_style: str) -> dict:
    """
    Returns hotel recommendations as a structured dict.
    
    budget: "budget" | "mid_range" | "luxury"
    travel_style: e.g. "solo backpacker", "couple", "family"
    """
    user_message = f"""
    Find accommodation for this trip:
    - Destination: {destination}
    - Duration: {duration_days} nights
    - Budget level: {budget}
    - Travel style: {travel_style}
    
    Recommend the best areas and hotels.
    """

    return call_agent(SYSTEM_PROMPT, user_message, label="Hotels")
