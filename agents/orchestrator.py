"""Shared, bounded orchestration for synchronous and SSE trip planning."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import logging
import time
import threading

from agents import flights_agent, hotels_agent, itinerary_agent, budget_agent, culture_agent, feasibility_agent

logger = logging.getLogger(__name__)
AGENT_TIMEOUT_SECONDS = 45
POLL_SECONDS = 0.2
MAX_CONCURRENT_TRIPS = 4
_trip_slots = threading.BoundedSemaphore(MAX_CONCURRENT_TRIPS)


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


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
    if not _trip_slots.acquire(blocking=False):
        err = {name: {"error": "Trip planning is busy. Please retry shortly.", "code": "orchestration_busy"} for name in specs}
        err.update({"feasibility": {"error": "Feasibility review skipped because itinerary generation did not run.", "code": "agent_skipped", "overall_feasibility": "unknown"}, "meta": {k: v for k, v in meta.items() if k != "interests"}})
        for name in ("flights", "hotels", "itinerary", "budget", "culture", "feasibility"):
            if on_result:
                on_result(name, err[name])
        return err

    pool = ThreadPoolExecutor(max_workers=5, thread_name_prefix="trip-agent")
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
        pending = set(futures)
        feasibility_future = None
        feasibility_deadline = None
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
                    feasibility_future = pool.submit(_invoke, "feasibility", feasibility_agent.run, {
                        "destination": meta["destination"], "itinerary_result": result,
                        "travel_style": meta["travel_style"]})
                    feasibility_deadline = time.monotonic() + AGENT_TIMEOUT_SECONDS
                publish(name, result)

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
        results["feasibility"] = feasibility
        publish("feasibility", feasibility)
        results["meta"] = {k: v for k, v in meta.items() if k != "interests"}
        return results
    finally:
        # Do not wait for already-running provider calls after their deadlines.
        pool.shutdown(wait=False, cancel_futures=True)
        _trip_slots.release()
