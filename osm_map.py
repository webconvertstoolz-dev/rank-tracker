"""Local OpenStreetMap extract used for the separate competitor map."""

import math
import re
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path


EARTH_RADIUS_M = 6371000
PLACE_TAGS = ("amenity", "shop", "office", "craft", "healthcare", "tourism", "leisure")
CATEGORY_ALIASES = {
    "dental": "dentist",
    "dental clinic": "dentist",
    "dentists": "dentist",
    "coffee shop": "cafe",
    "coffee shops": "cafe",
}


class OSMMapError(RuntimeError):
    """Raised when the local map extract cannot be read."""


def _normalize(value):
    return re.sub(r"\s+", " ", value.casefold().replace("_", " ").strip())


def _tags(element):
    return {tag.get("k"): tag.get("v", "") for tag in element.findall("tag")}


def _distance_m(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    a = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1, a)))


@lru_cache(maxsize=2)
def _read_extract(path, modified_ns, size):
    del modified_ns, size
    try:
        root = ET.parse(path).getroot()
        if root.tag != "osm":
            raise OSMMapError("The configured map file is not an OSM XML extract.")
        bounds_element = root.find("bounds")
        if bounds_element is None:
            raise OSMMapError("The OSM extract does not specify coverage bounds.")
        bounds = {
            key: float(bounds_element.attrib[key])
            for key in ("minlat", "minlon", "maxlat", "maxlon")
        }
        if not (
            -90 <= bounds["minlat"] < bounds["maxlat"] <= 90
            and -180 <= bounds["minlon"] < bounds["maxlon"] <= 180
        ):
            raise OSMMapError("The OSM extract has invalid coverage bounds.")
        meta = root.find("meta")
        data_timestamp = meta.get("osm_base") if meta is not None else None

        nodes = {}
        places = []
        roads = []
        omitted_named_features = 0
        for node in root.findall("node"):
            if node.get("visible") == "false":
                continue
            coordinate = (float(node.attrib["lat"]), float(node.attrib["lon"]))
            nodes[node.attrib["id"]] = coordinate
            tags = _tags(node)
            if tags.get("name"):
                places.append((tags, coordinate))
        for way in root.findall("way"):
            if way.get("visible") == "false":
                continue
            refs = [node.get("ref") for node in way.findall("nd")]
            if not refs or any(ref not in nodes for ref in refs):
                tags = _tags(way)
                if tags.get("name") and any(tags.get(key) for key in PLACE_TAGS):
                    omitted_named_features += 1
                continue
            coordinates = [nodes[ref] for ref in refs]
            tags = _tags(way)
            if tags.get("highway") and len(coordinates) >= 2:
                roads.append(coordinates)
            if tags.get("name") and any(tags.get(key) for key in PLACE_TAGS):
                unique = coordinates[:-1] if len(coordinates) > 1 and coordinates[0] == coordinates[-1] else coordinates
                center = (
                    sum(point[0] for point in unique) / len(unique),
                    sum(point[1] for point in unique) / len(unique),
                )
                places.append((tags, center))
        omitted_named_features += sum(
            1
            for relation in root.findall("relation")
            if _tags(relation).get("name")
            and any(_tags(relation).get(key) for key in PLACE_TAGS)
        )
        return bounds, places, roads, omitted_named_features, data_timestamp
    except (OSError, ET.ParseError, KeyError, ValueError, OverflowError) as error:
        raise OSMMapError("Could not read the configured OSM XML extract.") from error


def get_map_data(path, client):
    if client["latitude"] is None or client["longitude"] is None:
        raise OSMMapError("Enter the business latitude and longitude first.")
    path = Path(path)
    try:
        stat = path.stat()
    except OSError as error:
        raise OSMMapError("The OSM map file is missing or inaccessible.") from error
    bounds, places, roads, omitted_named_features, data_timestamp = _read_extract(
        str(path.resolve()), stat.st_mtime_ns, stat.st_size
    )
    latitude = client["latitude"]
    longitude = client["longitude"]
    radius = client["search_radius_m"]
    lat_delta = math.degrees(radius / EARTH_RADIUS_M)
    cos_latitude = math.cos(math.radians(latitude))
    lon_delta = 180 if abs(cos_latitude) < 1e-8 else min(180, lat_delta / abs(cos_latitude))
    search_bounds = {
        "minlat": latitude - lat_delta,
        "maxlat": latitude + lat_delta,
        "minlon": longitude - lon_delta,
        "maxlon": longitude + lon_delta,
    }
    nearest_lat = max(bounds["minlat"], min(latitude, bounds["maxlat"]))
    nearest_lon = max(bounds["minlon"], min(longitude, bounds["maxlon"]))
    disjoint = _distance_m(latitude, longitude, nearest_lat, nearest_lon) > radius
    complete = (
        search_bounds["minlat"] >= bounds["minlat"]
        and search_bounds["maxlat"] <= bounds["maxlat"]
        and search_bounds["minlon"] >= bounds["minlon"]
        and search_bounds["maxlon"] <= bounds["maxlon"]
    )
    coverage = "outside" if disjoint else "complete" if complete else "partial"
    category = _normalize(client["category"])
    category = CATEGORY_ALIASES.get(category, category)
    matches = []
    for tags, (lat, lon) in places:
        if not (bounds["minlat"] <= lat <= bounds["maxlat"] and bounds["minlon"] <= lon <= bounds["maxlon"]):
            continue
        if not any(_normalize(tags.get(key, "")) == category for key in PLACE_TAGS):
            continue
        distance = _distance_m(latitude, longitude, lat, lon)
        if _normalize(tags["name"]) == _normalize(client["business_name"]) and distance <= 50:
            continue
        if distance <= radius:
            matches.append(
                {
                    "name": tags["name"],
                    "latitude": lat,
                    "longitude": lon,
                    "distance_m": round(distance),
                }
            )
    matches.sort(key=lambda place: (place["distance_m"], place["name"]))
    return {
        "source": "openstreetmap",
        "coverage": coverage,
        "bounds": bounds,
        "client": {"latitude": latitude, "longitude": longitude},
        "radius_m": radius,
        "category": client["category"],
        "matches": matches,
        "roads": roads if coverage != "outside" else [],
        "omitted_named_features": omitted_named_features,
        "data_timestamp": data_timestamp,
    }
