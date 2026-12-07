import json
import os
import tempfile
import unittest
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
from serpapi_local_search import search_local_keyword  # noqa: E402
from serpapi_search import SerpApiError, search_keyword  # noqa: E402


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
            "/api/clients/<int:client_id>/osm-map",
            "/api/clients/<int:client_id>/osm-map-insights",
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

    def test_serp_insights_work_without_openai_or_website_events(self):
        created, headers = self.create_client()

        def fake_search(keyword, website, location, language, key, **options):
            self.assertEqual(website, "https://northstar.example")
            self.assertEqual(location, "Portland, Oregon, United States")
            self.assertEqual(options, {"latitude": 45.52, "longitude": -122.68, "radius_m": 1000})
            found = keyword == "dentist near me"
            return {
                "status": "found" if found else "not_found",
                "position": 3 if found else None,
                "results_checked": 10,
                "checked_at": "2026-01-01T00:00:00+00:00",
            }

        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": ""}), \
             patch("app.search_keyword", side_effect=fake_search) as search:
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights", headers=headers
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        self.assertEqual(data["source"], "organic_and_ai_insights")
        self.assertEqual(data["ranking_status"], "available")
        self.assertEqual(search.call_count, 2)
        self.assertIn("1 of 2 completed", data["insights"]["summary"])
        self.assertEqual(
            [(item["keyword"], item["ranking"]["status"], item["ranking"]["position"])
             for item in data["keyword_suggestions"]],
            [("dentist near me", "found", 3), ("Portland dentist", "not_found", None)],
        )
        self.assertNotIn("tracking", json.dumps(data).lower())
        self.assertNotIn("local_ranking", json.dumps(data))

    def test_serp_insights_report_partial_and_total_provider_failures(self):
        created, headers = self.create_client()

        def fake_search(keyword, *args, **kwargs):
            if keyword == "dentist near me":
                return {"status": "found", "position": 2, "results_checked": 8}
            raise SerpApiError("SerpApi quota reached.")

        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp"}), \
             patch("app.search_keyword", side_effect=fake_search):
            partial = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights", headers=headers
            )
        self.assertEqual(partial.status_code, 200)
        self.assertEqual(partial.get_json()["ranking_status"], "partial")
        self.assertIn("1 of 1 completed", partial.get_json()["insights"]["summary"])
        self.assertIn("quota", partial.get_json()["keyword_suggestions"][1]["ranking"]["error"])

        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp"}), \
             patch("app.search_keyword", side_effect=SerpApiError("SerpApi quota reached.")):
            failed = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights", headers=headers
            )
        self.assertEqual(failed.status_code, 502)
        self.assertIn("quota", failed.get_json()["error"])

    def test_serp_insights_require_key_and_website(self):
        created, headers = self.create_client()
        url = "/api/clients/" + str(created["id"]) + "/website-insights"
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "", "OPENAI_API_KEY": ""}):
            missing_key = self.client.post(url, headers=headers)
        self.assertEqual(missing_key.status_code, 503)
        self.assertIn("SERPAPI_API_KEY", missing_key.get_json()["error"])

        with database() as connection:
            connection.execute("UPDATE clients SET website = '' WHERE id = ?", (created["id"],))
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp"}), \
             patch("app.search_keyword") as search:
            missing_website = self.client.post(url, headers=headers)
        self.assertEqual(missing_website.status_code, 409)
        self.assertIn("website", missing_website.get_json()["error"])
        search.assert_not_called()

        with database() as connection:
            connection.execute(
                "UPDATE clients SET website = ?, latitude = NULL WHERE id = ?",
                ("https://northstar.example", created["id"]),
            )
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp"}), \
             patch("app.search_keyword") as search:
            missing_coordinates = self.client.post(url, headers=headers)
        self.assertEqual(missing_coordinates.status_code, 409)
        self.assertIn("coordinates", missing_coordinates.get_json()["error"])
        search.assert_not_called()

    def test_serp_insights_preserve_all_fifty_keywords(self):
        keywords = ["keyword " + str(index) for index in range(50)]
        created, headers = self.create_client(payload=dict(self.valid_client(), keywords=keywords))
        result = {"status": "not_found", "position": None, "results_checked": 0}
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp"}), \
             patch("app.search_keyword", return_value=result) as search:
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights", headers=headers
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["keyword"] for item in response.get_json()["keyword_suggestions"]], keywords
        )
        self.assertEqual(search.call_count, 50)

    def test_openai_insights_use_organic_and_aggregate_data_without_maps(self):
        created, headers = self.create_client()
        model_output = {
            "summary": "Review the search visibility.",
            "insights": [],
            "keyword_suggestions": [
                {"keyword_index": 1, "suggestion": "Second suggestion"},
                {"keyword_index": 0, "suggestion": "First suggestion"},
            ],
            "general_suggestions": ["Review useful content."],
        }
        openai_response = Mock(ok=True)
        openai_response.json.return_value = {
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(model_output)}
            ]}]
        }
        ranking = {"status": "found", "position": 3, "results_checked": 10}
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": "test-openai"}), \
             patch("app.search_keyword", return_value=ranking) as search, \
             patch("openai_insights.requests.post", return_value=openai_response) as post:
            response = self.client.post(
                "/api/clients/" + str(created["id"]) + "/website-insights?days=7",
                headers=headers,
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        self.assertEqual(data["generator"], "openai")
        self.assertEqual(data["insights"]["summary"], model_output["summary"])
        self.assertEqual([item["suggestion"] for item in data["keyword_suggestions"]],
                         ["First suggestion", "Second suggestion"])
        self.assertEqual(search.call_count, 2)
        request = post.call_args.kwargs["json"]
        context = json.loads(request["input"][1]["content"][0]["text"])
        self.assertEqual(context["period_days"], 7)
        self.assertEqual(context["first_party_website_event_counts"]["page_views"], 0)
        self.assertEqual(len(context["organic_search_positions"]), 2)
        self.assertNotIn("local_search_positions", context)
        self.assertNotIn("contact_email", json.dumps(context))
        self.assertNotIn("northstar.example", json.dumps(context))

    def test_openai_only_and_openai_failure_keep_other_provider_working(self):
        created, headers = self.create_client()
        url = "/api/clients/" + str(created["id"]) + "/website-insights"
        ai_result = {
            "summary": "AI summary", "insights": [],
            "keyword_suggestions": [
                {"keyword": "dentist near me", "suggestion": "First"},
                {"keyword": "Portland dentist", "suggestion": "Second"},
            ],
            "general_suggestions": ["Review content."],
        }
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "", "OPENAI_API_KEY": "test-openai"}), \
             patch("app.generate_insights", return_value=ai_result), \
             patch("app.search_keyword") as search:
            response = self.client.post(url, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["generator"], "openai")
        self.assertEqual(response.get_json()["ranking_status"], "not_configured")
        search.assert_not_called()

        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": "test-openai"}), \
             patch("app.search_keyword", return_value={"status": "found", "position": 2, "results_checked": 8}), \
             patch("openai_insights.requests.post", return_value=Mock(ok=False, status_code=429)):
            response = self.client.post(url, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["generator"], "application")
        self.assertIn("quota", response.get_json()["ai_error"].lower())
        self.assertEqual(response.get_json()["keyword_suggestions"][0]["ranking"]["position"], 2)

    def test_both_providers_failing_reports_errors_and_invalid_period_is_rejected(self):
        created, headers = self.create_client()
        url = "/api/clients/" + str(created["id"]) + "/website-insights"
        with patch.dict(os.environ, {"SERPAPI_API_KEY": "test-serp", "OPENAI_API_KEY": "test-openai"}), \
             patch("app.search_keyword", side_effect=SerpApiError("SerpApi unavailable")), \
             patch("openai_insights.requests.post", return_value=Mock(ok=False, status_code=429)):
            invalid = self.client.post(url + "?days=invalid", headers=headers)
            response = self.client.post(url, headers=headers)
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(response.status_code, 502)
        self.assertIn("SerpApi unavailable", response.get_json()["error"])
        self.assertIn("OpenAI", response.get_json()["error"])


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
