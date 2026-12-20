"""Nominatim lookup and deterministic straight-line itinerary analysis."""
from collections import OrderedDict
from dataclasses import dataclass
import json
import logging
import math
import os
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "Tripthesis/1.0 (AI travel planner; contact: tripthesis project)"
HTTP_TIMEOUT_SECONDS = 5
CACHE_TTL_SECONDS = 3600
MAX_CACHE_ENTRIES = 2000
REQUEST_INTERVAL_SECONDS = 1.05
OSRM_BASE_URL = os.getenv("OSRM_BASE_URL", "https://router.project-osrm.org")
OSRM_TIMEOUT_SECONDS = 5
ROUTE_CACHE_TTL_SECONDS = 3600
MAX_ROUTE_CACHE_ENTRIES = 2000
ROUTE_REQUEST_INTERVAL_SECONDS = 1.05


@dataclass(frozen=True)
class GeocodeResult:
    status: str  # found | not_found | unavailable
    lat: float | None = None
    lon: float | None = None
    reason: str | None = None


@dataclass(frozen=True)
class RouteResult:
    status: str  # success | no_route | unavailable | invalid_coordinates
    distance_km: float | None = None
    duration_minutes: float | None = None
    reason: str | None = None


class GeographicService:
    """Sequential public Nominatim client with bounded TTL cache."""

    def __init__(self, ttl_seconds=CACHE_TTL_SECONDS, timeout=HTTP_TIMEOUT_SECONDS,
                 request_interval=REQUEST_INTERVAL_SECONDS, clock=time.monotonic,
                 opener=urlopen, osrm_base_url=None, route_timeout=OSRM_TIMEOUT_SECONDS,
                 route_ttl_seconds=ROUTE_CACHE_TTL_SECONDS,
                 route_request_interval=ROUTE_REQUEST_INTERVAL_SECONDS):
        self.ttl_seconds = ttl_seconds
        self.timeout = timeout
        self.request_interval = request_interval
        self.clock = clock
        self.opener = opener
        self.osrm_base_url = (osrm_base_url or OSRM_BASE_URL).rstrip("/")
        self.route_timeout = route_timeout
        self.route_ttl_seconds = route_ttl_seconds
        self.route_request_interval = route_request_interval
        self._cache = OrderedDict()
        self._route_cache = OrderedDict()
        self._lock = threading.Lock()
        self._route_lock = threading.Lock()
        self._last_request_at = None
        self._last_route_request_at = None

    def route(self, origin, destination):
        """Get optional OSRM driving metrics; coordinates are (lat, lon)."""
        if not self.valid_coordinates(*(origin or (None, None))) or not self.valid_coordinates(*(destination or (None, None))):
            return RouteResult("invalid_coordinates", reason="invalid_coordinates")
        origin = (float(origin[0]), float(origin[1]))
        destination = (float(destination[0]), float(destination[1]))
        if origin == destination:
            return RouteResult("no_route", reason="same_location")
        key = (*origin, *destination)
        with self._route_lock:
            now = self.clock()
            cached = self._route_cache.get(key)
            if cached and now - cached[0] < self.route_ttl_seconds:
                self._route_cache.move_to_end(key)
                return cached[1]
            if cached:
                del self._route_cache[key]
            if self._last_route_request_at is not None:
                delay = self.route_request_interval - (now - self._last_route_request_at)
                if delay > 0:
                    time.sleep(delay)
            self._last_route_request_at = self.clock()
            result = self._request_route(origin, destination)
            if result.status != "unavailable":
                self._route_cache[key] = (self.clock(), result)
                while len(self._route_cache) > MAX_ROUTE_CACHE_ENTRIES:
                    self._route_cache.popitem(last=False)
            return result

    def _request_route(self, origin, destination):
        # OSRM requires longitude,latitude order even though our internal
        # coordinate tuples are latitude,longitude.
        coords = f"{origin[1]},{origin[0]};{destination[1]},{destination[0]}"
        url = f"{self.osrm_base_url}/route/v1/driving/{coords}?overview=false&steps=false"
        request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with self.opener(request, timeout=self.route_timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict) or payload.get("code") not in {"Ok", "NoRoute"}:
                return RouteResult("unavailable", reason="invalid_response")
            if payload["code"] == "NoRoute":
                return RouteResult("no_route", reason="no_route")
            routes = payload.get("routes")
            if not isinstance(routes, list):
                return RouteResult("unavailable", reason="invalid_response")
            if not routes:
                return RouteResult("no_route", reason="no_route")
            route = routes[0]
            if not isinstance(route, dict):
                return RouteResult("unavailable", reason="invalid_response")
            distance, duration = route.get("distance"), route.get("duration")
            if not self._valid_metric(distance) or not self._valid_metric(duration):
                return RouteResult("unavailable", reason="invalid_metrics")
            return RouteResult("success", float(distance) / 1000, float(duration) / 60)
        except HTTPError as exc:
            logger.warning("OSRM HTTP error status=%s", exc.code)
            return RouteResult("unavailable", reason="http_error")
        except (TimeoutError, URLError, OSError) as exc:
            logger.warning("OSRM request unavailable error_type=%s", type(exc).__name__)
            return RouteResult("unavailable", reason="network_error")
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError, TypeError, ValueError):
            logger.warning("OSRM returned invalid response data")
            return RouteResult("unavailable", reason="invalid_response")

    @staticmethod
    def _valid_metric(value):
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value) and value >= 0)

    @staticmethod
    def normalize_query(place, destination):
        return ", ".join(" ".join(str(part or "").split()) for part in (place, destination)).strip(", ").casefold()

    @staticmethod
    def valid_coordinates(lat, lon):
        if isinstance(lat, bool) or isinstance(lon, bool):
            return False
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return False
        return math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180

    def geocode(self, place, destination):
        query = self.normalize_query(place, destination)
        if not query:
            return GeocodeResult("not_found", reason="empty_query")
        with self._lock:
            now = self.clock()
            cached = self._cache.get(query)
            if cached and now - cached[0] < self.ttl_seconds:
                self._cache.move_to_end(query)
                return cached[1]
            if cached:
                del self._cache[query]
            if self._last_request_at is not None:
                wait_seconds = self.request_interval - (now - self._last_request_at)
                if wait_seconds > 0:
                    time.sleep(wait_seconds)
            # Lock covers the request and spacing so concurrent callers cannot
            # exceed the public Nominatim request rate.
            self._last_request_at = self.clock()
            result = self._request(query)
            if result.status != "unavailable":
                self._cache[query] = (self.clock(), result)
                self._cache.move_to_end(query)
                while len(self._cache) > MAX_CACHE_ENTRIES:
                    self._cache.popitem(last=False)
            return result

    def _request(self, query):
        request = Request(
            f"{NOMINATIM_URL}?q={quote(query)}&format=json&limit=1",
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, list) or not payload:
                return GeocodeResult("not_found", reason="no_result")
            first = payload[0]
            if not isinstance(first, dict):
                return GeocodeResult("unavailable", reason="invalid_response")
            lat, lon = first.get("lat"), first.get("lon")
            if not self.valid_coordinates(lat, lon):
                return GeocodeResult("unavailable", reason="invalid_coordinates")
            return GeocodeResult("found", float(lat), float(lon))
        except HTTPError as exc:
            logger.warning("Nominatim HTTP error status=%s", exc.code)
            return GeocodeResult("unavailable", reason="http_error")
        except (TimeoutError, URLError, OSError) as exc:
            logger.warning("Nominatim request unavailable error_type=%s", type(exc).__name__)
            return GeocodeResult("unavailable", reason="network_error")
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError, TypeError, ValueError):
            logger.warning("Nominatim returned invalid response data")
            return GeocodeResult("unavailable", reason="invalid_response")


def haversine_km(first, second):
    """Return straight-line surface distance in km; never a road/time estimate."""
    if first is None or second is None:
        return None
    try:
        lat1, lon1 = first
        lat2, lon2 = second
    except (TypeError, ValueError):
        raise ValueError("coordinates must be latitude/longitude pairs")
    if not GeographicService.valid_coordinates(lat1, lon1) or not GeographicService.valid_coordinates(lat2, lon2):
        raise ValueError("coordinates are missing or outside valid latitude/longitude ranges")
    lat1, lon1, lat2, lon2 = map(math.radians, (float(lat1), float(lon1), float(lat2), float(lon2)))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, a)))


geographic_service = GeographicService()


def analyze_itinerary(itinerary_result, destination, service=geographic_service):
    """Return legacy pins plus explicit per-place statuses and per-day distances."""
    pins, places_out, days_out = [], [], []
    day_colors = ["#7c6aff", "#1D9E75", "#f59e0b", "#ef4444", "#06b6d4", "#ec4899", "#84cc16", "#4f16f9"]
    itinerary_days = itinerary_result.get("itinerary", []) if isinstance(itinerary_result, dict) else []
    query_results = {}
    requested = []
    for day in itinerary_days:
        day_num = day.get("day", 1)
        for place in day.get("places", []):
            key = service.normalize_query(place, destination)
            requested.append((day_num, place, key))
            if key not in query_results:
                query_results[key] = service.geocode(place, destination)
    for day in itinerary_days:
        day_num = day.get("day", 1)
        entries = []
        for entry_day, place, key in requested:
            if entry_day != day_num:
                continue
            result = query_results[key]
            entry = {"name": place, "status": result.status}
            entries.append(entry)
            places_out.append({"day": day_num, **entry})
            if result.status == "found":
                pins.append({"name": place, "lat": result.lat, "lon": result.lon,
                             "day": day_num, "color": day_colors[(day_num - 1) % len(day_colors)]})
            else:
                logger.info("Itinerary place geocode status=%s day=%s reason=%s", result.status, day_num, result.reason)
        found = [query_results[key] for entry_day, _, key in requested if entry_day == day_num and query_results[key].status == "found"]
        distances = []
        ordered = [query_results[key] for entry_day, _, key in requested if entry_day == day_num]
        for left, right in zip(ordered, ordered[1:]):
            distances.append(haversine_km((left.lat, left.lon), (right.lat, right.lon)) if left.status == right.status == "found" else None)
        all_found = bool(ordered) and all(item.status == "found" for item in ordered)
        route_legs = []
        for index, ((entry_day, origin_name, _), (_, destination_name, _)) in enumerate(zip(
                [item for item in requested if item[0] == day_num],
                [item for item in requested if item[0] == day_num][1:])):
            origin_result, destination_result = ordered[index], ordered[index + 1]
            if origin_result.status != "found" or destination_result.status != "found":
                route_result = RouteResult("unavailable", reason="missing_coordinates")
            elif (origin_result.lat, origin_result.lon) == (destination_result.lat, destination_result.lon):
                route_result = RouteResult("no_route", reason="same_location")
            else:
                route_result = service.route((origin_result.lat, origin_result.lon),
                                             (destination_result.lat, destination_result.lon))
            route_legs.append({"origin": origin_name, "destination": destination_name,
                               "road_distance_km": route_result.distance_km,
                               "estimated_driving_duration_minutes": route_result.duration_minutes,
                               "provider": "OSRM", "travel_mode": "driving",
                               "status": route_result.status, "reason": route_result.reason})
        routes_complete = bool(route_legs) and all(leg["status"] == "success" for leg in route_legs)
        days_out.append({"day": day_num, "requested_places": len(ordered),
                         "geocoded_places": len(found), "consecutive_straight_line_distances_km": distances,
                         "total_straight_line_distance_km": sum(distances) if all_found else None,
                         "road_route_legs": route_legs,
                         "total_road_distance_km": sum(leg["road_distance_km"] for leg in route_legs) if routes_complete else None,
                         "total_estimated_driving_duration_minutes": sum(leg["estimated_driving_duration_minutes"] for leg in route_legs) if routes_complete else None,
                         "road_routes_status": "complete" if routes_complete else ("partial" if any(leg["status"] == "success" for leg in route_legs) else "unavailable"),
                         "distance_type": "straight_line", "places": entries,
                         "missing_or_unavailable": [item["name"] for item in entries if item["status"] != "found"]})
    counts = {status: sum(1 for item in places_out if item["status"] == status) for status in ("found", "not_found", "unavailable")}
    route_statuses = [day["road_routes_status"] for day in days_out if day["road_route_legs"]]
    overall = "unavailable" if not route_statuses or all(status == "unavailable" for status in route_statuses) else (
        "complete" if all(status == "complete" for status in route_statuses) and counts["unavailable"] == 0 and counts["not_found"] == 0 else "partial")
    return {"pins": pins, "places": places_out, "days": days_out, "counts": counts,
            "provider": "OSRM", "travel_mode": "driving", "road_routes_status": overall}
