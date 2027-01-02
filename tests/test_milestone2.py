# File: tests/test_milestone2.py
# Purpose: Automated tests for Milestone 2 API endpoints, CSV/GeoJSON exports, analytics, timeline & static assets.

import importlib
import json
import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app import create_app

routes_module = importlib.import_module("app.routes")


class TestMilestone2API:
    def setup_method(self):
        routes_module._schema_is_v2 = True
        self.app = create_app()
        self.client = self.app.test_client()

    def _sample_row(self):
        return {
            "requestid": 1962,
            "requesttype": "Pothole",
            "sourcerequestid": "R2026-33079",
            "description": "Potholes before H1 East Exit 8A",
            "requestdate": datetime(2026, 12, 31, 9, 57),
            "streetaddress": "H1 E",
            "city": "Waipahu",
            "zipcode": "96797",
            "latitude": 21.385249,
            "longitude": -158.007624,
            "geocodeprecision": "zip_centroid",
            "closedat": None,
            "statusname": "Received",
        }

    def test_requests_filters_and_csv_export(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = [self._sample_row()]
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get(
                "/api/requests?category=Pothole&status=open_only&city=Waipahu&zip=96797"
                "&desc=H1&start=2026-12-01&end=2026-12-31&format=csv"
            )

        assert res.status_code == 200
        assert "text/csv" in res.content_type
        assert "honolulu_311_requests.csv" in res.headers.get("Content-Disposition", "")
        csv_text = res.get_data(as_text=True)
        assert "source_request_id,request_type,status" in csv_text
        assert "R2026-33079,Pothole,Received" in csv_text

        executed_sql, executed_params = mock_cur.execute.call_args[0]
        assert "LOWER(sr.requesttype) = LOWER(%s)" in executed_sql
        assert "NOT IN" in executed_sql
        assert "INTERVAL '1 day'" in executed_sql
        assert "Waipahu" in executed_params
        assert "96797" in executed_params

    def test_requests_geojson_download_headers(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = [self._sample_row()]
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/requests?status=active&format=geojson")

        assert res.status_code == 200
        assert "application/geo+json" in res.content_type
        assert "honolulu_311_requests.geojson" in res.headers.get("Content-Disposition", "")
        payload = json.loads(res.get_data(as_text=True))
        assert payload["type"] == "FeatureCollection"
        assert len(payload["features"]) == 1

    def test_api_filters_endpoint(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.side_effect = [
            [{"name": "Pothole", "count": 302}],
            [{"name": "Received", "count": 959}, {"name": "Closed", "count": 790}],
            [{"name": "Honolulu", "count": 1071}],
            [{"name": "96815", "count": 150}],
        ]
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/filters")

        assert res.status_code == 200
        body = res.get_json()
        assert body["categories"] == [{"name": "Pothole", "count": 302}]
        assert len(body["statuses"]) == 2
        assert body["cities"][0]["name"] == "Honolulu"
        assert body["zip_codes"][0]["name"] == "96815"

    def test_api_request_timeline_found_and_resolution_hours(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = {
            "requestid": 55,
            "sourcerequestid": "R2026-31000",
            "requesttype": "Streetlight",
            "requestdate": datetime(2026, 12, 20, 10, 0),
            "closedat": datetime(2026, 12, 22, 10, 0),
            "hasmeasuredresolution": True,
            "statusname": "Closed",
        }
        mock_cur.fetchall.return_value = [
            {"old_status": None, "new_status": "Received", "changedat": datetime(2026, 12, 20, 10, 0)},
            {"old_status": "Received", "new_status": "Closed", "changedat": datetime(2026, 12, 22, 10, 0)},
        ]
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/requests/55/timeline")

        assert res.status_code == 200
        body = res.get_json()
        assert body["request_id"] == 55
        assert body["is_closed"] is True
        assert body["resolution_hours"] == 48.0
        assert len(body["events"]) == 2

    def test_api_request_timeline_not_found(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = None
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/requests/999999/timeline")

        assert res.status_code == 404

    def test_api_analytics_endpoint(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = {
            "live_total": 1962,
            "live_open": 1150,
            "live_in_progress": 183,
            "live_closed": 812,
            "live_aged_out": 0,
            "all_time_total": 8411,
            "all_time_closed": 4200,
            "resolution_sample_count": 10,
            "total_resolution_hours": 365.0,
        }
        mock_cur.fetchall.side_effect = [
            [{"category": "Pothole", "total": 302, "open": 180, "closed": 122}],
            [{"status": "Received", "count": 959}],
            [{"category": "Pothole", "sample_count": 10, "avg_hours": 36.5}],
            [
                {"yearmonth": "2025-06", "total": 1200, "closed": 900, "open_or_other": 300},
                {"yearmonth": "2026-12", "total": 1962, "closed": 812, "open_or_other": 1150},
            ],
        ]
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/analytics?city=Honolulu")

        assert res.status_code == 200
        body = res.get_json()
        assert body["kpis"]["live_total"] == 1962
        assert body["kpis"]["all_time_total"] == 8411
        assert body["kpis"]["avg_resolution_hours"] == 36.5
        assert len(body["monthly_trends"]) == 2
        assert body["resolution_by_category"][0]["avg_hours"] == 36.5

    def test_index_renders_and_neighborhood_geojson_valid(self):
        res = self.client.get("/")
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert "/static/css/styles.css" in html
        assert "/static/js/map.js" in html
        assert "Honolulu 311 Explorer" in html
        assert html.index('id="toggleAnalyticsBtn"') < html.index('id="modeClusters"')
        assert 'id="exportMenuBtn"' in html
        assert "Download CSV" in html
        assert "Download GeoJSON" in html
        assert 'id="toggleFiltersBtn"' in html
        assert "mobile-only" not in html
        assert 'id="legendToggleBtn"' in html
        assert 'id="legendBody"' in html

        nb_path = os.path.join(ROOT_DIR, "app", "static", "data", "neighborhood_boards.geojson")
        assert os.path.exists(nb_path)
        with open(nb_path, "r", encoding="utf-8") as fh:
            nb_data = json.load(fh)
        assert nb_data["type"] == "FeatureCollection"
        assert len(nb_data["features"]) >= 100
        first_props = nb_data["features"][0]["properties"]
        assert "board_num" in first_props
        assert "towns" in first_props
