# File: tests/test_milestone1.py
# Purpose: Automated unit, route, and integration smoke tests for Milestone 1.

import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INGESTION_DIR = os.path.join(ROOT_DIR, "ingestion")
for p in (ROOT_DIR, INGESTION_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import geocoder
import ingest_311_data
from app import create_app
import importlib
routes_module = importlib.import_module("app.routes")


class TestDateParsing:
    def test_honolulu_primary_format_morning(self):
        # Dec 29, 2026 8:37 AM HST (UTC-10) -> 18:37 UTC
        dt = ingest_311_data.parse_honolulu_date("December 29, 2026 at 8:37 AM")
        assert dt == datetime(2026, 12, 29, 18, 37)

    def test_honolulu_primary_format_evening_rollover(self):
        # Nov 30, 2026 10:56 PM HST -> Dec 1, 2026 08:56 UTC
        dt = ingest_311_data.parse_honolulu_date("November 30, 2026 at 10:56 PM")
        assert dt == datetime(2026, 12, 1, 8, 56)

    def test_iso_format_with_z(self):
        dt = ingest_311_data.parse_honolulu_date("2026-12-20T15:30:00Z")
        assert dt == datetime(2026, 12, 20, 15, 30)

    def test_iso_format_naive(self):
        dt = ingest_311_data.parse_honolulu_date("2026-12-20T15:30:00")
        assert dt == datetime(2026, 12, 20, 15, 30)

    def test_empty_and_invalid(self):
        assert ingest_311_data.parse_honolulu_date(None) is None
        assert ingest_311_data.parse_honolulu_date("") is None
        assert ingest_311_data.parse_honolulu_date("   ") is None
        assert ingest_311_data.parse_honolulu_date("not-a-date") is None


class TestGeocoder:
    def test_normalize_address_key(self):
        key = geocoder.normalize_address_key("  2401  S Beretania St ", "honolulu", "96826-1234")
        assert key == "2401 S BERETANIA ST|HONOLULU|96826"

    def test_oahu_bounding_box(self):
        assert geocoder.is_within_oahu(21.3069, -157.8583) is True
        # Mainland US
        assert geocoder.is_within_oahu(37.7749, -122.4194) is False
        # Maui (outside Oahu box)
        assert geocoder.is_within_oahu(20.7984, -156.3319) is False
        # Swapped lat/lon
        assert geocoder.is_within_oahu(-157.8583, 21.3069) is False

    def test_parse_census_csv_lon_lat_order(self):
        sample_csv = (
            '"0","2401 S Beretania St, Honolulu, HI, 96826","Match","Exact",'
            '"2401 S BERETANIA ST, HONOLULU, HI, 96826","-157.82355,21.29432","12345","L"\n'
            '"1","Nowhere St, Honolulu, HI, 96813","No_Match"\n'
            '"2","Mainland St, SF, CA, 94105","Match","Exact",'
            '"1 MAIN ST, SF, CA, 94105","-122.4194,37.7749","67890","R"\n'
        )
        parsed = geocoder.parse_census_batch_csv(sample_csv)
        assert "0" in parsed
        lat, lon, precision = parsed["0"]
        assert abs(lat - 21.29432) < 1e-5
        assert abs(lon - (-157.82355)) < 1e-5
        assert precision == "exact"
        assert "1" not in parsed
        assert "2" not in parsed  # rejected by Oahu bounds

    def test_zip_and_city_fallback_deterministic_and_bounded(self):
        for zip_code in ("96701", "96706", "96707", "96734", "96744", "96789", "96792", "96797", "96813", "96815", "96822"):
            key = geocoder.normalize_address_key("Unknown Landmark", "", zip_code)
            lat1, lon1, prec1 = geocoder.fallback_zip_or_city(key, "", zip_code)
            lat2, lon2, prec2 = geocoder.fallback_zip_or_city(key, "", zip_code)
            assert (lat1, lon1, prec1) == (lat2, lon2, prec2)
            assert prec1 == "zip_centroid"
            assert geocoder.is_within_oahu(lat1, lon1)

        city_lat, city_lon, city_prec = geocoder.fallback_zip_or_city("PARK||", "Kailua", "")
        assert city_prec == "zip_centroid"
        assert geocoder.is_within_oahu(city_lat, city_lon)

    def test_fallback_default_honolulu_when_blank(self):
        lat, lon, prec = geocoder.fallback_zip_or_city("||", "", "")
        assert prec == "zip_centroid"
        assert geocoder.is_within_oahu(lat, lon)


class TestSoda3Client:
    def test_missing_credentials_raises(self, monkeypatch):
        monkeypatch.delenv("SOCRATA_APP_TOKEN", raising=False)
        monkeypatch.delenv("SOCRATA_API_KEY_ID", raising=False)
        monkeypatch.delenv("SOCRATA_API_KEY_SECRET", raising=False)
        with pytest.raises(RuntimeError, match="SOCRATA_APP_TOKEN"):
            ingest_311_data.fetch_311_data(app_token="", api_key_id="", api_key_secret="")

    def test_multi_page_pagination_and_app_token_header(self):
        page1 = [{"id": f"R2026-{i}"} for i in range(1000)]
        page2 = [{"id": f"R2026-{i}"} for i in range(1000, 1939)]

        resp1 = MagicMock(status_code=200)
        resp1.json.return_value = page1
        resp2 = MagicMock(status_code=200)
        resp2.json.return_value = page2

        with patch("ingest_311_data.requests.post", side_effect=[resp1, resp2]) as mock_post:
            rows = ingest_311_data.fetch_311_data(app_token="test-token-123", page_size=1000)

        assert len(rows) == 1939
        assert mock_post.call_count == 2
        first_call = mock_post.call_args_list[0]
        assert first_call.kwargs["headers"]["X-App-Token"] == "test-token-123"
        assert first_call.kwargs["json"]["page"] == {"pageNumber": 1, "pageSize": 1000}
        second_call = mock_post.call_args_list[1]
        assert second_call.kwargs["json"]["page"] == {"pageNumber": 2, "pageSize": 1000}

    @pytest.mark.parametrize("status_code", [401, 403, 500])
    def test_http_error_raises_instead_of_returning_empty(self, status_code):
        resp = MagicMock(status_code=status_code, text="Forbidden or error")
        with patch("ingest_311_data.requests.post", return_value=resp):
            with patch("ingest_311_data.time.sleep"):
                with pytest.raises(RuntimeError, match=f"HTTP {status_code}"):
                    ingest_311_data.fetch_311_data(app_token="bad-token", retries=1)

    def test_main_exits_nonzero_when_token_missing(self, monkeypatch):
        monkeypatch.delenv("SOCRATA_APP_TOKEN", raising=False)
        monkeypatch.delenv("SOCRATA_API_KEY_ID", raising=False)
        monkeypatch.delenv("SOCRATA_API_KEY_SECRET", raising=False)

        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = {"runid": 42}
        mock_conn.cursor.return_value = mock_cur

        with patch("ingest_311_data.get_db_connection", return_value=mock_conn):
            with patch("ingest_311_data.ensure_v2_schema_and_migrate", return_value={"migrated": False}):
                with pytest.raises(SystemExit) as exc_info:
                    ingest_311_data.main()

        assert exc_info.value.code == 1
        assert mock_conn.close.called


class TestFlaskRoutes:
    def setup_method(self):
        routes_module._schema_is_v2 = False
        self.app = create_app()
        self.client = self.app.test_client()

    def test_api_requests_v2_geojson(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = {"1": 1}  # streetaddress exists -> v2
        mock_cur.fetchall.return_value = [
            {
                "requestid": 10,
                "requesttype": "Pothole",
                "sourcerequestid": "R2026-32013",
                "description": "Large pothole",
                "requestdate": datetime(2026, 12, 29, 18, 37),
                "streetaddress": "2401 S Beretania St",
                "city": "Honolulu",
                "zipcode": "96826",
                "latitude": 21.29432,
                "longitude": -157.82355,
                "geocodeprecision": "exact",
                "closedat": None,
                "statusname": "Received",
            }
        ]
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/requests?status=Received&type=Pothole")

        assert res.status_code == 200
        body = res.get_json()
        assert body["type"] == "FeatureCollection"
        assert len(body["features"]) == 1
        feat = body["features"][0]
        assert feat["geometry"] == {"type": "Point", "coordinates": [-157.82355, 21.29432]}
        assert feat["properties"]["service"] == "Pothole"
        assert feat["properties"]["source_request_id"] == "R2026-32013"
        assert feat["properties"]["geocode_precision"] == "exact"
        assert mock_cur.close.called
        assert mock_conn.close.called

    def test_api_requests_closes_connection_on_error(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.execute.side_effect = RuntimeError("DB query boom")
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/requests")

        assert res.status_code == 500
        assert mock_cur.close.called
        assert mock_conn.close.called

    def test_api_health_v2_payload(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.side_effect = [
            {"1": 1},  # v2 detected
            {"cnt": 1939},  # active requests
            {"row_cnt": 120, "req_total": 4500},  # monthly summary
            {"cnt": 1400},  # geocode cache
            {
                "runid": 7,
                "startedat": datetime(2026, 12, 31, 10, 0),
                "finishedat": datetime(2026, 12, 31, 10, 1),
                "runstatus": "SUCCESS",
                "recordsfetched": 1939,
                "recordsinserted": 50,
                "recordsupdated": 12,
                "recordsagedout": 4,
                "recordspruned": 8,
                "geocodedcount": 40,
                "errormessage": None,
            },
            {"finishedat": datetime(2026, 12, 31, 10, 1)},  # last success
        ]
        mock_conn.cursor.return_value = mock_cur

        with patch("app.routes.get_db_connection", return_value=mock_conn):
            res = self.client.get("/api/health")

        assert res.status_code == 200
        body = res.get_json()
        assert body["status"] == "ok"
        assert body["schema_version"] == "v2"
        assert body["counts"]["active_requests"] == 1939
        assert body["counts"]["archived_requests_total"] == 4500
        assert body["counts"]["geocode_cache_entries"] == 1400
        assert body["last_ingestion"]["run_status"] == "SUCCESS"
        assert body["last_ingestion"]["records_pruned"] == 8
        assert mock_cur.close.called
        assert mock_conn.close.called
