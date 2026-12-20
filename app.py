from flask import Flask, render_template, request, Response, session, jsonify, stream_with_context
from agents.orchestrator import plan_trip
from agents import itinerary_agent, feasibility_agent
import json
import os
import urllib.request
import urllib.parse
import time
import secrets
import threading
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=512 * 1024, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.getenv("FLASK_COOKIE_SECURE", "0") == "1")


def safe_int(value, default):
    """
    --- CONCEPT: Defensive parsing ---
    request.form.get() always returns a string (or None). Calling
    int() directly on it crashes the whole request with a 500 error
    if the field is empty, missing, or someone types non-numeric text.
    This helper falls back to a sane default instead of crashing.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default



app.secret_key = os.getenv("FLASK_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError(
        "FLASK_SECRET_KEY is not set. Add it to your .env file "
        "(generate one with: python -c \"import secrets; print(secrets.token_hex(32))\")"
    )

_limits_lock = threading.Lock()
_limit_events = {}
RATE_LIMITS = {"plan": (4, 3600), "refine": (10, 3600), "pdf": (20, 3600)}


def _limit(name, maximum=None, window=3600):
    if maximum is None:
        maximum, window = RATE_LIMITS[name]
    key = (name, request.remote_addr or "unknown")
    now = time.monotonic()
    with _limits_lock:
        events = [stamp for stamp in _limit_events.get(key, []) if now - stamp < window]
        if len(events) >= maximum:
            return False
        events.append(now)
        _limit_events[key] = events
    return True


def _trip_error(data):
    if not isinstance(data, dict):
        return "Invalid request body."
    for name, maximum in (("destination", 100), ("origin", 100), ("travel_dates", 80), ("interests", 300)):
        value = data.get(name)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
            return f"{name.replace('_', ' ').title()} is required and must be at most {maximum} characters."
    duration = safe_int(data.get("duration_days"), -1)
    travelers = safe_int(data.get("num_travelers"), -1)
    if not 1 <= duration <= 30:
        return "Duration must be a whole number from 1 to 30 days."
    if not 1 <= travelers <= 20:
        return "Traveler count must be a whole number from 1 to 20."
    if data.get("budget_level") not in {"budget", "mid_range", "luxury"}:
        return "Choose a valid budget level."
    if data.get("travel_style") not in {"solo", "couple", "family", "friends group"}:
        return "Choose a valid travel style."
    return None


@app.before_request
def csrf_guard():
    if request.method != "POST":
        return None
    expected = session.get("csrf_token")
    provided = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        return jsonify({"error": "Invalid or expired security token.", "code": "csrf_failed"}), 400


@app.context_processor
def csrf_template_value():
    session.setdefault("csrf_token", secrets.token_urlsafe(32))
    return {"csrf_token": session["csrf_token"]}


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/plan", methods=["POST"])
def plan():
    if not _limit("plan", 4):
        return jsonify({"error": "Trip planning limit reached. Try again later.", "code": "rate_limited"}), 429
    """Original non-streaming fallback route."""
    user_input = {
        "destination":   request.form.get("destination"),
        "origin":        request.form.get("origin"),
        "duration_days": request.form.get("duration_days"),
        "travel_dates":  request.form.get("travel_dates"),
        "budget_level":  request.form.get("budget_level"),
        "travel_style":  request.form.get("travel_style"),
        "interests":     request.form.get("interests"),
        "num_travelers": request.form.get("num_travelers"),
    }
    error = _trip_error(user_input)
    if error:
        return jsonify({"error": error, "code": "invalid_request"}), 400
    travel_plan = plan_trip(user_input)
    return render_template("result.html", plan=travel_plan)


@app.route("/plan-stream", methods=["POST"])
def plan_stream():
    if not _limit("plan", 4):
        return jsonify({"error": "Trip planning limit reached. Try again later.", "code": "rate_limited"}), 429
    """
    SSE entry point.
    Saves form data to session, renders stream.html immediately.
    stream.html then opens /stream-events to receive agent results live.
    """
    session["user_input"] = {
        "destination":   request.form.get("destination"),
        "origin":        request.form.get("origin"),
        "duration_days": request.form.get("duration_days"),
        "travel_dates":  request.form.get("travel_dates"),
        "budget_level":  request.form.get("budget_level"),
        "travel_style":  request.form.get("travel_style"),
        "interests":     request.form.get("interests"),
        "num_travelers": request.form.get("num_travelers"),
    }
    error = _trip_error(session["user_input"])
    if error:
        session.pop("user_input", None)
        return jsonify({"error": error, "code": "invalid_request"}), 400
    session.permanent = True
    return render_template("stream.html", user_input=session["user_input"])


@app.route("/stream-events")
def stream_events():
    """
    SSE generator — runs all 5 agents concurrently via a thread pool,
    yielding each result to the browser the moment it finishes.
    """
    user_input    = session.get("user_input", {})
    destination   = user_input.get("destination", "Goa")
    origin        = user_input.get("origin", "Mumbai")
    duration_days = safe_int(user_input.get("duration_days"), 5)
    travel_dates  = user_input.get("travel_dates", "December")
    budget_level  = user_input.get("budget_level", "mid_range")
    travel_style  = user_input.get("travel_style", "couple")
    interests     = user_input.get("interests", "beaches, food")
    num_travelers = safe_int(user_input.get("num_travelers"), 2)

    @stream_with_context
    def generate():
        def event(agent_name, data):
            payload = json.dumps({"agent": agent_name, "data": data})
            return f"data: {payload}\n\n"

        labels = {
            "flights":   "✈️ Flights agent working...",
            "hotels":    "🏨 Hotels agent working...",
            "itinerary": "🗓️ Itinerary agent building your days...",
            "budget":    "💰 Budget agent calculating costs...",
            "culture":   "🍛 Culture agent finding local tips...",
        }
        for msg in labels.values():
            yield event("status", {"message": msg})

        import queue
        import threading
        result_queue = queue.Queue()
        finished = threading.Event()
        collected = {}
        def run_orchestration():
            try:
                collected.update(plan_trip(user_input, on_result=lambda name, result: result_queue.put((name, result))))
            except Exception:
                app.logger.exception("Trip orchestration failed")
            finally:
                finished.set()

        worker = threading.Thread(target=run_orchestration, name="trip-orchestration", daemon=True)
        worker.start()
        try:
            emitted = set()
            while not finished.is_set() or not result_queue.empty():
                try:
                    agent_name, result = result_queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                collected[agent_name] = result
                emitted.add(agent_name)
                yield event(agent_name, result)
            travel_plan = collected
        except GeneratorExit:
            # The daemon worker may still finish provider requests. Its own
            # bounded pool and provider timeouts control those resources.
            raise
        except Exception:
            app.logger.exception("Trip orchestration failed")
            travel_plan = {"meta": {"destination": destination, "origin": origin,
                "duration_days": duration_days, "travel_dates": travel_dates,
                "travel_style": travel_style, "num_travelers": num_travelers,
                "budget_level": budget_level}}
        for agent_name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            if agent_name not in collected:
                collected[agent_name] = {"error": "Trip planning failed. Please retry."}
                yield event(agent_name, collected[agent_name])
        travel_plan = collected
        itinerary_result = travel_plan.get("itinerary", {})
        yield event("status", {"message": "🗺️ Mapping your itinerary places..."})
        map_pins = geocode_places(itinerary_result or {}, destination)
        yield event("map", {"pins": map_pins})

        yield event("done", {"meta": travel_plan.get("meta", {})})

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


def geocode_places(itinerary_result: dict, destination: str) -> list:
    """
    --- CONCEPT: Geocoding ---
    Geocoding = converting a place name (string) into coordinates (lat, lon).

    We use Nominatim — OpenStreetMap's free geocoding API.
    No API key needed. Rate limit: 1 request per second (we respect this).

    For each day in the itinerary, we take the places list and
    geocode each one, appending the destination name for accuracy
    (e.g. "Baga Beach, Goa" instead of just "Baga Beach").

    Returns a list of pin objects:
    [{ "name": "Baga Beach", "lat": 15.55, "lon": 73.75, "day": 1 }, ...]
    """
    pins = []
    days = itinerary_result.get("itinerary", [])

    
    DAY_COLORS = ["#7c6aff", "#1D9E75", "#f59e0b", "#ef4444",
                  "#06b6d4", "#ec4899", "#84cc16", "#4f16f9"]

    for day in days:
        day_num = day.get("day", 1)
        places  = day.get("places", [])
        color   = DAY_COLORS[(day_num - 1) % len(DAY_COLORS)]

        for place in places:
            
            query = f"{place}, {destination}"
            print(f"Searching: {query}")
            encoded = urllib.parse.quote(query)
            url = f"https://nominatim.openstreetmap.org/search?q={encoded}&format=json&limit=1"

            try:
                
                req = urllib.request.Request(url, headers={
                    "User-Agent": "AI-Travel-Planner/1.0"
                })
                with urllib.request.urlopen(req, timeout=5) as resp:
                    results = json.loads(resp.read().decode())
                    if results:
                        print(f"FOUND: {place}")
                        print(f"LAT: {results[0]['lat']}")
                        print(f"LON: {results[0]['lon']}")
                        print("-" * 50)

                        pins.append({
                            "name":  place,
                            "lat":   float(results[0]["lat"]),
                            "lon":   float(results[0]["lon"]),
                            "day":   day_num,
                            "color": color
                        })
            except Exception:
            
                pass

            
            time.sleep(1.1)

    return pins



@app.route("/save-plan", methods=["POST"])
def save_plan():
    """
    --- CONCEPT: Saving the plan for PDF export ---

    The travel plan is built piece by piece during streaming.
    JavaScript collects each agent's result as it arrives,
    then POSTs the full merged plan here when streaming is done.
    We store it in the session so /download-pdf can access it.

    Why not store it during streaming?
    The SSE generator runs in its own thread. Writing to session
    from inside a generator is unreliable. It's cleaner to let
    the frontend assemble the full plan and send it back.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or len(request.get_data()) > 256 * 1024:
        return jsonify({"error": "Invalid or oversized plan payload.", "code": "invalid_request"}), 400
    session["travel_plan"] = data
    return jsonify({"status": "saved"})

@app.route("/refine-itinerary", methods=["POST"])
def refine_itinerary():
    """
    --- CONCEPT: Targeted agent invocation ---
    Instead of regenerating the entire 6-agent plan when the user wants
    a small change, this route re-runs ONLY the itinerary agent (with
    their feedback as extra context), then re-checks feasibility on the
    updated itinerary and re-geocodes the map. Flights, hotels, budget,
    and culture are left completely untouched.
    """
    if not _limit("refine", 10):
        return jsonify({"error": "Refinement limit reached. Try again later.", "code": "rate_limited"}), 429
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A JSON request body is required.", "code": "invalid_request"}), 400

    destination        = data.get("destination", "Goa")
    duration_days      = safe_int(data.get("duration_days"), 5)
    travel_style        = data.get("travel_style", "couple")
    current_itinerary   = data.get("itinerary", {})
    feedback_value = data.get("feedback")
    if not isinstance(feedback_value, str) or len(feedback_value) > 2000:
        return jsonify({"error": "Feedback must be text of at most 2000 characters.", "code": "invalid_request"}), 400
    feedback = feedback_value.strip()

    if not feedback:
        return jsonify({"error": "Tell me what you'd like to change about the itinerary."}), 400

    if not isinstance(current_itinerary, dict) or not current_itinerary.get("itinerary"):
        return jsonify({"error": "No existing itinerary to refine yet."}), 400
    try:
        from agents.schemas import ItineraryResponse
        current_itinerary = ItineraryResponse.model_validate(current_itinerary).model_dump(mode="json")
    except Exception:
        return jsonify({"error": "The supplied itinerary is invalid.", "code": "invalid_itinerary"}), 400

    updated_itinerary = itinerary_agent.refine(
        destination=destination,
        duration_days=duration_days,
        travel_style=travel_style,
        current_itinerary=current_itinerary,
        feedback=feedback
    )

    if "error" in updated_itinerary:
        return jsonify({"error": updated_itinerary["error"]}), 502

    feasibility_result = feasibility_agent.run(destination, updated_itinerary, travel_style)
    map_pins = geocode_places(updated_itinerary, destination)

    return jsonify({
        "itinerary": updated_itinerary,
        "feasibility": feasibility_result,
        "map_pins": map_pins
    })

from agents.pdf_generator import generate_pdf
from flask import send_file

@app.route("/download-pdf", methods=["POST"])
def download_pdf():
    """
    --- CONCEPT: In-memory PDF download ---

    Receives the full travel_plan as JSON from the browser (posted via
    a hidden form after all agents finish), generates the PDF in memory
    using ReportLab, and sends it as a file download.

    No file is written to disk — generate_pdf() returns bytes,
    we wrap them in BytesIO, and Flask streams them to the browser.

    send_file() sets the correct Content-Type and Content-Disposition
    headers so the browser treats it as a download, not a page load.
    """
    from io import BytesIO

    
    if not _limit("pdf", 20):
        return jsonify({"error": "PDF download limit reached.", "code": "rate_limited"}), 429
    plan_json = request.form.get("plan_data", "{}")
    try:
        if len(plan_json) > 256 * 1024:
            raise ValueError("payload too large")
        travel_plan = json.loads(plan_json)
        if not isinstance(travel_plan, dict):
            raise ValueError("plan must be an object")
        if not isinstance(travel_plan.get("meta", {}), dict):
            raise ValueError("meta must be an object")
        for key in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            if key in travel_plan and not isinstance(travel_plan[key], dict):
                raise ValueError("agent result must be an object")
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid or oversized travel plan.", "code": "invalid_pdf_data"}), 400

    destination = travel_plan.get("meta", {}).get("destination", "trip")
    filename = f"travel-plan-{destination.lower().replace(' ', '-')}.pdf"

    try:
        pdf_bytes = generate_pdf(travel_plan)
    except Exception:
        app.logger.exception("PDF generation failed")
        return jsonify({"error": "Could not generate the PDF from this plan.", "code": "pdf_generation_failed"}), 400
    buffer = BytesIO(pdf_bytes)
    buffer.seek(0)

    return send_file(
        buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename
    )


if __name__ == "__main__":
    
    debug_mode = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug_mode, threaded=True)
