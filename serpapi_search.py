"""SerpApi Google organic-search positions, without storing search results."""

import math
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests


SEARCH_URL = "https://serpapi.com/search.json"


class SerpApiError(RuntimeError):
    """Raised when a SerpApi search cannot be verified."""


def website_hostname(url):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        hostname = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except (TypeError, ValueError, UnicodeError):
        return None
    return hostname[4:] if hostname.startswith("www.") else hostname


def search_keyword(
    keyword,
    website,
    location,
    language,
    api_key,
    latitude=None,
    longitude=None,
    radius_m=None,
):
    domain = website_hostname(website)
    if not domain:
        raise SerpApiError("Add a valid client website before checking organic positions.")
    if not api_key:
        raise SerpApiError("Set SERPAPI_API_KEY in the server environment.")
    params = {
        "engine": "google",
        "q": keyword,
        "hl": language,
        "device": "desktop",
        "start": 0,
        "no_cache": "true",
        "api_key": api_key,
    }
    if (latitude is None) != (longitude is None):
        raise SerpApiError("Client coordinates are incomplete.")
    if latitude is None:
        params["location"] = location
    else:
        if (
            isinstance(latitude, bool)
            or not isinstance(latitude, (int, float))
            or not math.isfinite(latitude)
            or not -90 <= latitude <= 90
            or isinstance(longitude, bool)
            or not isinstance(longitude, (int, float))
            or not math.isfinite(longitude)
            or not -180 <= longitude <= 180
        ):
            raise SerpApiError("Client coordinates are invalid.")
        if radius_m is not None and (
            isinstance(radius_m, bool)
            or not isinstance(radius_m, int)
            or radius_m < 1
        ):
            raise SerpApiError("Choose a valid organic search radius.")
        params.update({
            "lat": latitude,
            "lon": longitude,
            "radius": min(radius_m or 1000, 1000),
            "device": "mobile",
        })
    try:
        response = requests.get(
            SEARCH_URL,
            params=params,
            timeout=(3, 15),
        )
    except requests.RequestException as error:
        raise SerpApiError("Could not reach SerpApi.") from error
    if not response.ok:
        if response.status_code == 429:
            raise SerpApiError("SerpApi quota or rate limit reached. Check the account plan.")
        if response.status_code in {401, 403}:
            raise SerpApiError("SerpApi rejected the API key or account access.")
        raise SerpApiError(
            "SerpApi search failed (HTTP "
            + str(response.status_code)
            + "). Check the search location and account."
        )
    try:
        payload = response.json()
    except ValueError as error:
        raise SerpApiError("SerpApi returned an invalid response.") from error
    if not isinstance(payload, dict):
        raise SerpApiError("SerpApi returned an invalid response.")
    metadata = payload.get("search_metadata")
    results = payload.get("organic_results")
    information = payload.get("search_information")
    if payload.get("error"):
        if not (
            payload["error"] == "Google hasn't returned any results for this query."
            and isinstance(metadata, dict)
            and metadata.get("status") == "Success"
            and results is None
            and isinstance(information, dict)
            and information.get("organic_results_state") == "Fully empty"
        ):
            error_text = str(payload["error"]).lower()
            if any(word in error_text for word in ("quota", "limit", "run out", "credits")):
                raise SerpApiError("SerpApi quota or rate limit reached. Check the account plan.")
            if "api key" in error_text or "apikey" in error_text:
                raise SerpApiError("SerpApi rejected the API key or account access.")
            raise SerpApiError("SerpApi could not complete the search. Check its account and search settings.")
    if not isinstance(metadata, dict) or metadata.get("status") != "Success":
        raise SerpApiError("SerpApi did not confirm a completed search.")
    if results is None:
        if isinstance(information, dict) and information.get("organic_results_state") == "Fully empty":
            results = []
    if not isinstance(results, list):
        raise SerpApiError("SerpApi did not return verifiable organic results.")
    positions = []
    for item in results:
        if not isinstance(item, dict):
            raise SerpApiError("SerpApi returned invalid organic results.")
        result_domain = website_hostname(item.get("link"))
        position = item.get("position")
        if not result_domain or type(position) is not int or position < 1:
            raise SerpApiError("SerpApi returned incomplete organic results.")
        if result_domain == domain or result_domain.endswith("." + domain):
            positions.append(position)
    return {
        "status": "found" if positions else "not_found",
        "position": min(positions) if positions else None,
        "results_checked": len(results),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
