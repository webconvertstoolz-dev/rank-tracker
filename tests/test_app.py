import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch


DATABASE_DIRECTORY = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(
    DATABASE_DIRECTORY.name, "test-localsignal.sqlite3"
)
os.environ["ADMIN_USERNAME"] = "test-agency"
os.environ["ADMIN_PASSWORD"] = "test-only-password"
os.environ["SECRET_KEY"] = "test-only-session-secret"

from app import (  # noqa: E402
    app,
    database,
    initialize_database,
    resolve_admin_credentials,
)
from osm_map import OSMMapError, get_map_data  # noqa: E402
from serpapi_local_search import search_local_keyword  # noqa: E402
from serpapi_search import SerpApiError, search_keyword  # noqa: E402


def openai_response(insights):
    response = Mock()
    response.ok = True
    response.status_code = 200
    response.json.return_value = {
        "output": [
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": json.dumps(insights)}
                ],
            }
        ]
    }
    return response


class ClientApiTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)
        self.client = app.test_client()
        self.api_key_patch = patch.dict(
            os.environ, {"SERPAPI_API_KEY": "", "OPENAI_API_KEY": ""}
        )
        self.api_key_patch.start()
        self.addCleanup(self.api_key_patch.stop)
        with database() as connection:
            connection.execute("DELETE FROM website_event_daily")
            connection.execute("DELETE FROM rank_snapshots")
            connection.execute("DELETE FROM analytics_snapshots")
            connection.execute("DELETE FROM clients")

    def login(self):
        response = self.client.post(
            "/api/auth/login",
            json={
                "username": "test-agency",
                "password": "test-only-password",
            },
        )
        self.assertEqual(response.status_code, 200)
        return {"X-CSRF-Token": response.get_json()["csrf_token"]}

    def valid_client(self):
        return {
            "business_name": "Northstar Dental",
            "category": "Dentist",
            "contact_name": "Taylor",
            "contact_email": "taylor@example.com",
            "phone": "+1 503 555 0100",
            "website": "https://northstar.example",
            "street_address": "50 Market Street",
            "city": "Portland",
            "region": "Oregon",
            "postal_code": "97201",
            "country": "United States",
            "latitude": 45.52,
            "longitude": -122.68,
            "keywords": ["dentist near me", "Portland dentist"],
            "search_radius_m": 1000,
            "local_rank_radius_m": 3000,
            "report_frequency": "monthly",
        }

    def create_client(self, headers=None, payload=None):
        headers = headers or self.login()
        response = self.client.post(
            "/api/clients",
            json=payload or self.valid_client(),
            headers=headers,
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["client"], headers

    def test_admin_credentials_defaults_and_production_requirements(self):
        self.assertEqual(
            resolve_admin_credentials("development", None, None),
            ("user1", "user123"),
        )
        with self.assertRaises(RuntimeError):
            resolve_admin_credentials("production", None, None)

    def test_client_api_requires_admin_login(self):
        response = self.client.get("/api/clients")
        self.assertEqual(response.status_code, 401)

    def test_create_client_returns_saved_keywords_without_discovery_data(self):
        headers = self.login()
        response = self.client.post(
            "/api/clients", json=self.valid_client(), headers=headers
        )

        self.assertEqual(response.status_code, 201)
        result = response.get_json()
        self.assertNotIn("discovery", result)
        self.assertEqual(result["client"]["keywords"], [
            "dentist near me",
            "Portland dentist",
        ])
        self.assertEqual(result["client"]["search_radius_m"], 1000)
        self.assertEqual(result["client"]["local_rank_radius_m"], 3000)

    def test_client_coordinates_are_required_and_range_checked(self):
        headers = self.login()
        payload = self.valid_client()
        payload["latitude"] = 90.01
        response = self.client.post("/api/clients", json=payload, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["field"], "latitude")

        payload = self.valid_client()
        del payload["longitude"]
        response = self.client.post("/api/clients", json=payload, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["field"], "longitude")

    def test_edit_client_saves_new_coordinates_and_details(self):
        created, headers = self.create_client()
        payload = self.valid_client()
        payload["business_name"] = "Northstar Dental & Wellness"
        payload["latitude"] = 45.53
        payload["longitude"] = -122.69
        payload["keywords"] = ["Portland dental office"]

        response = self.client.put(
            "/api/clients/" + str(created["id"]),
            json=payload,
            headers=headers,
        )

        self.assertEqual(response.status_code, 200)
        updated = response.get_json()["client"]
        self.assertEqual(updated["business_name"], "Northstar Dental & Wellness")
        self.assertEqual(updated["latitude"], 45.53)
        self.assertEqual(updated["longitude"], -122.69)
        self.assertEqual(updated["keywords"], ["Portland dental office"])

    def test_radius_validation_and_update(self):
        created, headers = self.create_client()
        invalid = self.client.post(
            "/api/clients",
            json=dict(self.valid_client(), search_radius_m=5001),
            headers=headers,
        )
        self.assertEqual(invalid.status_code, 400)
        changed = self.client.patch(
            "/api/clients/" + str(created["id"]),
            json={"search_radius_m": 5000},
            headers=headers,
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.get_json()["client"]["search_radius_m"], 5000)

    def test_provider_status_never_returns_api_keys(self):
        headers = self.login()
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "test-openai-secret",
                "SERPAPI_API_KEY": "test-serp-secret",
            },
        ):
            response = self.client.get("/api/integrations/status", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["openai_configured"])
        self.assertTrue(response.get_json()["serpapi_configured"])
        self.assertNotIn("test-openai-secret", response.get_data(as_text=True))
        self.assertNotIn("test-serp-secret", response.get_data(as_text=True))
        self.assertEqual(
            set(response.get_json()),
            {"openai_configured", "serpapi_configured"},
        )
        self.assertNotIn(
            "/api/integrations/settings/dataforseo",
            [rule.rule for rule in app.url_map.iter_rules()],
        )

    def test_google_places_routes_are_removed(self):
        routes = [rule.rule for rule in app.url_map.iter_rules()]
        for route in (
            "/api/clients/<int:client_id>/competitors",
            "/api/clients/<int:client_id>/refresh",
            "/api/clients/<int:client_id>/analytics",
        ):
            self.assertNotIn(route, routes)

    def test_old_dataforseo_settings_are_removed_on_database_initialization(self):
        with database() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_settings (
                    provider TEXT PRIMARY KEY,
                    encrypted_settings TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT OR REPLACE INTO provider_settings VALUES (?, ?, ?)",
                ("dataforseo", "old-encrypted-value", "2024-01-01"),
            )

        initialize_database()

        with database() as connection:
            remaining = connection.execute(
                "SELECT COUNT(*) FROM provider_settings WHERE provider = 'dataforseo'"
            ).fetchone()[0]
        self.assertEqual(remaining, 0)

    def test_google_oauth_routes_are_not_available(self):
        response = self.client.get("/api/google/callback")
        self.assertEqual(response.status_code, 404)

    def test_website_tracker_api_remains_available(self):
        created, _ = self.create_client()
        events = [
            {"event_type": "page_view", "page_path": "/services?email=private@example.com"},
            {"event_type": "phone_click", "page_path": "/contact"},
        ]
        for event in events:
            response = self.client.post(
                "/api/website-events",
                data=json.dumps(dict(event, client_id=created["id"])),
                content_type="text/plain",
                headers={"Origin": "https://northstar.example"},
            )
            self.assertEqual(response.status_code, 204)

        with database() as connection:
            stored_paths = [
                row["page_path"]
                for row in connection.execute(
                    "SELECT page_path FROM website_event_daily "
                    "WHERE client_id = ? ORDER BY page_path",
                    (created["id"],),
                )
            ]
        self.assertEqual(stored_paths, ["/contact", "/services"])

        summary = self.client.get(
            "/api/clients/" + str(created["id"]) + "/website-analytics?days=30"
        )
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.get_json()["page_views"], 1)
        self.assertEqual(summary.get_json()["phone_clicks"], 1)

    def test_website_tracker_rejects_unconfigured_origins(self):
        created, _ = self.create_client()
        response = self.client.post(
            "/api/website-events",
            data=json.dumps(
                {
                    "client_id": created["id"],
                    "event_type": "page_view",
                    "page_path": "/",
                }
            ),
            content_type="text/plain",
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(response.status_code, 403)

        summary = self.client.get(
            "/api/clients/" + str(created["id"]) + "/website-analytics?days=30"
        )
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.get_json()["page_views"], 0)

    def test_openai_insights_receive_only_first_party_aggregate_context(self):
        created, headers = self.create_client()
        with database() as connection:
            connection.execute(
                """
                INSERT INTO website_event_daily
                    (client_id, event_date, event_type, page_path, event_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    created["id"],
                    datetime.now(timezone.utc).date().isoformat(),
                    "page_view",
                    "/services",
                    14,
                ),
            )
            connection.execute(
                """
                INSERT INTO website_event_daily
                    (client_id, event_date, event_type, page_path, event_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    created["id"],
                    datetime.now(timezone.utc).date().isoformat(),
                    "phone_click",
                    "/contact",
                    3,
                ),
            )

        model_output = {
            "summary": "The site recorded views and phone-link clicks.",
            "insights": [
                {
                    "title": "Contact engagement",
                    "observation": "The phone link was clicked three times.",
                    "evidence": "3 phone-link clicks in 30 days.",
                    "recommendation": "Review the contact page on mobile.",
                }
            ],
            "keyword_suggestions": [
                {"keyword_index": 1, "suggestion": "Describe local dental services."},
                {"keyword_index": 0, "suggestion": "Create a relevant service page."},
            ],
            "general_suggestions": ["Check that business details are consistent."],
        }
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-openai-key"}), patch(
            "openai_insights.requests.post",
            return_value=openai_response(model_output),
        ) as post:
            response = self.client.post(
                "/api/clients/"
                + str(created["id"])
                + "/website-insights?days=30",
                headers=headers,
            )

        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(
            response.get_json()["insights"]["summary"], model_output["summary"]
        )
        self.assertEqual(
            response.get_json()["insights"]["insights"],
            model_output["insights"],
        )
        self.assertEqual(response.get_json()["generator"], "openai")
        self.assertEqual(response.get_json()["ranking_status"], "not_configured")
        self.assertEqual(
            [item["keyword"] for item in response.get_json()["keyword_suggestions"]],
            created["keywords"],
        )
        request_payload = post.call_args.kwargs["json"]
        self.assertFalse(request_payload["store"])
        model_input = json.loads(
            request_payload["input"][1]["content"][0]["text"]
        )
        self.assertEqual(
            model_input["first_party_website_event_counts"]["page_views"], 14
        )
        self.assertEqual(
            model_input["first_party_website_event_counts"]["phone_clicks"], 3
        )
        self.assertEqual(
            set(model_input),
            {"business", "period_days", "first_party_website_event_counts"},
        )
        self.assertEqual(
            set(model_input["business"]),
            {"name", "category", "service_area", "user_entered_keywords"},
        )
        self.assertNotIn("competitors", model_input)
        self.assertNotIn("contact_email", model_input["business"])
        self.assertNotIn("top_pages", model_input)

    def test_openai_insights_require_api_key(self):
        created, headers = self.create_client()
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            missing_key = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights",
                headers=headers,
            )
        self.assertEqual(missing_key.status_code, 503)

    def test_serp_positions_and_ai_suggestions_are_matched_to_each_keyword(self):
        created, headers = self.create_client()
        model_output = {
            "summary": "Summary",
            "insights": [
                {
                    "title": "Organic ranking opportunity",
                    "observation": "The website appeared for one of the checked searches.",
                    "evidence": "Position 3 for dentist near me; no match for the other query.",
                    "recommendation": "Review the page targeting the second query.",
                }
            ],
            "keyword_suggestions": [
                {"keyword_index": 1, "suggestion": "Second"},
                {"keyword_index": 0, "suggestion": "First"},
            ],
            "general_suggestions": ["Review content."],
        }
        def fake_search(keyword, website, location, language, key, **options):
            self.assertEqual((website, location, language, key),
                             ("https://northstar.example", "Portland, Oregon, United States", "en", "test-serp"))
            self.assertEqual(options, {
                "latitude": 45.52,
                "longitude": -122.68,
                "radius_m": 1000,
            })
            if keyword == "dentist near me":
                return {"status": "found", "position": 3, "results_checked": 10, "checked_at": "2026-01-01T00:00:00+00:00"}
            return {"status": "not_found", "position": None, "results_checked": 10, "checked_at": "2026-01-01T00:00:00+00:00"}

        def fake_local_search(
            keyword, business_name, website, latitude, longitude, radius, language, key
        ):
            self.assertEqual(
                (business_name, website, latitude, longitude, radius, language, key),
                (
                    "Northstar Dental", "https://northstar.example", 45.52, -122.68,
                    3000, "en", "test-serp",
                ),
            )
            return {
                "status": "found" if keyword == "dentist near me" else "not_found",
                "position": 2 if keyword == "dentist near me" else None,
                "results_checked": 8,
                "radius_m": radius,
                "checked_at": "2026-01-01T00:00:00+00:00",
            }

        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": "test-openai"}), \
             patch("app.search_keyword", side_effect=fake_search) as search, \
             patch("app.search_local_keyword", side_effect=fake_local_search) as local_search, \
             patch("openai_insights.requests.post", return_value=openai_response(model_output)) as post:
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights", headers=headers
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        self.assertEqual(search.call_count, 2)
        self.assertEqual(local_search.call_count, 2)
        self.assertEqual(data["ranking_status"], "available")
        self.assertEqual(data["local_ranking_status"], "available")
        self.assertNotEqual(data["insights"]["summary"], model_output["summary"])
        self.assertIn(
            "Organic ranking opportunity",
            [item["title"] for item in data["insights"]["insights"]],
        )
        organic_insight = next(
            item for item in data["insights"]["insights"]
            if item["title"] == "Organic search visibility"
        )
        self.assertIn("1 of 2", organic_insight["observation"])
        local_insight = next(
            item for item in data["insights"]["insights"]
            if item["title"] == "Nearby local visibility"
        )
        self.assertIn("1 of 2", local_insight["observation"])
        self.assertEqual([(item["keyword"], item["ranking"]["status"], item["ranking"]["position"], item["suggestion"])
                          for item in data["keyword_suggestions"]],
                         [("dentist near me", "found", 3, "First"),
                          ("Portland dentist", "not_found", None, "Second")])
        self.assertEqual(
            [item["local_ranking"]["position"] for item in data["keyword_suggestions"]],
            [2, None],
        )
        context = json.loads(post.call_args.kwargs["json"]["input"][1]["content"][0]["text"])
        self.assertEqual(context["organic_search_positions"], [
            {"keyword_index": 0, "status": "found", "position": 3, "results_checked": 10},
            {"keyword_index": 1, "status": "not_found", "position": None, "results_checked": 10},
        ])
        self.assertEqual(context["local_search_positions"], [
            {"keyword_index": 0, "status": "found", "position": 2, "results_checked": 8, "radius_m": 3000},
            {"keyword_index": 1, "status": "not_found", "position": None, "results_checked": 8, "radius_m": 3000},
        ])
        self.assertNotIn("northstar.example", json.dumps(context))

    def test_serp_partial_failure_and_openai_failure_preserve_positions(self):
        created, headers = self.create_client()

        def fake_search(keyword, *args, **kwargs):
            if keyword == "dentist near me":
                return {"status": "found", "position": 2, "results_checked": 8, "checked_at": "2026-01-01T00:00:00+00:00"}
            raise SerpApiError("SerpApi quota or rate limit reached.")

        def fake_local_search(keyword, *args):
            if keyword == "dentist near me":
                return {
                    "status": "found", "position": 3, "results_checked": 8,
                    "radius_m": 3000,
                }
            raise SerpApiError("SerpApi local quota or rate limit reached.")

        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": "test-openai"}), \
             patch("app.search_keyword", side_effect=fake_search), \
             patch("app.search_local_keyword", side_effect=fake_local_search), \
             patch("openai_insights.requests.post", return_value=Mock(ok=False, status_code=429)):
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights", headers=headers
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        self.assertEqual(data["ranking_status"], "partial")
        self.assertEqual(data["local_ranking_status"], "partial")
        self.assertIn("quota", data["ai_error"])
        self.assertEqual(data["keyword_suggestions"][0]["ranking"]["position"], 2)
        self.assertIn("quota", data["keyword_suggestions"][1]["ranking"]["error"])
        self.assertIn("position #2", data["keyword_suggestions"][0]["suggestion"])

    def test_serp_without_openai_and_missing_website_keeps_local_positions(self):
        created, headers = self.create_client()
        result = {"status": "not_found", "position": None, "results_checked": 0,
                  "checked_at": "2026-01-01T00:00:00+00:00"}
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": ""}), \
             patch("app.search_keyword", return_value=result) as search, \
             patch("app.search_local_keyword", return_value={
                 "status": "not_found", "position": None, "results_checked": 0,
                 "radius_m": 3000,
             }) as local_search:
            response = self.client.post("/api/clients/" + str(created["id"]) + "/website-insights", headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertIn("OPENAI_API_KEY", response.get_json()["ai_error"])
            self.assertIn(
                "dedicated page",
                response.get_json()["keyword_suggestions"][0]["suggestion"],
            )
            self.assertTrue(response.get_json()["general_suggestions"])
            self.assertEqual(search.call_count, 2)
            self.assertEqual(local_search.call_count, 2)
            with database() as connection:
                connection.execute("UPDATE clients SET website = '' WHERE id = ?", (created["id"],))
            missing = self.client.post("/api/clients/" + str(created["id"]) + "/website-insights", headers=headers)
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.get_json()["ranking_status"], "website_required")
        self.assertEqual(missing.get_json()["local_ranking_status"], "available")
        self.assertEqual(search.call_count, 2)
        self.assertEqual(local_search.call_count, 4)

    def test_both_providers_failing_reports_both_errors(self):
        created, headers = self.create_client()
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": "test-openai"}), \
             patch("app.search_keyword", side_effect=SerpApiError("SerpApi quota reached.")), \
             patch("app.search_local_keyword", side_effect=SerpApiError("SerpApi local quota reached.")), \
             patch("openai_insights.requests.post", return_value=Mock(ok=False, status_code=429)):
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights", headers=headers
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("OpenAI", response.get_json()["error"])
        self.assertIn("SerpApi", response.get_json()["error"])

    def test_zero_recorded_events_still_generate_keyword_suggestions(self):
        created, headers = self.create_client()
        model_output = {
            "summary": "Visitors are not interacting.",
            "insights": [
                {
                    "title": "Service keyword focus",
                    "observation": "The saved keywords identify the business's service area.",
                    "evidence": "Two user-entered keywords are configured.",
                    "recommendation": "Make the service and location clear on the matching page.",
                }
            ],
            "keyword_suggestions": [
                {"keyword_index": 0, "suggestion": "Review the service page."},
                {"keyword_index": 1, "suggestion": "Describe the local service area."},
            ],
            "general_suggestions": ["Review the site's service information."],
        }
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-openai-key"}), patch(
            "openai_insights.requests.post", return_value=openai_response(model_output)
        ) as post:
            no_events = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights?days=7",
                headers=headers,
            )
        self.assertEqual(no_events.status_code, 200, no_events.get_json())
        response = no_events.get_json()
        self.assertEqual(response["generator"], "openai")
        self.assertEqual(response["website_insights_generator"], "openai_and_application")
        self.assertIn("7 days", response["insights"]["summary"])
        self.assertIn("does not establish", response["insights"]["summary"])
        tracking_insight = next(
            item for item in response["insights"]["insights"]
            if item["title"] == "Check website tracking"
        )
        self.assertIn("tracker", tracking_insight["recommendation"])
        self.assertIn(
            "Service keyword focus",
            [item["title"] for item in response["insights"]["insights"]],
        )
        self.assertEqual(len(response["keyword_suggestions"]), len(created["keywords"]))
        self.assertEqual(response["general_suggestions"], model_output["general_suggestions"])
        self.assertNotIn("Visitors are not interacting", json.dumps(response))
        post.assert_called_once()

    def test_keyword_insights_work_without_a_website(self):
        created, headers = self.create_client(payload=dict(self.valid_client(), website=""))
        model_output = {
            "summary": "Not used without website data.",
            "insights": [],
            "keyword_suggestions": [
                {"keyword_index": 0, "suggestion": "Describe the service."},
                {"keyword_index": 1, "suggestion": "Describe the local area."},
            ],
            "general_suggestions": ["Review the business description."],
        }
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-openai-key"}), patch(
            "openai_insights.requests.post", return_value=openai_response(model_output)
        ) as post:
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights",
                headers=headers,
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertIn(
            "no website is configured",
            response.get_json()["insights"]["summary"].lower(),
        )
        self.assertNotEqual(
            response.get_json()["insights"]["summary"],
            model_output["summary"],
        )
        self.assertIn(
            "Set up website tracking",
            [item["title"] for item in response.get_json()["insights"]["insights"]],
        )
        context = json.loads(post.call_args.kwargs["json"]["input"][1]["content"][0]["text"])
        self.assertIsNone(context["first_party_website_event_counts"])

    def test_keyword_insights_reject_missing_or_duplicate_keywords(self):
        created, headers = self.create_client()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-openai-key"}):
            for suggestions in (
                [{"keyword_index": 0, "suggestion": "One"}],
                [{"keyword_index": 0, "suggestion": "One"},
                 {"keyword_index": 0, "suggestion": "Duplicate"}],
            ):
                output = {
                    "summary": "Summary", "insights": [],
                    "keyword_suggestions": suggestions, "general_suggestions": ["Review content."],
                }
                with self.subTest(suggestions=suggestions), patch(
                    "openai_insights.requests.post", return_value=openai_response(output)
                ):
                    response = self.client.post(
                        "/api/clients/" + str(created["id"]) + "/website-insights",
                        headers=headers,
                    )
                self.assertEqual(response.status_code, 502)
                self.assertIn("keyword", response.get_json()["error"].lower())

    def test_keyword_insights_include_all_fifty_keywords(self):
        keywords = ["keyword " + str(index) for index in range(50)]
        created, headers = self.create_client(payload=dict(self.valid_client(), keywords=keywords))
        output = {
            "summary": "Summary",
            "insights": [],
            "keyword_suggestions": [
                {"keyword_index": index, "suggestion": "Review this topic."}
                for index in reversed(range(50))
            ],
            "general_suggestions": ["Review site content."],
        }
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), patch(
            "openai_insights.requests.post", return_value=openai_response(output)
        ):
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights",
                headers=headers,
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(
            [item["keyword"] for item in response.get_json()["keyword_suggestions"]],
            keywords,
        )

    def test_keyword_insights_surface_openai_quota_errors(self):
        created, headers = self.create_client()
        failed_response = Mock(ok=False, status_code=429)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), patch(
            "openai_insights.requests.post", return_value=failed_response
        ):
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights",
                headers=headers,
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("quota", response.get_json()["error"])

    def test_insights_reject_invalid_nested_model_output(self):
        created, headers = self.create_client()
        with database() as connection:
            connection.execute(
                "INSERT INTO website_event_daily VALUES (?, ?, ?, ?, ?)",
                (created["id"], datetime.now(timezone.utc).date().isoformat(),
                 "page_view", "/", 1),
            )
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-openai-key"}), patch(
            "openai_insights.requests.post",
            return_value=openai_response({"summary": "Summary", "insights": [{}]}),
        ):
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights",
                headers=headers,
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("invalid insight structure", response.get_json()["error"])

    def test_osm_map_filters_category_radius_and_reports_coverage(self):
        created, headers = self.create_client()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "map.osm"
            path.write_text(
                """<osm version="0.6"><bounds minlat="45.51" minlon="-122.69" maxlat="45.53" maxlon="-122.67"/>
                <node id="1" lat="45.521" lon="-122.68"><tag k="name" v="Nearby Dental"/><tag k="amenity" v="dentist"/></node>
                <node id="2" lat="45.52" lon="-122.68"><tag k="name" v="Northstar Dental"/><tag k="amenity" v="dentist"/></node>
                <node id="3" lat="45.521" lon="-122.68"><tag k="name" v="Cafe"/><tag k="amenity" v="cafe"/></node>
                <node id="4" lat="45.5299" lon="-122.68"><tag k="name" v="Far Dental"/><tag k="amenity" v="dentist"/></node>
                <node id="5" lat="45.522" lon="-122.681"/>
                <node id="6" lat="45.522" lon="-122.679"/>
                <way id="7"><nd ref="5"/><nd ref="6"/><tag k="name" v="Way Dental"/><tag k="amenity" v="dentist"/></way>
                <way id="8"><nd ref="1"/><nd ref="5"/><tag k="highway" v="residential"/></way>
                <way id="9"><nd ref="missing"/><tag k="name" v="Missing"/><tag k="amenity" v="dentist"/></way>
                <relation id="10"><tag k="name" v="Relation"/><tag k="amenity" v="dentist"/></relation></osm>""",
                encoding="utf-8",
            )
            with patch("app.OSM_MAP_PATH", path):
                result = self.client.get(
                    "/api/clients/" + str(created["id"]) + "/osm-map",
                    headers=headers,
                )
            self.assertEqual(result.status_code, 200, result.get_json())
            payload = result.get_json()
            self.assertEqual(payload["coverage"], "partial")
            self.assertEqual(
                [item["name"] for item in payload["matches"]],
                ["Nearby Dental", "Way Dental"],
            )
            self.assertEqual(len(payload["roads"]), 1)
            self.assertEqual(payload["omitted_named_features"], 2)
            self.assertLess(payload["matches"][0]["distance_m"], 150)
            alias = get_map_data(path, dict(created, category="dental clinic"))
            self.assertEqual(len(alias["matches"]), 2)
            outside = get_map_data(path, dict(created, latitude=0, longitude=0))
            self.assertEqual(outside["coverage"], "outside")
            self.assertEqual(outside["matches"], [])
        with self.assertRaises(OSMMapError):
            get_map_data(path, created)

    def test_osm_map_insights_send_only_aggregate_data(self):
        created, headers = self.create_client()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "map.osm"
            path.write_text(
                """<osm version="0.6"><meta osm_base="2026-01-01T00:00:00Z"/>
                <bounds minlat="45.4" minlon="-122.8" maxlat="45.6" maxlon="-122.5"/>
                <node id="1" lat="45.521" lon="-122.68"><tag k="name" v="Private Name"/><tag k="amenity" v="dentist"/></node></osm>""",
                encoding="utf-8",
            )
            output = {"summary": "One mapped match.", "insights": []}
            with patch("app.OSM_MAP_PATH", path), patch.dict(
                os.environ, {"OPENAI_API_KEY": "test-key"}
            ), patch("openai_insights.requests.post", return_value=openai_response(output)) as post:
                response = self.client.post(
                    "/api/clients/" + str(created["id"]) + "/osm-map-insights",
                    headers=headers,
                )
                self.assertEqual(response.status_code, 200, response.get_json())
                body = post.call_args.kwargs["json"]
                context = json.loads(body["input"][1]["content"][0]["text"])
                self.assertEqual(context["osm_named_category_matches"], 1)
                self.assertEqual(context["osm_coverage"], "complete")
                self.assertEqual(context["osm_data_timestamp"], "2026-01-01T00:00:00Z")
                self.assertEqual(context["first_party_website_event_counts"]["page_views"], 0)
                self.assertNotIn("Private Name", json.dumps(context))
                self.assertNotIn("45.521", json.dumps(context))
                self.assertNotIn("Northstar", json.dumps(context))
                self.assertNotIn("google", json.dumps(context).lower())

                with patch("app.get_map_data", return_value={"coverage": "outside"}):
                    outside = self.client.post(
                        "/api/clients/" + str(created["id"]) + "/osm-map-insights",
                        headers=headers,
                    )
                self.assertEqual(outside.status_code, 409)
                self.assertEqual(post.call_count, 1)

    def test_osm_endpoints_require_login(self):
        self.assertEqual(self.client.get("/api/clients/1/osm-map").status_code, 401)
        self.assertEqual(self.client.post("/api/clients/1/osm-map-insights").status_code, 401)


class SerpApiTests(unittest.TestCase):
    def test_domain_matching_and_request_parameters(self):
        response = Mock(ok=True)
        response.json.return_value = {
            "search_metadata": {"status": "Success"},
            "organic_results": [
                {"link": "https://notexample.com/", "position": 1},
                {"link": "https://example.com.evil.test/", "position": 2},
                {"link": "https://blog.example.com/page", "position": 4},
                {"link": "https://www.example.com/", "position": 6},
            ],
        }
        with patch("serpapi_search.requests.get", return_value=response) as get:
            result = search_keyword("dentist", "https://www.example.com", "Portland, Oregon, United States", "en", "test-key")
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["position"], 4)
        self.assertEqual(result["results_checked"], 4)
        params = get.call_args.kwargs["params"]
        self.assertEqual((params["q"], params["location"], params["hl"], params["device"], params["start"], params["no_cache"]),
                         ("dentist", "Portland, Oregon, United States", "en", "desktop", 0, "true"))
        response.json.return_value["organic_results"] = response.json.return_value["organic_results"][:2]
        with patch("serpapi_search.requests.get", return_value=response):
            self.assertEqual(search_keyword("dentist", "https://example.com", "Portland", "en", "test")["status"], "not_found")

    def test_organic_search_uses_client_coordinates_with_supported_radius(self):
        response = Mock(ok=True)
        response.json.return_value = {
            "search_metadata": {"status": "Success"},
            "organic_results": [
                {"link": "https://example.com/", "position": 4},
            ],
        }
        with patch("serpapi_search.requests.get", return_value=response) as get:
            result = search_keyword(
                "dentist near me",
                "https://example.com",
                "Bengaluru, Karnataka, India",
                "en",
                "test",
                latitude=12.99,
                longitude=77.59,
                radius_m=3000,
            )
        self.assertEqual(result["position"], 4)
        params = get.call_args.kwargs["params"]
        self.assertEqual(
            (params["device"], params["lat"], params["lon"], params["radius"]),
            ("mobile", 12.99, 77.59, 1000),
        )
        self.assertNotIn("location", params)

    def test_local_search_filters_distance_and_matches_business(self):
        response = Mock(ok=True)
        response.json.return_value = {
            "search_metadata": {"status": "Success"},
            "local_results": [
                {
                    "title": "Nearby Dental",
                    "website": "https://nearby.example",
                    "gps_coordinates": {"latitude": 12.9901, "longitude": 77.59},
                },
                {
                    "title": "Northstar Dental",
                    "website": "https://northstar.example",
                    "gps_coordinates": {"latitude": 12.99, "longitude": 77.59},
                },
                {
                    "title": "Northstar Dental",
                    "website": "https://northstar.example",
                    "gps_coordinates": {"latitude": 13.05, "longitude": 77.59},
                },
            ],
        }
        with patch("serpapi_local_search.requests.get", return_value=response) as get:
            result = search_local_keyword(
                "dentist near me",
                "Northstar Dental",
                "https://northstar.example",
                12.99,
                77.59,
                2000,
                "en",
                "test",
            )
        self.assertEqual(
            (result["status"], result["position"], result["results_checked"]),
            ("found", 2, 2),
        )
        params = get.call_args.kwargs["params"]
        self.assertEqual(
            (params["engine"], params["type"], params["lat"], params["lon"], params["m"], params["nearby"]),
            ("google_maps", "search", 12.99, 77.59, 4000, "true"),
        )
        response.json.return_value["local_results"] = []
        with patch("serpapi_local_search.requests.get", return_value=response):
            empty_result = search_local_keyword(
                "dentist near me",
                "Northstar Dental",
                "https://northstar.example",
                12.99,
                77.59,
                2000,
                "en",
                "test",
            )
        self.assertEqual(
            (empty_result["status"], empty_result["position"], empty_result["results_checked"]),
            ("not_found", None, 0),
        )

    def test_empty_results_and_ambiguous_errors_are_distinct(self):
        response = Mock(ok=True)
        response.json.return_value = {
            "search_metadata": {"status": "Success"},
            "search_information": {"organic_results_state": "Fully empty"},
            "error": "Google hasn't returned any results for this query.",
        }
        with patch("serpapi_search.requests.get", return_value=response):
            result = search_keyword("dentist", "https://example.com", "Portland", "en", "test")
            self.assertEqual((result["status"], result["results_checked"]), ("not_found", 0))
            response.json.return_value["error"] = "Some other provider error"
            with self.assertRaises(SerpApiError):
                search_keyword("dentist", "https://example.com", "Portland", "en", "test")
            response.json.return_value["error"] = "Google hasn't returned any results for this query."
            response.json.return_value["search_metadata"]["status"] = "Error"
            with self.assertRaises(SerpApiError):
                search_keyword("dentist", "https://example.com", "Portland", "en", "test")

    def test_invalid_results_and_provider_failures_are_reported(self):
        for response, text in [
            (Mock(ok=False, status_code=429), "quota"),
            (Mock(ok=False, status_code=401), "key"),
            (Mock(ok=False, status_code=500), "HTTP 500"),
        ]:
            with self.subTest(text=text), patch("serpapi_search.requests.get", return_value=response):
                with self.assertRaisesRegex(SerpApiError, text):
                    search_keyword("dentist", "https://example.com", "Portland", "en", "test")
        response = Mock(ok=True)
        response.json.return_value = {
            "search_metadata": {"status": "Success"},
            "organic_results": [{"link": "https://example.com"}],
        }
        with patch("serpapi_search.requests.get", return_value=response):
            with self.assertRaisesRegex(SerpApiError, "incomplete"):
                search_keyword("dentist", "https://example.com", "Portland", "en", "test")
        with self.assertRaisesRegex(SerpApiError, "website"):
            search_keyword("dentist", "invalid", "Portland", "en", "test")
        with self.assertRaisesRegex(SerpApiError, "SERPAPI_API_KEY"):
            search_keyword("dentist", "https://example.com", "Portland", "en", "")


if __name__ == "__main__":
    unittest.main()
