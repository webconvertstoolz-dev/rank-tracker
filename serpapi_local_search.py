"""SerpApi Google Maps local-result positions around a client location."""

import math
from datetime import datetime, timezone

import requests

from serpapi_search import SEARCH_URL, SerpApiError, website_hostname


def _normalized_name(value):
    return "".join(character for character in value.casefold() if character.isalnum())


def _distance_m(latitude_a, longitude_a, latitude_b, longitude_b):
    earth_radius_m = 6371000
    latitude_delta = math.radians(latitude_b - latitude_a)
    longitude_delta = math.radians(longitude_b - longitude_a)
    haversine = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(math.radians(latitude_a))
        * math.cos(math.radians(latitude_b))
        * math.sin(longitude_delta / 2) ** 2
    )
    return 2 * earth_radius_m * math.asin(min(1, math.sqrt(haversine)))


def search_local_keyword(
    keyword,
    business_name,
    website,
    latitude,
    longitude,
    radius_m,
    language,
    api_key,
):
    if not api_key:
        raise SerpApiError("Set SERPAPI_API_KEY in the server environment.")
    if (
        isinstance(latitude, bool)
        or not isinstance(latitude, (int, float))
        or not -90 <= latitude <= 90
        or isinstance(longitude, bool)
        or not isinstance(longitude, (int, float))
        or not -180 <= longitude <= 180
    ):
        raise SerpApiError("Enter valid client coordinates for local ranking.")
    if isinstance(radius_m, bool) or not isinstance(radius_m, int) or radius_m < 1:
        raise SerpApiError("Choose a valid local ranking radius.")

    try:
        response = requests.get(
            SEARCH_URL,
            params={
                "engine": "google_maps",
                "type": "search",
                "q": keyword,
                "lat": latitude,
                "lon": longitude,
                "m": radius_m * 2,
                "nearby": "true",
                "hl": language,
                "no_cache": "true",
                "api_key": api_key,
            },
            timeout=(3, 15),
        )
    except requests.RequestException as error:
        raise SerpApiError("Could not reach SerpApi local search.") from error

    if not response.ok:
        if response.status_code == 429:
            raise SerpApiError("SerpApi quota or rate limit reached. Check the account plan.")
        if response.status_code in {401, 403}:
            raise SerpApiError("SerpApi rejected the API key or account access.")
        raise SerpApiError(
            "SerpApi local search failed (HTTP "
            + str(response.status_code)
            + "). Check the account and search settings."
        )
    try:
        payload = response.json()
    except ValueError as error:
        raise SerpApiError("SerpApi returned an invalid local search response.") from error
    if not isinstance(payload, dict):
        raise SerpApiError("SerpApi returned an invalid local search response.")
    if payload.get("error"):
        raise SerpApiError("SerpApi could not complete the local search.")
    metadata = payload.get("search_metadata")
    if not isinstance(metadata, dict) or metadata.get("status") != "Success":
        raise SerpApiError("SerpApi did not confirm a completed local search.")

    results = payload.get("local_results", [])
    if results is None:
        results = []
    if not isinstance(results, list):
        raise SerpApiError("SerpApi returned invalid local results.")

    domain = website_hostname(website)
    name = _normalized_name(business_name)
    nearby_results = []
    for item in results:
        if not isinstance(item, dict):
            raise SerpApiError("SerpApi returned invalid local results.")
        coordinates = item.get("gps_coordinates")
        if not isinstance(coordinates, dict):
            continue
        result_latitude = coordinates.get("latitude")
        result_longitude = coordinates.get("longitude")
        if (
            isinstance(result_latitude, bool)
            or not isinstance(result_latitude, (int, float))
            or isinstance(result_longitude, bool)
            or not isinstance(result_longitude, (int, float))
            or not -90 <= result_latitude <= 90
            or not -180 <= result_longitude <= 180
        ):
            continue
        if _distance_m(latitude, longitude, result_latitude, result_longitude) <= radius_m:
            nearby_results.append(item)

    positions = []
    for position, item in enumerate(nearby_results, start=1):
        result_domain = website_hostname(item.get("website"))
        result_name = item.get("title")
        name_matches = (
            isinstance(result_name, str)
            and _normalized_name(result_name) == name
        )
        if (
            (domain and result_domain and (
                result_domain == domain or result_domain.endswith("." + domain)
            ))
            or name_matches
        ):
            positions.append(position)

    return {
        "status": "found" if positions else "not_found",
        "position": min(positions) if positions else None,
        "results_checked": len(nearby_results),
        "radius_m": radius_m,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
