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

from openai_insights import OpenAIInsightError, generate_insights
from serpapi_search import SerpApiError, search_keyword


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
PUBLIC_DIR = ROOT / "public"
DATABASE_PATH = Path(
    os.environ.get("DATABASE_PATH", ROOT / "instance" / "localsignal.sqlite3")
)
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


@app.post("/api/clients/<int:client_id>/website-insights")
@require_admin
def generate_client_website_insights(client_id):
    serpapi_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not serpapi_key and not openai_key:
        return jsonify(error="Set SERPAPI_API_KEY or OPENAI_API_KEY in the server environment first."), 503
    days = request.args.get("days", default="30", type=str)
    if days not in {"7", "30", "90"}:
        return jsonify(error="Choose a 7, 30, or 90 day period."), 400
    days = int(days)

    with database() as connection:
        client = connection.execute(
            "SELECT business_name, category, website, city, region, country, "
            "keywords, latitude, longitude, language_code FROM clients WHERE id = ?",
            (client_id,),
        ).fetchone()
        if not client:
            return jsonify(error="Client not found."), 404
        website_summary = get_client_website_summary(connection, client_id, days)

    keywords = json.loads(client["keywords"])
    if not keywords:
        return jsonify(error="Add at least one keyword to generate insights."), 409
    location = ", ".join(
        value for value in (client["city"], client["region"], client["country"]) if value
    )

    def check_keyword(keyword):
        try:
            return search_keyword(
                keyword, client["website"], location, client["language_code"], serpapi_key,
                latitude=client["latitude"], longitude=client["longitude"],
                radius_m=1000,
            )
        except SerpApiError as error:
            return {"status": "error", "position": None, "error": str(error)}

    if not serpapi_key:
        rankings = [{"status": "not_configured", "position": None} for _ in keywords]
    elif not client["website"]:
        rankings = [{"status": "website_required", "position": None} for _ in keywords]
    elif client["latitude"] is None or client["longitude"] is None:
        rankings = [{"status": "coordinates_required", "position": None} for _ in keywords]
    else:
        with ThreadPoolExecutor(max_workers=10) as executor:
            rankings = list(executor.map(check_keyword, keywords))

    completed = [item for item in rankings if item["status"] in {"found", "not_found"}]
    if completed:
        ranking_status = "available" if len(completed) == len(rankings) else "partial"
    else:
        ranking_status = rankings[0]["status"]

    event_counts = None
    if website_summary["tracking_available"]:
        event_counts = {
            key: website_summary[key]
            for key in ("page_views", "phone_clicks", "directions_clicks", "outbound_clicks")
        }
    context = {
        "business": {
            "name": client["business_name"],
            "category": client["category"],
            "service_area": [
                value for value in (client["city"], client["region"], client["country"])
                if value
            ],
            "user_entered_keywords": keywords,
        },
        "period_days": days,
        "first_party_website_event_counts": event_counts,
    }
    if completed:
        context["organic_search_positions"] = [
            {
                "keyword_index": index,
                "status": ranking["status"],
                "position": ranking["position"],
                "results_checked": ranking.get("results_checked"),
            }
            for index, ranking in enumerate(rankings)
        ]

    ai_result = None
    ai_error = None
    if openai_key:
        try:
            ai_result = generate_insights(
                context, openai_key, os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip()
            )
        except OpenAIInsightError as error:
            ai_error = str(error)

    if not completed and ai_result is None:
        errors = [item["error"] for item in rankings if item.get("error")]
        if ranking_status == "website_required":
            errors.append("Add the client's website to check organic positions.")
        elif ranking_status == "coordinates_required":
            errors.append("Add the client's coordinates to check organic positions.")
        if ai_error:
            errors.append(ai_error)
        message = " ".join(dict.fromkeys(errors)) or "No configured provider could generate insights."
        return jsonify(error=message), 409 if ranking_status in {"website_required", "coordinates_required"} and not ai_error else 502

    found = sum(item["status"] == "found" for item in completed)
    suggestions = []
    for keyword, ranking in zip(keywords, rankings):
        if ranking["status"] == "found":
            suggestion = (
                "Your website matched at organic position #"
                + str(ranking["position"])
                + ". Review the relevant page for this keyword."
            )
        elif ranking["status"] == "not_found":
            suggestion = (
                "Your website was not found among the results checked. "
                "Review whether a useful page targets this search."
            )
        else:
            suggestion = None
        suggestions.append({"keyword": keyword, "ranking": ranking, "suggestion": suggestion})

    if ai_result is not None:
        for item, ai_suggestion in zip(suggestions, ai_result["keyword_suggestions"]):
            item["suggestion"] = ai_suggestion["suggestion"]
        insights = {"summary": ai_result["summary"], "insights": ai_result["insights"]}
        general_suggestions = ai_result["general_suggestions"]
    else:
        insights = {
            "summary": (
                "Your website was found for " + str(found) + " of "
                + str(len(completed)) + " completed organic keyword searches."
            ),
            "insights": [],
        }
        general_suggestions = [
            "Use helpful, original information on pages relevant to each important search.",
            "Review whether page titles and headings accurately describe each service.",
        ]

    return jsonify(
        generated_at=datetime.now(timezone.utc).isoformat(),
        source="organic_and_ai_insights",
        ranking_status=ranking_status,
        generator="openai" if ai_result is not None else "application",
        ai_error=ai_error,
        keyword_suggestions=suggestions,
        general_suggestions=general_suggestions,
        insights=insights,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
