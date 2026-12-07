import hmac
import json
import os
import re
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from flask import (
    Flask,
    jsonify,
    request,
    send_from_directory,
    session,
)
from website_analytics import (
    create_blueprint,
    get_client_website_summary,
    initialize_database as initialize_website_analytics,
)

from openai_insights import OpenAIInsightError, generate_insights, generate_map_insights
from osm_map import OSMMapError, get_map_data
from serpapi_local_search import search_local_keyword
from serpapi_search import SerpApiError, search_keyword


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
PUBLIC_DIR = ROOT / "public"
DATABASE_PATH = Path(
    os.environ.get("DATABASE_PATH", ROOT / "instance" / "localsignal.sqlite3")
)
OSM_MAP_PATH = Path(os.environ.get("OSM_MAP_PATH", ROOT / "data" / "map.osm"))
if not OSM_MAP_PATH.is_absolute():
    OSM_MAP_PATH = ROOT / OSM_MAP_PATH
APP_ENV = os.environ.get("APP_ENV", "development").lower()


def resolve_admin_credentials(environment, username, password):
    if environment == "production":
        if not username or not password:
            raise RuntimeError(
                "Set ADMIN_USERNAME and ADMIN_PASSWORD before starting LocalSignal in production."
            )
        return username, password

    return username or "user1", password or "user123"


ADMIN_USERNAME, ADMIN_PASSWORD = resolve_admin_credentials(
    APP_ENV,
    os.environ.get("ADMIN_USERNAME"),
    os.environ.get("ADMIN_PASSWORD"),
)
SECRET_KEY = os.environ.get("SECRET_KEY")

if not SECRET_KEY:
    raise RuntimeError(
        "Set SECRET_KEY before starting LocalSignal."
    )

DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, static_folder=str(PUBLIC_DIR), static_url_path="")
app.config.update(
    SECRET_KEY=SECRET_KEY,
    MAX_CONTENT_LENGTH=64 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
)


class ValidationError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def connect_database():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def database():
    connection = connect_database()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database():
    with database() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS clients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                business_name TEXT NOT NULL,
                category TEXT NOT NULL,
                contact_name TEXT NOT NULL,
                contact_email TEXT NOT NULL,
                phone TEXT NOT NULL,
                website TEXT NOT NULL,
                latitude REAL,
                longitude REAL,
                language_code TEXT NOT NULL DEFAULT 'en',
                street_address TEXT NOT NULL,
                city TEXT NOT NULL,
                region TEXT NOT NULL,
                postal_code TEXT NOT NULL,
                country TEXT NOT NULL,
                keywords TEXT NOT NULL,
                search_radius_m INTEGER NOT NULL
                    CHECK (search_radius_m BETWEEN 50 AND 5000),
                local_rank_radius_m INTEGER NOT NULL DEFAULT 3000
                    CHECK (local_rank_radius_m BETWEEN 1000 AND 5000),
                report_frequency TEXT NOT NULL
                    CHECK (report_frequency IN ('weekly', 'monthly', 'off')),
                created_at TEXT NOT NULL
            )
            """
        )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(clients)")
        }
        migrations = {
            "latitude": "REAL",
            "longitude": "REAL",
            "language_code": "TEXT NOT NULL DEFAULT 'en'",
            "local_rank_radius_m": (
                "INTEGER NOT NULL DEFAULT 3000 "
                "CHECK (local_rank_radius_m BETWEEN 1000 AND 5000)"
            ),
        }
        for column, definition in migrations.items():
            if column not in columns:
                connection.execute(
                    "ALTER TABLE clients ADD COLUMN " + column + " " + definition
                )
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "provider_settings" in tables:
            connection.execute(
                "DELETE FROM provider_settings WHERE provider = 'dataforseo'"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_snapshots (
                client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
                days INTEGER NOT NULL,
                fetched_at TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (client_id, days)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS rank_snapshots (
                client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
                keyword TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                checked_at TEXT NOT NULL,
                position INTEGER,
                competitors TEXT NOT NULL,
                PRIMARY KEY (client_id, keyword, snapshot_date)
            )
            """
        )
        initialize_website_analytics(connection)


def require_admin(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("authenticated") is not True:
            return jsonify(error="Authentication required."), 401

        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            expected_token = session.get("csrf_token", "")
            supplied_token = request.headers.get("X-CSRF-Token", "")
            if not expected_token or not hmac.compare_digest(
                expected_token, supplied_token
            ):
                return jsonify(error="Invalid or missing CSRF token."), 403

        return view(*args, **kwargs)

    return wrapped


app.register_blueprint(create_blueprint(database, require_admin))


def required_text(payload, field, label, max_length):
    value = payload.get(field, "")
    if not isinstance(value, str):
        raise ValidationError(field, label + " must be text.")

    value = value.strip()
    if not value:
        raise ValidationError(field, label + " is required.")
    if len(value) > max_length:
        raise ValidationError(
            field, label + " must be " + str(max_length) + " characters or fewer."
        )
    return value


def optional_text(payload, field, label, max_length):
    value = payload.get(field, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(field, label + " must be text.")

    value = value.strip()
    if len(value) > max_length:
        raise ValidationError(
            field, label + " must be " + str(max_length) + " characters or fewer."
        )
    return value


def parse_keywords(value):
    if isinstance(value, str):
        entries = re.split(r"[\n,]+", value)
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        entries = value
    else:
        raise ValidationError("keywords", "Enter keywords separated by commas or lines.")

    keywords = []
    seen = set()
    for entry in entries:
        keyword = entry.strip()
        if not keyword:
            continue
        if len(keyword) > 100:
            raise ValidationError(
                "keywords", "Each keyword must be 100 characters or fewer."
            )
        normalized = keyword.casefold()
        if normalized not in seen:
            keywords.append(keyword)
            seen.add(normalized)
        if len(keywords) > 50:
            raise ValidationError("keywords", "You can add up to 50 keywords.")

    if not keywords:
        raise ValidationError("keywords", "Add at least one tracking keyword.")
    return keywords


def parse_client(payload):
    if not isinstance(payload, dict):
        raise ValidationError("form", "Submit the client details as a JSON object.")

    client = {
        "business_name": required_text(payload, "business_name", "Business name", 160),
        "category": required_text(payload, "category", "Business category", 100),
        "contact_name": optional_text(payload, "contact_name", "Contact name", 120),
        "contact_email": required_text(
            payload, "contact_email", "Client contact email", 254
        ),
        "phone": optional_text(payload, "phone", "Business phone", 40),
        "website": optional_text(payload, "website", "Website", 500),
        "street_address": required_text(
            payload, "street_address", "Street address", 200
        ),
        "city": required_text(payload, "city", "City", 100),
        "region": required_text(payload, "region", "State, province, or region", 100),
        "postal_code": optional_text(payload, "postal_code", "Postal code", 30),
        "country": required_text(payload, "country", "Country", 100),
    }

    for field, label, minimum, maximum in (
        ("latitude", "Latitude", -90, 90),
        ("longitude", "Longitude", -180, 180),
    ):
        value = payload.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValidationError(field, label + " must be a number.")
        if not minimum <= value <= maximum:
            raise ValidationError(
                field, label + " must be between " + str(minimum) + " and " + str(maximum) + "."
            )
        client[field] = float(value)

    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", client["contact_email"]):
        raise ValidationError("contact_email", "Enter a valid contact email address.")

    if client["website"]:
        try:
            parsed_website = urlparse(client["website"])
        except ValueError:
            raise ValidationError(
                "website", "Enter a valid website URL starting with http:// or https://."
            )
        if parsed_website.scheme not in {"http", "https"} or not parsed_website.netloc:
            raise ValidationError(
                "website", "Enter a website URL starting with http:// or https://."
            )

    radius = payload.get("search_radius_m")
    if isinstance(radius, bool) or not isinstance(radius, int):
        raise ValidationError("search_radius_m", "Choose a search radius.")
    if not 50 <= radius <= 5000:
        raise ValidationError(
            "search_radius_m", "Search radius must be between 50 and 5,000 meters."
        )
    client["search_radius_m"] = radius

    local_rank_radius = payload.get("local_rank_radius_m", 3000)
    if isinstance(local_rank_radius, bool) or not isinstance(local_rank_radius, int):
        raise ValidationError("local_rank_radius_m", "Choose a local ranking radius.")
    if not 1000 <= local_rank_radius <= 5000:
        raise ValidationError(
            "local_rank_radius_m",
            "Local ranking radius must be between 1,000 and 5,000 meters.",
        )
    client["local_rank_radius_m"] = local_rank_radius

    frequency = payload.get("report_frequency")
    if not isinstance(frequency, str) or frequency not in {
        "weekly",
        "monthly",
        "off",
    }:
        raise ValidationError("report_frequency", "Choose a report frequency.")
    client["report_frequency"] = frequency
    client["keywords"] = parse_keywords(payload.get("keywords"))
    return client


def serialize_client(row):
    client = dict(row)
    for legacy_field in (
        "google_business_profile",
        "google_location_name",
        "google_location_title",
        "google_place_id",
    ):
        client.pop(legacy_field, None)
    client["keywords"] = json.loads(client["keywords"])
    return client


initialize_database()


@app.after_request
def prevent_api_caching(response):
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
def index():
    return send_from_directory(PUBLIC_DIR, "index.html")


@app.post("/api/auth/login")
def login():
    credentials = request.get_json(silent=True)
    if not isinstance(credentials, dict):
        return jsonify(error="Submit a username and password."), 400

    username = credentials.get("username")
    password = credentials.get("password")
    valid_username = isinstance(username, str) and hmac.compare_digest(
        username.encode("utf-8"), ADMIN_USERNAME.encode("utf-8")
    )
    valid_password = isinstance(password, str) and hmac.compare_digest(
        password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")
    )
    if not valid_username or not valid_password:
        return jsonify(error="Invalid username or password."), 401

    session.clear()
    session["authenticated"] = True
    session["csrf_token"] = secrets.token_urlsafe(32)
    return jsonify(csrf_token=session["csrf_token"])


@app.get("/api/auth/session")
def auth_session():
    if session.get("authenticated") is not True:
        return jsonify(authenticated=False)
    return jsonify(authenticated=True, csrf_token=session.get("csrf_token", ""))


@app.get("/api/integrations/status")
@require_admin
def integrations_status():
    return jsonify(
        openai_configured=bool(os.environ.get("OPENAI_API_KEY", "").strip()),
        serpapi_configured=bool(os.environ.get("SERPAPI_API_KEY", "").strip()),
    )


@app.post("/api/auth/logout")
@require_admin
def logout():
    session.clear()
    return jsonify(message="Signed out.")


@app.get("/api/clients")
@require_admin
def list_clients():
    with database() as connection:
        rows = connection.execute(
            "SELECT * FROM clients ORDER BY created_at DESC, id DESC"
        ).fetchall()
    return jsonify(clients=[serialize_client(row) for row in rows])


@app.post("/api/clients")
@require_admin
def create_client():
    payload = request.get_json(silent=True)
    try:
        client = parse_client(payload)
    except ValidationError as error:
        return jsonify(error=str(error), field=error.field), 400

    created_at = datetime.now(timezone.utc).isoformat()
    columns = (
        "business_name",
        "category",
        "contact_name",
        "contact_email",
        "phone",
        "website",
        "latitude",
        "longitude",
        "street_address",
        "city",
        "region",
        "postal_code",
        "country",
        "keywords",
        "search_radius_m",
        "local_rank_radius_m",
        "report_frequency",
        "created_at",
    )
    values = [client[column] for column in columns if column != "created_at"]
    values[columns.index("keywords")] = json.dumps(client["keywords"])
    values.append(created_at)

    with database() as connection:
        cursor = connection.execute(
            """
            INSERT INTO clients (
                business_name, category, contact_name, contact_email, phone,
                website, latitude, longitude, street_address, city, region,
                postal_code, country, keywords, search_radius_m,
                local_rank_radius_m, report_frequency, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )
        row = connection.execute(
            "SELECT * FROM clients WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()

    return jsonify(client=serialize_client(row)), 201


@app.put("/api/clients/<int:client_id>")
@require_admin
def update_client_details(client_id):
    payload = request.get_json(silent=True)
    try:
        client = parse_client(payload)
    except ValidationError as error:
        return jsonify(error=str(error), field=error.field), 400

    client["keywords"] = json.dumps(client["keywords"])
    columns = (
        "business_name",
        "category",
        "contact_name",
        "contact_email",
        "phone",
        "website",
        "latitude",
        "longitude",
        "street_address",
        "city",
        "region",
        "postal_code",
        "country",
        "keywords",
        "search_radius_m",
        "local_rank_radius_m",
        "report_frequency",
    )
    with database() as connection:
        cursor = connection.execute(
            "UPDATE clients SET "
            + ", ".join(column + " = ?" for column in columns)
            + " WHERE id = ?",
            tuple(client[column] for column in columns) + (client_id,),
        )
        if cursor.rowcount == 0:
            return jsonify(error="Client not found."), 404
        row = connection.execute(
            "SELECT * FROM clients WHERE id = ?", (client_id,)
        ).fetchone()
    return jsonify(client=serialize_client(row))


@app.patch("/api/clients/<int:client_id>")
@require_admin
def update_client_radius(client_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Submit the updated search radius as JSON."), 400

    radius = payload.get("search_radius_m")
    if isinstance(radius, bool) or not isinstance(radius, int):
        return jsonify(error="Choose a search radius.", field="search_radius_m"), 400
    if not 50 <= radius <= 5000:
        return jsonify(
            error="Search radius must be between 50 and 5,000 meters.",
            field="search_radius_m",
        ), 400

    with database() as connection:
        cursor = connection.execute(
            "UPDATE clients SET search_radius_m = ? WHERE id = ?",
            (radius, client_id),
        )
        if cursor.rowcount == 0:
            return jsonify(error="Client not found."), 404
        row = connection.execute(
            "SELECT * FROM clients WHERE id = ?", (client_id,)
        ).fetchone()
    return jsonify(client=serialize_client(row))





@app.get("/api/clients/<int:client_id>/osm-map")
@require_admin
def get_client_osm_map(client_id):
    with database() as connection:
        client = connection.execute(
            "SELECT business_name, category, latitude, longitude, search_radius_m "
            "FROM clients WHERE id = ?", (client_id,)
        ).fetchone()
    if not client:
        return jsonify(error="Client not found."), 404
    try:
        return jsonify(get_map_data(OSM_MAP_PATH, client))
    except OSMMapError as error:
        return jsonify(error=str(error)), 503


@app.post("/api/clients/<int:client_id>/osm-map-insights")
@require_admin
def generate_client_osm_map_insights(client_id):
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return jsonify(error="Set OPENAI_API_KEY in the server environment first."), 503
    days = request.args.get("days", default=30, type=int)
    if days not in {7, 30, 90}:
        return jsonify(error="Choose a 7, 30, or 90 day period."), 400
    with database() as connection:
        client = connection.execute(
            "SELECT business_name, category, latitude, longitude, search_radius_m "
            "FROM clients WHERE id = ?", (client_id,)
        ).fetchone()
        if not client:
            return jsonify(error="Client not found."), 404
        website = get_client_website_summary(connection, client_id, days)
    try:
        map_data = get_map_data(OSM_MAP_PATH, client)
    except OSMMapError as error:
        return jsonify(error=str(error)), 503
    if map_data["coverage"] == "outside":
        return jsonify(error="The search area is outside the OSM extract; use a larger extract before generating map insights."), 409
    event_counts = None
    if website["tracking_available"]:
        event_counts = {
            key: website[key]
            for key in ("page_views", "phone_clicks", "directions_clicks", "outbound_clicks")
        }
    context = {
        "business_category": client["category"],
        "search_radius_m": map_data["radius_m"],
        "osm_coverage": map_data["coverage"],
        "osm_data_timestamp": map_data["data_timestamp"],
        "osm_named_category_matches": len(map_data["matches"]),
        "osm_omitted_named_features": map_data["omitted_named_features"],
        "website_period_days": days,
        "first_party_website_event_counts": event_counts,
    }
    try:
        insights = generate_map_insights(
            context, api_key, os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip()
        )
    except OpenAIInsightError as error:
        return jsonify(error=str(error)), 502
    return jsonify(
        generated_at=datetime.now(timezone.utc).isoformat(),
        source="openstreetmap_aggregate_and_first_party_website_analytics",
        insights=insights,
    )


@app.post("/api/clients/<int:client_id>/website-insights")
@require_admin
def generate_client_website_insights(client_id):
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    serpapi_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not api_key and not serpapi_key:
        return jsonify(
            error="Set OPENAI_API_KEY or SERPAPI_API_KEY in the server environment first."
        ), 503

    days = request.args.get("days", default=30, type=int)
    if days not in {7, 30, 90}:
        return jsonify(error="Choose a 7, 30, or 90 day period."), 400

    with database() as connection:
        client = connection.execute(
            """
            SELECT business_name, category, city, region, country, keywords, website,
                   latitude, longitude, local_rank_radius_m, language_code
            FROM clients WHERE id = ?
            """,
            (client_id,),
        ).fetchone()
        if not client:
            return jsonify(error="Client not found."), 404
        website_summary = get_client_website_summary(connection, client_id, days)

    keywords = json.loads(client["keywords"])
    location = ", ".join(
        value for value in (client["city"], client["region"], client["country"]) if value
    )
    if not serpapi_key:
        rankings = [{"status": "not_configured", "position": None} for _ in keywords]
        local_rankings = [
            {"status": "not_configured", "position": None, "radius_m": client["local_rank_radius_m"]}
            for _ in keywords
        ]
        ranking_status = "not_configured"
        local_ranking_status = "not_configured"
    else:
        searches = [
            (search_type, index, keyword)
            for index, keyword in enumerate(keywords)
            for search_type in ("organic", "local")
        ]

        def check_search(search):
            search_type, index, keyword = search
            try:
                if search_type == "organic":
                    if not client["website"]:
                        return search_type, index, {
                            "status": "website_required",
                            "position": None,
                            "error": "Add the client's website to check organic positions.",
                        }
                    return search_type, index, search_keyword(
                        keyword,
                        client["website"],
                        location,
                        client["language_code"],
                        serpapi_key,
                        latitude=client["latitude"],
                        longitude=client["longitude"],
                        radius_m=min(client["local_rank_radius_m"], 1000),
                    )
                return search_type, index, search_local_keyword(
                    keyword,
                    client["business_name"],
                    client["website"],
                    client["latitude"],
                    client["longitude"],
                    client["local_rank_radius_m"],
                    client["language_code"],
                    serpapi_key,
                )
            except SerpApiError as error:
                return search_type, index, {
                    "status": "error",
                    "position": None,
                    "error": str(error),
                }

        rankings = [None] * len(keywords)
        local_rankings = [
            {"status": "error", "position": None, "radius_m": client["local_rank_radius_m"]}
            for _ in keywords
        ]
        with ThreadPoolExecutor(max_workers=10) as executor:
            for search_type, index, result in executor.map(check_search, searches):
                if search_type == "organic":
                    rankings[index] = result
                else:
                    result["radius_m"] = client["local_rank_radius_m"]
                    local_rankings[index] = result

        def status_for(results):
            successes = sum(
                item["status"] in {"found", "not_found"} for item in results
            )
            if successes == len(results):
                return "available"
            if successes:
                return "partial"
            return "website_required" if all(
                item["status"] == "website_required" for item in results
            ) else "error"

        ranking_status = status_for(rankings)
        local_ranking_status = status_for(local_rankings)

    providers_available = ranking_status in {"available", "partial"} or (
        local_ranking_status in {"available", "partial"}
    )
    if not api_key and not providers_available:
        if ranking_status == "website_required" and local_ranking_status not in {
            "available", "partial"
        }:
            return jsonify(error="Add the client's website to check organic positions."), 409
        errors = [
            item.get("error")
            for item in rankings + local_rankings
            if item.get("error")
        ]
        message = " ".join(dict.fromkeys(errors)) or "No keywords are configured."
        return jsonify(error=message), 502

    event_counts = None
    if website_summary["tracking_available"]:
        event_counts = {
            "page_views": website_summary["page_views"],
            "phone_clicks": website_summary["phone_clicks"],
            "directions_clicks": website_summary["directions_clicks"],
            "outbound_clicks": website_summary["outbound_clicks"],
        }
    context = {
        "business": {
            "name": client["business_name"],
            "category": client["category"],
            "service_area": [
                value
                for value in (client["city"], client["region"], client["country"])
                if value
            ],
            "user_entered_keywords": keywords,
        },
        "period_days": days,
        "first_party_website_event_counts": event_counts,
    }
    if ranking_status in {"available", "partial"}:
        context["organic_search_positions"] = [
            {
                "keyword_index": index,
                "status": ranking["status"],
                "position": ranking["position"],
                "results_checked": ranking.get("results_checked"),
            }
            for index, ranking in enumerate(rankings)
        ]
    if local_ranking_status in {"available", "partial"}:
        context["local_search_positions"] = [
            {
                "keyword_index": index,
                "status": ranking["status"],
                "position": ranking["position"],
                "results_checked": ranking.get("results_checked"),
                "radius_m": ranking["radius_m"],
            }
            for index, ranking in enumerate(local_rankings)
        ]
    insights = None
    ai_error = None
    if api_key:
        try:
            insights = generate_insights(
                context,
                api_key,
                os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip(),
            )
        except OpenAIInsightError as error:
            ai_error = str(error)
            if not providers_available:
                errors = [
                    item.get("error")
                    for item in rankings + local_rankings
                    if item.get("error")
                ]
                provider_error = " ".join(dict.fromkeys(errors))
                if not provider_error:
                    provider_error = "SerpApi positions could not be checked."
                return jsonify(error=ai_error + " " + provider_error), 502
    else:
        ai_error = "Set OPENAI_API_KEY to generate AI suggestions."

    def fallback_keyword_suggestion(ranking, local_ranking):
        positions = []
        if ranking["status"] == "found":
            positions.append("organic position #" + str(ranking["position"]))
        if local_ranking["status"] == "found":
            positions.append(
                "local position #"
                + str(local_ranking["position"])
                + " within "
                + str(local_ranking["radius_m"] / 1000)
                + " km"
            )
        if positions:
            return (
                "Your business matched at "
                + " and ".join(positions)
                + ". Improve the relevant page and keep local listing details accurate."
            )
        if (
            ranking["status"] == "not_found"
            or local_ranking["status"] == "not_found"
        ):
            return (
                "Review whether a useful, dedicated page and accurate local "
                "business listing target this search."
            )
        return None

    keyword_suggestions = (
        insights.pop("keyword_suggestions") if insights is not None
        else [
            {
                "keyword": keyword,
                "suggestion": fallback_keyword_suggestion(ranking, local_ranking),
            }
            for keyword, ranking, local_ranking in zip(
                keywords, rankings, local_rankings
            )
        ]
    )
    general_suggestions = (
        insights.pop("general_suggestions") if insights is not None
        else [
            "Use a dedicated page with helpful, original information for each important service and location.",
            "Check that the page title, headings, and business details clearly match the search and service area.",
        ]
    )
    for suggestion, ranking, local_ranking in zip(
        keyword_suggestions, rankings, local_rankings
    ):
        suggestion["ranking"] = ranking
        suggestion["local_ranking"] = local_ranking
    website_insights_generator = "openai" if ai_error is None else "application"
    if event_counts is None:
        tracking_insight = {
            "title": "Set up website tracking",
            "observation": "No website is configured for this client.",
            "evidence": "Website event data is unavailable.",
            "recommendation": "Add the client's website and install the first-party tracker.",
        }
    elif not any(event_counts.values()):
        tracking_insight = {
            "title": "Check website tracking",
            "observation": "No website events were recorded for this period.",
            "evidence": "0 recorded page-view, phone-link, directions-link, and outbound-link events.",
            "recommendation": (
                "Verify the tracker is installed on the client's site with the correct "
                "client ID and exact website origin. Visit the site and refresh website activity."
            ),
        }
    else:
        tracking_insight = None

    if not event_counts or not any(event_counts.values()):
        website_insights_generator = (
            "openai_and_application" if ai_error is None else "application"
        )
        if event_counts is None:
            tracking_summary = "Website activity is unavailable because no website is configured."
        else:
            tracking_summary = (
                "No website events were recorded in the last "
                + str(days)
                + " days. This does not establish how many visitors or interactions occurred."
            )
        insights_for_period = insights["insights"] if insights is not None else []
    else:
        tracking_summary = None
        insights_for_period = insights["insights"] if insights is not None else []

    if insights is None:
        insights = {
            "summary": (
                tracking_summary
                if tracking_summary
                else "Search positions were checked. Review the keyword results and recommendations below."
            ),
            "insights": insights_for_period,
        }
    elif tracking_summary:
        insights["summary"] = tracking_summary
        insights["insights"] = insights_for_period

    successful_rankings = [
        ranking for ranking in rankings
        if ranking["status"] in {"found", "not_found"}
    ]
    if successful_rankings and tracking_summary:
        found_count = sum(
            ranking["status"] == "found" for ranking in successful_rankings
        )
        insights["insights"].append({
            "title": "Organic search visibility",
            "observation": (
                "Your website appeared on the first page for "
                + str(found_count)
                + " of "
                + str(len(successful_rankings))
                + " completed keyword searches."
            ),
            "evidence": (
                str(found_count)
                + " found on the first page; "
                + str(len(successful_rankings) - found_count)
                + " not found on the first page."
            ),
            "recommendation": (
                "Review the keyword cards and prioritize useful, dedicated pages "
                "for searches where your website was not found."
            ),
        })
    successful_local_rankings = [
        ranking for ranking in local_rankings
        if ranking["status"] in {"found", "not_found"}
    ]
    if successful_local_rankings and tracking_summary:
        found_local_count = sum(
            ranking["status"] == "found"
            for ranking in successful_local_rankings
        )
        insights["insights"].append({
            "title": "Nearby local visibility",
            "observation": (
                "The business listing matched within the selected radius for "
                + str(found_local_count)
                + " of "
                + str(len(successful_local_rankings))
                + " completed local searches."
            ),
            "evidence": (
                str(found_local_count)
                + " matched; "
                + str(len(successful_local_rankings) - found_local_count)
                + " not matched among returned nearby listings."
            ),
            "recommendation": (
                "Review local listing accuracy and prioritize keywords without "
                "a nearby listing match."
            ),
        })
    if tracking_insight:
        insights["insights"].append(tracking_insight)
    if ai_error is not None and not tracking_insight:
        insights["insights"].append({
            "title": "AI suggestions unavailable",
            "observation": "Search results may still be available, but AI suggestions could not be generated.",
            "evidence": ai_error,
            "recommendation": "Check the OpenAI API key, account quota, and server logs, then try again.",
        })
    return jsonify(
        generated_at=datetime.now(timezone.utc).isoformat(),
        period_days=days,
        source="first_party_website_analytics_and_user_entered_business_details",
        generator="openai" if ai_error is None else None,
        ai_error=ai_error,
        website_insights_generator=website_insights_generator,
        ranking_status=ranking_status,
        ranking_source=(
            "serpapi_google_organic_and_maps_local"
            if providers_available else None
        ),
        ranking_location=location,
        ranking_device="mobile",
        organic_search_radius_m=min(client["local_rank_radius_m"], 1000),
        local_rank_radius_m=client["local_rank_radius_m"],
        ranking_coordinates_configured=(
            client["latitude"] is not None and client["longitude"] is not None
        ),
        local_ranking_status=local_ranking_status,
        keyword_suggestions=keyword_suggestions,
        general_suggestions=general_suggestions,
        insights=insights,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
