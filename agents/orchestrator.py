"""Shared, bounded orchestration for synchronous and SSE trip planning."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import logging
import math
import os
import time
import threading

from agents import flights_agent, hotels_agent, itinerary_agent, budget_agent, culture_agent, feasibility_agent
from services.geographic_service import analyze_itinerary
from agents.feasibility_agent import geographic_warnings

logger = logging.getLogger(__name__)
AGENT_TIMEOUT_SECONDS = 45


def _geographic_timeout_from_env():
    try:
        timeout = float(os.getenv("GEOGRAPHIC_ANALYSIS_TIMEOUT_SECONDS", "20"))
    except (TypeError, ValueError):
        logger.warning("Invalid geographic analysis timeout; using 20 seconds")
        return 20.0
    if not math.isfinite(timeout):
        logger.warning("Non-finite geographic analysis timeout; using 20 seconds")
        return 20.0
    return min(60.0, max(0.1, timeout))


GEOGRAPHIC_TIMEOUT_SECONDS = _geographic_timeout_from_env()
POLL_SECONDS = 0.2
MAX_CONCURRENT_TRIPS = 4
_trip_slots = threading.BoundedSemaphore(MAX_CONCURRENT_TRIPS)
_geography_slots = threading.BoundedSemaphore(MAX_CONCURRENT_TRIPS)
_geography_pool = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_TRIPS, thread_name_prefix="trip-geo")


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _unavailable_geography(reason="Geographic analysis was unavailable or exceeded its deadline."):
    return {
        "provider": "OSRM", "travel_mode": "driving", "road_routes_status": "unavailable",
        "unavailable_reason": reason, "days": [], "pins": [],
    }


def _valid_geographic_findings(value):
    """Reject malformed service output before it reaches the reviewer or UI."""
    if not isinstance(value, dict) or value.get("road_routes_status") not in {"complete", "partial", "unavailable"}:
        return False
    if not isinstance(value.get("days"), list) or not isinstance(value.get("pins"), list):
        return False
    for day in value["days"]:
        if not isinstance(day, dict):
            return False
        legs = day.get("road_route_legs", [])
        if not isinstance(legs, list) or not isinstance(day.get("missing_or_unavailable", []), list):
            return False
        for key in ("total_straight_line_distance_km", "total_road_distance_km",
                    "total_estimated_driving_duration_minutes"):
            metric = day.get(key)
            if metric is not None and (isinstance(metric, bool) or not isinstance(metric, (int, float))
                                       or not math.isfinite(metric) or metric < 0):
                return False
        for leg in legs:
            if not isinstance(leg, dict) or not isinstance(leg.get("status"), str):
                return False
            duration = leg.get("estimated_driving_duration_minutes")
            if duration is not None and (isinstance(duration, bool) or not isinstance(duration, (int, float))
                                         or not math.isfinite(duration) or duration < 0):
                return False
    for pin in value["pins"]:
        if not isinstance(pin, dict) or not all(key in pin for key in ("name", "lat", "lon", "day", "color")):
            return False
        lat, lon = pin["lat"], pin["lon"]
        if (isinstance(lat, bool) or isinstance(lon, bool)
                or not isinstance(lat, (int, float)) or not isinstance(lon, (int, float))
                or not math.isfinite(lat) or not math.isfinite(lon)
                or not -90 <= lat <= 90 or not -180 <= lon <= 180):
            return False
    return True


def analyze_geography_bounded(itinerary_result, destination):
    """Bound geography work for focused flows such as itinerary refinement."""
    unavailable = _unavailable_geography()
    if not _geography_slots.acquire(blocking=False):
        unavailable["unavailable_reason"] = "Geographic analysis capacity is busy."
        return unavailable
    future = None
    try:
        future = _geography_pool.submit(analyze_itinerary, itinerary_result, destination)
        candidate = future.result(timeout=GEOGRAPHIC_TIMEOUT_SECONDS)
        if _valid_geographic_findings(candidate):
            return candidate
        logger.warning("Geographic analysis returned malformed findings; using unavailable fallback")
        unavailable["unavailable_reason"] = "Geographic analysis returned invalid data."
        return unavailable
    except Exception:
        if future is not None:
            future.cancel()
        logger.warning("Bounded geographic analysis failed or timed out", exc_info=True)
        return unavailable
    finally:
        if future is None or future.done():
            _geography_slots.release()
        else:
            future.add_done_callback(lambda _future: _geography_slots.release())


def _invoke(name, fn, kwargs):
    try:
        result = fn(**kwargs)
        if not isinstance(result, dict):
            return {"error": f"{name.title()} agent returned an invalid result.", "code": "agent_invalid_result"}
        if "error" in result:
            result.setdefault("code", "agent_failed")
            result.setdefault("details", "The agent could not complete this task.")
        return result
    except Exception as exc:
        logger.exception("Agent %s raised %s", name, type(exc).__name__)
        return {"error": f"{name.title()} agent failed. Please try again.", "code": "agent_failed", "details": "The agent could not complete this task."}


def _timed_invoke(name, fn, kwargs):
    """Return result with the worker completion time for deterministic deadlines."""
    result = _invoke(name, fn, kwargs)
    return result, time.monotonic()


def plan_trip(user_input: dict, on_result=None) -> dict:
    """Run five agents concurrently and feasibility after itinerary.

    on_result(name, result) is called as results become available. Deadline
    expiration marks a result timed out; cancelling a Future does not stop a
    provider request that is already running. Provider calls have their own
    network timeout in agents.base.
    """
    user_input = user_input or {}
    meta = {
        "destination": user_input.get("destination") or "Goa",
        "origin": user_input.get("origin") or "Mumbai",
        "duration_days": _safe_int(user_input.get("duration_days"), 5),
        "travel_dates": user_input.get("travel_dates") or "December",
        "budget_level": user_input.get("budget_level") or "mid_range",
        "travel_style": user_input.get("travel_style") or "couple",
        "interests": user_input.get("interests") or "beaches, food, culture",
        "num_travelers": _safe_int(user_input.get("num_travelers"), 2),
    }
    specs = {
        "flights": (flights_agent.run, {"destination": meta["destination"], "origin": meta["origin"], "duration_days": meta["duration_days"], "travel_dates": meta["travel_dates"]}),
        "hotels": (hotels_agent.run, {"destination": meta["destination"], "duration_days": meta["duration_days"], "budget": meta["budget_level"], "travel_style": meta["travel_style"]}),
        "itinerary": (itinerary_agent.run, {"destination": meta["destination"], "duration_days": meta["duration_days"], "travel_style": meta["travel_style"], "interests": meta["interests"]}),
        "budget": (budget_agent.run, {"destination": meta["destination"], "duration_days": meta["duration_days"], "budget_level": meta["budget_level"], "num_travelers": meta["num_travelers"]}),
        "culture": (culture_agent.run, {"destination": meta["destination"], "travel_style": meta["travel_style"], "duration_days": meta["duration_days"]}),
    }
    results = {}
    trip_slot = _trip_slots
    if not trip_slot.acquire(blocking=False):
        err = {name: {"error": "Trip planning is busy. Please retry shortly.", "code": "orchestration_busy"} for name in specs}
        err.update({"feasibility": {"error": "Feasibility review skipped because itinerary generation did not run.", "code": "agent_skipped", "overall_feasibility": "unknown"}, "meta": {k: v for k, v in meta.items() if k != "interests"}})
        for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            if on_result:
                on_result(name, err[name])
        return err

    pool = ThreadPoolExecutor(max_workers=5, thread_name_prefix="trip-agent")
    tracked_futures = []
    def publish(name, result):
        if on_result:
            try:
                on_result(name, result)
            except Exception:
                logger.exception("Result callback failed for agent=%s", name)
    try:
        now = time.monotonic()
        futures = {pool.submit(_timed_invoke, name, fn, kwargs): (name, now + AGENT_TIMEOUT_SECONDS)
                   for name, (fn, kwargs) in specs.items()}
        tracked_futures.extend(futures)
        pending = set(futures)
        feasibility_future = None
        feasibility_deadline = None
        geographic_future = None
        geographic_deadline = None
        while pending:
            done, _ = wait(pending, timeout=POLL_SECONDS, return_when=FIRST_COMPLETED)
            now = time.monotonic()
            for future in tuple(pending):
                name, deadline = futures[future]
                if future in done:
                    try:
                        result, finished_at = future.result()
                        if finished_at > deadline:
                            result = {"error": f"{name.title()} agent timed out. Please try again.",
                                      "code": "agent_timeout",
                                      "details": "The request exceeded the agent time limit."}
                    except Exception:  # defensive: _invoke normally contains exceptions
                        logger.exception("Agent future failed: %s", name)
                        result = {"error": f"{name.title()} agent failed. Please try again.", "code": "agent_failed", "details": "The agent could not complete this task."}
                elif now >= deadline:
                    future.cancel()  # running provider work may continue until its request timeout
                    result = {"error": f"{name.title()} agent timed out. Please try again.", "code": "agent_timeout", "details": "The request exceeded the agent time limit."}
                else:
                    continue
                pending.remove(future)
                results[name] = result
                if name == "itinerary":
                    geographic_future = pool.submit(analyze_itinerary, result, meta["destination"])
                    geographic_deadline = time.monotonic() + GEOGRAPHIC_TIMEOUT_SECONDS
                publish(name, result)

        geographic_findings = _unavailable_geography()
        if geographic_future is not None:
            try:
                remaining = max(0.0, geographic_deadline - time.monotonic())
                candidate_findings = geographic_future.result(timeout=remaining)
                if _valid_geographic_findings(candidate_findings):
                    geographic_findings = candidate_findings
                else:
                    logger.warning("Geographic analysis returned malformed findings; using unavailable fallback")
            except Exception:
                geographic_future.cancel()
                logger.warning("Geographic analysis failed or exceeded its configured deadline", exc_info=True)
            tracked_futures.append(geographic_future)
        if results.get("itinerary", {}).get("error"):
            geographic_findings["road_routes_status"] = "unavailable"
            geographic_findings["unavailable_reason"] = "No valid itinerary was available for geographic analysis."
        feasibility_future = pool.submit(_invoke, "feasibility", feasibility_agent.run, {
            "destination": meta["destination"], "itinerary_result": results.get("itinerary", {}),
            "travel_style": meta["travel_style"], "geographic_findings": geographic_findings})
        tracked_futures.append(feasibility_future)
        feasibility_deadline = time.monotonic() + AGENT_TIMEOUT_SECONDS
        if feasibility_future is None:
            feasibility = {"error": "Feasibility review skipped because itinerary generation failed.", "code": "agent_skipped", "details": "No itinerary was available to review.", "overall_feasibility": "unknown"}
        else:
            while not feasibility_future.done() and time.monotonic() < feasibility_deadline:
                time.sleep(POLL_SECONDS)
            if feasibility_future.done():
                try:
                    feasibility = feasibility_future.result()
                except Exception:
                    logger.exception("Feasibility future failed")
                    feasibility = {"error": "Feasibility review failed. Please try again.", "code": "agent_failed", "details": "The feasibility review could not complete.", "overall_feasibility": "unknown"}
            else:
                feasibility_future.cancel()
                feasibility = {"error": "Feasibility review timed out. Please try again.", "code": "agent_timeout", "overall_feasibility": "unknown"}
        feasibility.setdefault("geographic_analysis", geographic_findings)
        feasibility.setdefault("geographic_warnings", geographic_warnings(geographic_findings))
        results["feasibility"] = feasibility
        publish("feasibility", feasibility)
        results["meta"] = {k: v for k, v in meta.items() if k != "interests"}
        return results
    finally:
        # Do not wait for already-running provider calls after their deadlines.
        pool.shutdown(wait=False, cancel_futures=True)
        # Keep the trip slot until all running executor work is actually done.
        # Future.cancel() cannot stop an already-running network request; releasing
        # immediately here would allow timed-out pools to accumulate without bound.
        unfinished = [future for future in tracked_futures if not future.done()]
        if not unfinished:
            trip_slot.release()
        else:
            completion_lock = threading.Lock()
            remaining_futures = len(unfinished)

            def release_when_finished(_future):
                nonlocal remaining_futures
                with completion_lock:
                    remaining_futures -= 1
                    if remaining_futures == 0:
                        trip_slot.release()

            for future in unfinished:
                future.add_done_callback(release_when_finished)
