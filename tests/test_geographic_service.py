import io
import json

import pytest

from services.geographic_service import GeographicService, GeocodeResult, RouteResult, analyze_itinerary, haversine_km


class FakeResponse:
    def __init__(self, value):
        self.value = value
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self):
        if isinstance(self.value, bytes):
            return self.value
        return json.dumps(self.value).encode()


def test_lookup_success_and_query_headers():
    requests = []
    def opener(request, timeout):
        requests.append((request, timeout))
        return FakeResponse([{"lat": "51.5", "lon": "-0.12"}])
    service = GeographicService(request_interval=0, opener=opener)
    result = service.geocode("  Central   Park ", "New York")
    assert result == GeocodeResult("found", 51.5, -0.12)
    assert "central%20park%2C%20new%20york" in requests[0][0].full_url
    assert "Tripthesis" in requests[0][0].get_header("User-agent")


@pytest.mark.parametrize("payload,expected", [([], "not_found"), ([{"lat": "999", "lon": "0"}], "unavailable"), (b"not-json", "unavailable")])
def test_no_result_invalid_coordinates_and_invalid_json(payload, expected):
    service = GeographicService(request_interval=0, opener=lambda *args, **kwargs: FakeResponse(payload))
    assert service.geocode("A", "B").status == expected


def test_timeout_and_http_errors_are_unavailable():
    from urllib.error import HTTPError
    def timeout(*args, **kwargs):
        raise TimeoutError()
    assert GeographicService(request_interval=0, opener=timeout).geocode("A", "B").status == "unavailable"
    def http_error(*args, **kwargs):
        raise HTTPError("url", 503, "down", {}, io.BytesIO())
    assert GeographicService(request_interval=0, opener=http_error).geocode("A", "B").reason == "http_error"


def test_duplicate_query_and_cache_reuse_and_expiration():
    now = [0.0]
    calls = []
    def opener(*args, **kwargs):
        calls.append(1)
        return FakeResponse([{"lat": "1", "lon": "2"}])
    service = GeographicService(ttl_seconds=10, request_interval=0, clock=lambda: now[0], opener=opener)
    assert service.geocode(" Place ", "Town").status == "found"
    assert service.geocode("place", "town").status == "found"
    assert len(calls) == 1
    now[0] = 11
    service.geocode("place", "town")
    assert len(calls) == 2


def test_haversine_known_distance_identical_missing_and_invalid():
    assert haversine_km((0, 0), (0, 1)) == pytest.approx(111.195, rel=1e-4)
    assert haversine_km((10, 20), (10, 20)) == 0
    assert haversine_km(None, (0, 0)) is None
    with pytest.raises(ValueError):
        haversine_km((91, 0), (0, 0))


def test_analysis_deduplicates_and_reports_multiple_day_partial_results():
    calls = []
    class FakeService:
        def normalize_query(self, place, destination):
            return GeographicService.normalize_query(place, destination)
        def geocode(self, place, destination):
            calls.append(place)
            if place == "Missing":
                return GeocodeResult("not_found")
            return GeocodeResult("found", 0, 0 if place == "A" else 1)
        def route(self, origin, destination):
            return RouteResult("success", 123.4, 45.5)
    result = analyze_itinerary({"itinerary": [
        {"day": 1, "places": ["A", "Missing", "A"]},
        {"day": 2, "places": ["A", "B"]},
    ]}, "Town", FakeService())
    assert calls == ["A", "Missing", "B"]
    assert len(result["pins"]) == 4
    assert result["counts"] == {"found": 4, "not_found": 1, "unavailable": 0}
    assert result["days"][0]["requested_places"] == 3
    assert result["days"][0]["total_straight_line_distance_km"] is None
    assert result["days"][1]["distance_type"] == "straight_line"
    assert result["days"][1]["total_straight_line_distance_km"] == pytest.approx(111.195, rel=1e-4)


def test_osrm_valid_route_converts_units_and_uses_lon_lat_order():
    requests = []
    def opener(request, timeout):
        requests.append((request, timeout))
        return FakeResponse({"code": "Ok", "routes": [{"distance": 12500, "duration": 1800}]})
    service = GeographicService(request_interval=0, route_request_interval=0,
        osrm_base_url="https://routing.test", opener=opener)
    result = service.route((12.5, 77.6), (13.0, 78.0))
    assert result == RouteResult("success", 12.5, 30)
    assert "/route/v1/driving/77.6,12.5;78.0,13.0?overview=false&steps=false" in requests[0][0].full_url


@pytest.mark.parametrize("payload,expected", [
    ({"code": "NoRoute", "routes": []}, "no_route"),
    ({"code": "Ok", "routes": []}, "no_route"),
    ({"code": "Ok", "routes": [{}]}, "unavailable"),
    ({"code": "Ok", "routes": [{"distance": -1, "duration": 10}]}, "unavailable"),
    ({"code": "Ok", "routes": [{"distance": 1, "duration": float("nan")}]}, "unavailable"),
    ({"wrong": True}, "unavailable"),
    (b"invalid-json", "unavailable"),
])
def test_osrm_malformed_or_no_route_responses(payload, expected):
    service = GeographicService(route_request_interval=0, opener=lambda *args, **kwargs: FakeResponse(payload))
    assert service.route((0, 0), (0, 1)).status == expected


def test_osrm_http_timeout_network_and_invalid_coordinates():
    from urllib.error import HTTPError, URLError
    def fail(error):
        def opener(*args, **kwargs):
            raise error
        return opener
    assert GeographicService(route_request_interval=0, opener=fail(TimeoutError())).route((0, 0), (0, 1)).status == "unavailable"
    assert GeographicService(route_request_interval=0, opener=fail(URLError("offline"))).route((0, 0), (0, 1)).reason == "network_error"
    assert GeographicService(route_request_interval=0, opener=fail(HTTPError("url", 500, "down", {}, io.BytesIO()))).route((0, 0), (0, 1)).reason == "http_error"
    assert GeographicService().route((91, 0), (0, 1)).status == "invalid_coordinates"


def test_osrm_route_cache_reuses_and_expires():
    now, calls = [0], []
    def opener(*args, **kwargs):
        calls.append(1)
        return FakeResponse({"code": "Ok", "routes": [{"distance": 1000, "duration": 60}]})
    service = GeographicService(clock=lambda: now[0], route_ttl_seconds=5,
        route_request_interval=0, opener=opener)
    service.route((1, 2), (3, 4)); service.route((1, 2), (3, 4))
    assert len(calls) == 1
    now[0] = 6
    service.route((1, 2), (3, 4))
    assert len(calls) == 2


def test_itinerary_routes_consecutive_places_and_marks_partial_totals():
    class RoutingService:
        def normalize_query(self, place, destination):
            return GeographicService.normalize_query(place, destination)
        def geocode(self, place, destination):
            return GeocodeResult("not_found") if place == "Missing" else GeocodeResult("found", 0, {"A": 0, "B": 1, "C": 2}.get(place, 3))
        def route(self, origin, destination):
            return RouteResult("success", 10, 5) if destination[1] == 1 else RouteResult("unavailable", reason="network_error")
    result = analyze_itinerary({"itinerary": [
        {"day": 1, "places": ["A", "B", "C"]}, {"day": 2, "places": ["A", "Missing", "C"]}
    ]}, "Town", RoutingService())
    first, second = result["days"]
    assert len(first["road_route_legs"]) == 2
    assert first["road_route_legs"][0]["road_distance_km"] == 10
    assert first["road_route_legs"][0]["estimated_driving_duration_minutes"] == 5
    assert first["total_road_distance_km"] is None
    assert first["total_estimated_driving_duration_minutes"] is None
    assert second["road_route_legs"][0]["status"] == "unavailable"
    assert second["road_route_legs"][1]["status"] == "unavailable"
    assert second["missing_or_unavailable"] == ["Missing"]
