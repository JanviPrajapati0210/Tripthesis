from dotenv import load_dotenv
load_dotenv()

from flask import Flask, render_template, request, Response, session, jsonify, stream_with_context, redirect, url_for
from werkzeug.exceptions import HTTPException
from agents.orchestrator import plan_trip, analyze_geography_bounded
from agents import itinerary_agent, feasibility_agent
import json
import os
import urllib.request
import urllib.parse
import time
import secrets
import threading
import uuid
import re
import click
from functools import wraps
from datetime import timedelta
from services.geographic_service import analyze_itinerary
from services.database import database
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy.exc import IntegrityError

app = Flask(__name__)


def production_mode(environ=None):
    values = os.environ if environ is None else environ
    return values.get("APP_ENV", "").strip().casefold() == "production" or values.get("RENDER", "").casefold() == "true"


def application_settings(environ=None):
    values = os.environ if environ is None else environ
    is_production = production_mode(values)
    if is_production and values.get("FLASK_DEBUG", "0").casefold() in {"1", "true", "yes", "on"}:
        raise RuntimeError("FLASK_DEBUG must be disabled in production.")
    secret = values.get("FLASK_SECRET_KEY")
    if not secret or (is_production and len(secret) < 32):
        raise RuntimeError("A strong FLASK_SECRET_KEY is required (at least 32 characters in production).")
    if is_production:
        groq_key = values.get("GROQ_API_KEY", "")
        if not groq_key or groq_key.casefold().startswith("your-"):
            raise RuntimeError("GROQ_API_KEY is required in production for AI trip planning.")
        database_url = values.get("DATABASE_URL", "").lower()
        if not database_url.startswith(("postgresql://", "postgresql+psycopg://", "postgres://")):
            raise RuntimeError("Production requires DATABASE_URL for PostgreSQL; local SQLite is not durable on Render.")
    return {
        "SECRET_KEY": secret,
        "MAX_CONTENT_LENGTH": 512 * 1024,
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": is_production or values.get("FLASK_COOKIE_SECURE", "0") == "1",
        "PERMANENT_SESSION_LIFETIME": timedelta(hours=12),
        "SESSION_REFRESH_EACH_REQUEST": True,
        "DEBUG": False,
        "TESTING": False,
    }


app.config.update(application_settings())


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



def _persist_generated_plan(user_input, travel_plan, request_key=None, user_id=None):
    """Persist a completed plan and attach an explicit, safe persistence state."""
    if not isinstance(travel_plan, dict):
        return travel_plan
    meta = travel_plan.setdefault("meta", {})
    if not isinstance(meta, dict):
        meta = {}
        travel_plan["meta"] = meta
    itinerary = travel_plan.get("itinerary", {})
    if not isinstance(itinerary, dict) or itinerary.get("error"):
        meta["persistence"] = {"status": "not_saved", "message": "The itinerary was not available to save."}
        return travel_plan
    try:
        if not user_id:
            raise ValueError("authenticated user is required for trip persistence")
        saved = database.create(user_id, user_input, travel_plan, request_key=request_key)
        # On an idempotent retry, present the result already associated with the
        # request key so the client and stored record stay aligned.
        stored_results = saved.get("results")
        if isinstance(stored_results, dict):
            travel_plan.clear()
            travel_plan.update(stored_results)
            travel_plan.setdefault("meta", {})
        travel_plan["meta"]["persistence"] = {"status": "saved", "trip_id": saved["id"]}
    except Exception:
        app.logger.exception("Trip persistence failed")
        travel_plan["meta"]["persistence"] = {
            "status": "failed", "message": "This trip could not be saved. You can still use this plan for now."
        }
    return travel_plan


def _normalize_trip_id(value):
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return None


@app.cli.command("init-db")
def initialize_database_command():
    """Apply versioned database migrations for the configured database URL."""
    from alembic import command
    from alembic.config import Config

    migration_config = Config(os.path.join(os.path.dirname(__file__), "alembic.ini"))
    # Alembic's ConfigParser treats '%' specially; escape it when passing URLs.
    migration_config.set_main_option("sqlalchemy.url", database.url.replace("%", "%%"))
    command.upgrade(migration_config, "head")
    database.initialize()
    click.echo("Trip database migrations applied.")


@app.cli.command("assign-legacy-trips")
@click.option("--email", required=True, help="Existing account email to receive unowned legacy trips.")
def assign_legacy_trips_to_account(email):
    normalized_email = normalize_email(email)
    user = database.get_user_by_email_for_login(normalized_email) if normalized_email else None
    if not user:
        raise click.ClickException("No account found for that email.")
    count = database.assign_legacy_trips(user["id"])
    click.echo(f"Assigned {count} legacy trip(s) to {user['email']}.")

_limits_lock = threading.Lock()
_limit_events = {}
RATE_LIMITS = {"plan": (4, 3600), "refine": (10, 3600), "pdf": (20, 3600),
               "login": (5, 900), "register": (5, 3600)}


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
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    expected = session.get("csrf_token")
    provided = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        return jsonify({"error": "Invalid or expired security token.", "code": "csrf_failed"}), 400


@app.context_processor
def csrf_template_value():
    session.setdefault("csrf_token", secrets.token_urlsafe(32))
    current_user = None
    user_id = session.get("user_id")
    if user_id:
        try:
            current_user = database.get_user(user_id)
        except Exception:
            app.logger.exception("Could not load current user for template")
    return {"csrf_token": session["csrf_token"], "current_user": current_user}


@app.get("/health")
def health_check():
    """Application and database liveness check; external providers are optional."""
    try:
        database.check_connection()
    except Exception:
        app.logger.error("Health check database query failed", exc_info=True)
        return jsonify({"status": "unavailable", "components": {"database": "unavailable"}}), 503
    return jsonify({"status": "ok", "components": {"database": "ok"}}), 200


@app.errorhandler(Exception)
def safe_unhandled_error(error):
    """Keep unexpected exceptions out of client responses while preserving HTTP errors."""
    if isinstance(error, HTTPException):
        return error
    app.logger.error("Unhandled request error", exc_info=(type(error), error, error.__traceback__))
    if request.path in {"/stream-events"}:
        return jsonify({"error": "The request could not be completed.", "code": "internal_error"}), 500
    if request.path.startswith("/api/") or request.is_json:
        return jsonify({"error": "The request could not be completed.", "code": "internal_error"}), 500
    return render_template("error.html", message="The request could not be completed."), 500


def login_required(api=False):
    def decorate(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("user_id"):
                if api:
                    return jsonify({"error": "Authentication is required.", "code": "authentication_required"}), 401
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)
        return wrapped
    return decorate


def normalize_email(value):
    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold()
    if len(normalized) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized):
        return None
    return normalized


@app.route("/register", methods=["GET", "POST"])
def register():
    if session.get("user_id"):
        return redirect(url_for("trip_history"))
    if request.method == "GET":
        return render_template("register.html")
    if not _limit("register"):
        return render_template("register.html", error="Registration limit reached. Try again later."), 429
    display_name = request.form.get("display_name", "").strip()
    email = normalize_email(request.form.get("email"))
    password = request.form.get("password", "")
    if not 2 <= len(display_name) <= 80:
        return render_template("register.html", error="Name must be 2 to 80 characters.", display_name=display_name), 400
    if not email:
        return render_template("register.html", error="Enter a valid email address.", display_name=display_name), 400
    if not isinstance(password, str) or not 12 <= len(password) <= 128:
        return render_template("register.html", error="Password must be 12 to 128 characters.", display_name=display_name, email=email), 400
    try:
        if database.get_user_by_email_for_login(email):
            return render_template("register.html", error="An account with this email already exists.", display_name=display_name, email=email), 409
        user = database.create_user(email, display_name, generate_password_hash(password))
    except IntegrityError:
        return render_template("register.html", error="Unable to create this account. Try signing in if you already registered."), 409
    except Exception:
        app.logger.exception("Account registration failed")
        return render_template("register.html", error="Account registration is temporarily unavailable."), 503
    session.clear()
    session["user_id"] = user["id"]
    session.permanent = True
    return redirect(url_for("trip_history"))


_DUMMY_PASSWORD_HASH = generate_password_hash("not-a-real-tripthesis-password")


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id"):
        return redirect(url_for("trip_history"))
    if request.method == "GET":
        return render_template("login.html")
    if not _limit("login"):
        return render_template("login.html", error="Too many login attempts. Try again in 15 minutes."), 429
    email = normalize_email(request.form.get("email"))
    password = request.form.get("password", "")
    try:
        user = database.get_user_by_email_for_login(email) if email else None
        hash_to_check = user["password_hash"] if user else _DUMMY_PASSWORD_HASH
        valid_password = check_password_hash(hash_to_check, password if isinstance(password, str) else "")
    except Exception:
        app.logger.exception("Login verification failed")
        return render_template("login.html", error="Login is temporarily unavailable.", email=email or ""), 503
    if not user or not valid_password:
        return render_template("login.html", error="Email or password is incorrect.", email=email or ""), 401
    session.clear()
    session["user_id"] = user["id"]
    session.permanent = True
    return redirect(url_for("trip_history"))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/plan", methods=["POST"])
@login_required()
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
    travel_plan = _persist_generated_plan(user_input, travel_plan, request_key=uuid.uuid4().hex,
                                          user_id=session["user_id"])
    return render_template("result.html", plan=travel_plan)


@app.route("/plan-stream", methods=["POST"])
@login_required()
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
    session["planning_request_key"] = uuid.uuid4().hex
    session.permanent = True
    return render_template("stream.html", user_input=session["user_input"])


@app.route("/stream-events")
@login_required(api=True)
def stream_events():
    """
    SSE generator — runs all 5 agents concurrently via a thread pool,
    yielding each result to the browser the moment it finishes.
    """
    user_input    = session.get("user_input", {})
    user_id = session["user_id"]
    request_key = session.get("planning_request_key") or uuid.uuid4().hex
    session["planning_request_key"] = request_key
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

        try:
            existing_trip = database.get_by_request_key(request_key, user_id)
        except Exception:
            app.logger.exception("Could not check SSE request idempotency")
            existing_trip = None
        if existing_trip and isinstance(existing_trip.get("results"), dict):
            replay = existing_trip["results"]
            replay_meta = dict(replay.get("meta", {}))
            replay_meta["persistence"] = {"status": "saved", "trip_id": existing_trip["id"]}
            for agent_name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
                yield event(agent_name, replay.get(agent_name, {"error": "Saved agent result unavailable."}))
            yield event("map", {"pins": replay.get("feasibility", {}).get("geographic_analysis", {}).get("pins", [])})
            yield event("done", {"meta": replay_meta})
            return

        import queue
        import threading
        result_queue = queue.Queue()
        finished = threading.Event()
        collected = {}
        def run_orchestration():
            try:
                travel_plan = plan_trip(user_input, on_result=lambda name, result: result_queue.put((name, result)))
                collected.update(_persist_generated_plan(user_input, travel_plan,
                                                         request_key=request_key, user_id=user_id))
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
        feasibility = travel_plan.get("feasibility", {})
        geographic_analysis = feasibility.get("geographic_analysis") if isinstance(feasibility, dict) else None
        map_pins = geographic_analysis.get("pins", []) if isinstance(geographic_analysis, dict) else geocode_places(itinerary_result or {}, destination)
        yield event("map", {"pins": map_pins})

        yield event("done", {"meta": travel_plan.get("meta", {})})

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


def geocode_places(itinerary_result: dict, destination: str) -> list:
    """Backward-compatible wrapper returning the established map pin list."""
    analysis = analyze_itinerary(itinerary_result, destination)
    failures = analysis["counts"]["not_found"] + analysis["counts"]["unavailable"]
    if failures:
        app.logger.info("Geocoding partial: found=%d not_found=%d unavailable=%d", analysis["counts"]["found"], analysis["counts"]["not_found"], analysis["counts"]["unavailable"])
    return analysis["pins"]


@app.route("/save-plan", methods=["POST"])
@login_required(api=True)
def save_plan():
    """Persist a completed browser-assembled plan without putting it in a cookie."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or len(request.get_data()) > 256 * 1024:
        return jsonify({"error": "Invalid or oversized plan payload.", "code": "invalid_request"}), 400
    meta = data.get("meta")
    if not isinstance(meta, dict) or not isinstance(data.get("itinerary"), dict):
        return jsonify({"error": "A valid completed trip plan is required.", "code": "invalid_request"}), 400
    user_input = session.get("user_input") or {
        "destination": meta.get("destination"), "origin": meta.get("origin"),
        "duration_days": meta.get("duration_days"), "num_travelers": meta.get("num_travelers"),
        "budget_level": meta.get("budget_level"), "travel_style": meta.get("travel_style"),
    }
    if data["itinerary"].get("error"):
        return jsonify({"error": "The itinerary was not available to save.", "code": "invalid_request"}), 400
    persisted = _persist_generated_plan(
        user_input, data, request_key=session.get("planning_request_key"), user_id=session["user_id"]
    )
    persistence = persisted.get("meta", {}).get("persistence", {}) if isinstance(persisted, dict) else {}
    if persistence.get("status") != "saved":
        return jsonify({
            "error": persistence.get("message", "Trip storage is temporarily unavailable."),
            "code": "database_unavailable",
        }), 503
    return jsonify({"status": "saved", "trip_id": persistence["trip_id"]})


@app.route("/trips", methods=["GET"])
@login_required()
def trip_history():
    try:
        trips = database.list(session["user_id"], limit=100)
        return render_template("history.html", trips=trips, load_error=None)
    except Exception:
        app.logger.exception("Trip history could not be loaded")
        return render_template("history.html", trips=[], load_error="Trip history is temporarily unavailable."), 503


@app.route("/api/trips", methods=["GET"])
@login_required(api=True)
def list_trips_api():
    try:
        return jsonify({"trips": database.list(session["user_id"], limit=100)})
    except Exception:
        app.logger.exception("Trip list request failed")
        return jsonify({"error": "Trip history is temporarily unavailable.", "code": "database_unavailable"}), 503


@app.route("/api/trips/<trip_id>", methods=["GET", "DELETE"])
@login_required(api=True)
def trip_resource_api(trip_id):
    normalized_id = _normalize_trip_id(trip_id)
    if not normalized_id:
        return jsonify({"error": "Invalid trip ID.", "code": "invalid_trip_id"}), 400
    try:
        if request.method == "DELETE":
            if not database.delete(normalized_id, session["user_id"]):
                return jsonify({"error": "Trip not found.", "code": "trip_not_found"}), 404
            return jsonify({"status": "deleted", "id": normalized_id})
        trip = database.get(normalized_id, session["user_id"])
        if not trip:
            return jsonify({"error": "Trip not found.", "code": "trip_not_found"}), 404
        return jsonify({"trip": trip})
    except Exception:
        app.logger.exception("Trip record request failed")
        return jsonify({"error": "Trip storage is temporarily unavailable.", "code": "database_unavailable"}), 503


@app.route("/trips/<trip_id>", methods=["GET"])
@login_required()
def open_saved_trip(trip_id):
    normalized_id = _normalize_trip_id(trip_id)
    if not normalized_id:
        return render_template("error.html", message="Invalid trip ID."), 400
    try:
        trip = database.get(normalized_id, session["user_id"])
    except Exception:
        app.logger.exception("Saved trip could not be loaded")
        return render_template("error.html", message="Trip storage is temporarily unavailable."), 503
    if not trip:
        return render_template("error.html", message="Trip not found."), 404
    plan = trip.get("results")
    if not isinstance(plan, dict):
        return render_template("error.html", message="The saved trip data is invalid."), 500
    meta = plan.setdefault("meta", {})
    meta["persistence"] = {"status": "saved", "trip_id": trip["id"]}
    return render_template("result.html", plan=plan)

@app.route("/refine-itinerary", methods=["POST"])
@login_required(api=True)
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
    trip_id = data.get("trip_id")
    normalized_trip_id = None
    saved_trip = None
    if trip_id is not None:
        normalized_trip_id = _normalize_trip_id(trip_id)
        if not normalized_trip_id:
            return jsonify({"error": "Invalid trip ID.", "code": "invalid_trip_id"}), 400
        try:
            saved_trip = database.get(normalized_trip_id, session["user_id"])
        except Exception:
            app.logger.exception("Saved trip could not be loaded for refinement")
            return jsonify({"error": "Trip storage is temporarily unavailable.", "code": "database_unavailable"}), 503
        if not saved_trip:
            return jsonify({"error": "Trip not found.", "code": "trip_not_found"}), 404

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

    geographic_findings = analyze_geography_bounded(updated_itinerary, destination)
    feasibility_result = feasibility_agent.run(
        destination, updated_itinerary, travel_style, geographic_findings=geographic_findings
    )
    feasibility_result.setdefault("geographic_analysis", geographic_findings)
    feasibility_result.setdefault("geographic_warnings", feasibility_agent.geographic_warnings(geographic_findings))
    map_pins = geographic_findings.get("pins", [])

    if saved_trip:
        updated_plan = dict(saved_trip["results"])
        updated_plan["itinerary"] = updated_itinerary
        updated_plan["feasibility"] = feasibility_result
        updated_plan.setdefault("meta", {})["persistence"] = {
            "status": "saved", "trip_id": normalized_trip_id
        }
        try:
            saved_trip = database.update_results(normalized_trip_id, session["user_id"], updated_plan)
            if not saved_trip:
                return jsonify({"error": "Trip not found.", "code": "trip_not_found"}), 404
        except Exception:
            app.logger.exception("Refined trip could not be saved")
            return jsonify({
                "error": "The refined itinerary could not be saved. The previous saved trip is unchanged.",
                "code": "database_update_failed",
            }), 503

    return jsonify({
        "itinerary": updated_itinerary,
        "feasibility": feasibility_result,
        "map_pins": map_pins,
        **({"persistence": {"status": "saved", "trip_id": normalized_trip_id}} if saved_trip else {}),
    })

from agents.pdf_generator import generate_pdf
from flask import send_file

@app.route("/download-pdf", methods=["POST"])
@login_required(api=True)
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
        persistence = travel_plan.get("meta", {}).get("persistence", {})
        if not isinstance(persistence, dict):
            raise ValueError("persistence must be an object")
        for key in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            if key in travel_plan and not isinstance(travel_plan[key], dict):
                raise ValueError("agent result must be an object")
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid or oversized travel plan.", "code": "invalid_pdf_data"}), 400

    trip_id = travel_plan.get("meta", {}).get("persistence", {}).get("trip_id")
    if trip_id:
        normalized_trip_id = _normalize_trip_id(trip_id)
        if not normalized_trip_id:
            return jsonify({"error": "Invalid trip ID.", "code": "invalid_trip_id"}), 400
        try:
            saved_trip = database.get(normalized_trip_id, session["user_id"])
        except Exception:
            app.logger.exception("Saved trip could not be loaded for PDF export")
            return jsonify({"error": "Trip storage is temporarily unavailable.", "code": "database_unavailable"}), 503
        if not saved_trip:
            return jsonify({"error": "Trip not found.", "code": "trip_not_found"}), 404
        travel_plan = saved_trip.get("results")
        if not isinstance(travel_plan, dict):
            return jsonify({"error": "The saved trip data is invalid.", "code": "invalid_pdf_data"}), 400

    destination = travel_plan.get("meta", {}).get("destination", "trip")
    if not isinstance(destination, str):
        destination = "trip"
    slug = re.sub(r"[^a-z0-9]+", "-", destination.casefold()).strip("-")[:80] or "trip"
    filename = f"travel-plan-{slug}.pdf"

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
