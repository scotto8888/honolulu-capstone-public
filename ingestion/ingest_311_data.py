# File: ingestion/ingest_311_data.py
# Purpose: Daily SODA3 ingestion from Honolulu 311 (jdy7-ftwe), batch geocoding,
#          status lifecycle tracking, and rolling retention maintenance.

import os
import re
import sys
import time
import traceback
from datetime import UTC, datetime, timedelta, timezone

import psycopg2.extras
import requests
from dotenv import load_dotenv

from db_connect import get_db_connection
from geocoder import USER_AGENT, _clean_text, normalize_address_key, resolve_coordinates
from schema_and_migrate import CLOSED_STATUS_NAMES, ensure_v2_schema_and_migrate

load_dotenv()

DATASET_ID = os.getenv("HONOLULU_DATASET_ID", "jdy7-ftwe")
SODA3_QUERY_URL = f"https://data.honolulu.gov/api/v3/views/{DATASET_ID}/query.json"
SOQL_QUERY = (
    "SELECT id, date_created, request_type, street, city, state, zip_code, status, description "
    "ORDER BY id ASC"
)

HST = timezone(timedelta(hours=-10))
HIGH_PRECISION_GEOCODES = {"exact", "non_exact", "nominatim"}
MIN_RECORDS_FOR_RETENTION = 50
AGED_OUT_STATUS_NAME = "Aged Out"


def parse_honolulu_date(raw_value):
    """
    Parse Honolulu 311 date_created strings into naive UTC timestamps.
    Primary live format in jdy7-ftwe: 'December 29, 2026 at 8:37 AM' (Hawaii Standard Time, UTC-10).
    Also accepts ISO-8601 and US slash formats.
    """
    if raw_value is None:
        return None
    text = re.sub(r"\s+", " ", str(raw_value)).strip()
    if not text:
        return None

    # Primary jdy7-ftwe text format (Honolulu local time, HST UTC-10 year-round)
    for fmt in ("%B %d, %Y at %I:%M %p", "%b %d, %Y at %I:%M %p", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p"):
        try:
            dt_local = datetime.strptime(text, fmt).replace(tzinfo=HST)
            return dt_local.astimezone(UTC).replace(tzinfo=None)
        except ValueError:
            continue

    # ISO-8601 fallback
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt_iso = datetime.fromisoformat(iso_candidate)
        if dt_iso.tzinfo is not None:
            return dt_iso.astimezone(UTC).replace(tzinfo=None)
        return dt_iso
    except ValueError:
        return None


def fetch_311_data(
    app_token=None,
    api_key_id=None,
    api_key_secret=None,
    page_size=1000,
    max_pages=50,
    timeout=30,
    retries=3,
):
    """Fetch all rows from Honolulu 311 SODA3 endpoint using pagination and retries."""
    if app_token is None:
        app_token = os.getenv("SOCRATA_APP_TOKEN", "").strip()
    if api_key_id is None:
        api_key_id = os.getenv("SOCRATA_API_KEY_ID", "").strip()
    if api_key_secret is None:
        api_key_secret = os.getenv("SOCRATA_API_KEY_SECRET", "").strip()

    auth = None
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if app_token:
        headers["X-App-Token"] = app_token
    if api_key_id and api_key_secret:
        auth = (api_key_id, api_key_secret)

    if not app_token and not auth:
        raise RuntimeError(
            "Missing SOCRATA_APP_TOKEN environment variable required by Socrata SODA3 API "
            "(generate a free token at https://data.honolulu.gov/profile/edit/developer_settings)."
        )

    records_by_id = {}
    for page_number in range(1, max_pages + 1):
        payload = {
            "query": SOQL_QUERY,
            "page": {"pageNumber": page_number, "pageSize": page_size},
            "includeSynthetic": False,
        }

        last_err = None
        page_rows = None
        for attempt in range(retries + 1):
            try:
                response = requests.post(
                    SODA3_QUERY_URL,
                    headers=headers,
                    auth=auth,
                    json=payload,
                    timeout=timeout,
                )
                if response.status_code == 200:
                    data = response.json()
                    if not isinstance(data, list):
                        raise RuntimeError(
                            f"Unexpected SODA3 response format (expected list, got {type(data).__name__}): {str(data)[:300]}"
                        )
                    page_rows = data
                    break
                if response.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                    wait_s = 2 ** attempt
                    print(
                        f"SODA3 HTTP {response.status_code} on page {page_number}; "
                        f"retrying in {wait_s}s ({attempt + 1}/{retries})..."
                    )
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(
                    f"SODA3 API returned HTTP {response.status_code} on page {page_number}: "
                    f"{response.text[:400]}"
                )
            except requests.RequestException as exc:
                last_err = exc
                if attempt < retries:
                    wait_s = 2 ** attempt
                    print(
                        f"Network error on SODA3 page {page_number} ({exc}); "
                        f"retrying in {wait_s}s ({attempt + 1}/{retries})..."
                    )
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(
                    f"Failed fetching SODA3 page {page_number} after {retries + 1} attempts: {last_err}"
                ) from exc

        if page_rows is None:
            raise RuntimeError(f"Failed to retrieve SODA3 page {page_number}: {last_err}")

        print(f"Fetched page {page_number}: {len(page_rows)} record(s)")
        for row in page_rows:
            rec_id = _clean_text(row.get("id"))
            if rec_id:
                records_by_id[rec_id] = row

        if len(page_rows) < page_size:
            break

    records = list(records_by_id.values())
    print(f"Total unique 311 records fetched from {DATASET_ID}: {len(records)}")
    return records


def _get_or_create_status_id(cur, status_cache, status_name):
    if status_name in status_cache:
        return status_cache[status_name]
    cur.execute(
        """
        INSERT INTO RequestStatus (statusname)
        VALUES (%s)
        ON CONFLICT (statusname) DO UPDATE SET statusname = EXCLUDED.statusname
        RETURNING statusid;
        """,
        (status_name,),
    )
    status_id = int(cur.fetchone()["statusid"])
    status_cache[status_name] = status_id
    return status_id


def upsert_records(conn, records, sync_ts):
    """Upsert fetched SODA3 records into v2 ServiceRequest table."""
    coords_by_key, geo_stats = resolve_coordinates(conn, records)

    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    inserted = 0
    updated = 0
    unchanged = 0
    unchanged_ids = []

    try:
        cur.execute("SELECT statusid, statusname FROM RequestStatus;")
        rows = cur.fetchall()
        status_cache = {r["statusname"]: int(r["statusid"]) for r in rows}
        id_to_status_name = {int(r["statusid"]): r["statusname"] for r in rows}

        source_ids = [_clean_text(r.get("id")) for r in records if _clean_text(r.get("id"))]
        existing_map = {}
        if source_ids:
            cur.execute(
                """
                SELECT
                    requestid, sourcerequestid, requesttype, description, requestdate,
                    streetaddress, city, zipcode, latitude, longitude, geocodeprecision,
                    statusid, closedat, hasmeasuredresolution
                FROM ServiceRequest
                WHERE sourcerequestid = ANY(%s);
                """,
                (source_ids,),
            )
            for row in cur.fetchall():
                existing_map[row["sourcerequestid"]] = row

        for record in records:
            source_id = _clean_text(record.get("id"))
            if not source_id:
                continue

            request_type = _clean_text(record.get("request_type")) or "Unknown"
            description = (record.get("description") or "").strip()
            request_date = parse_honolulu_date(record.get("date_created"))
            street = _clean_text(record.get("street")) or None
            city = _clean_text(record.get("city")) or None
            zip_code = (_clean_text(record.get("zip_code"))[:5]) or None
            status_name = _clean_text(record.get("status")) or "Received"

            new_status_id = _get_or_create_status_id(cur, status_cache, status_name)
            id_to_status_name[new_status_id] = status_name

            addr_key = normalize_address_key(street, city, zip_code)
            lat, lon, precision = coords_by_key.get(addr_key, (None, None, None))
            new_is_closed = status_name.lower() in CLOSED_STATUS_NAMES

            existing = existing_map.get(source_id)
            if existing is None:
                closed_at = sync_ts if new_is_closed else None
                cur.execute(
                    """
                    INSERT INTO ServiceRequest (
                        sourcerequestid, requesttype, description, requestdate,
                        streetaddress, city, zipcode, latitude, longitude, geocodeprecision,
                        statusid, closedat, hasmeasuredresolution, firstseenat, lastseenat, updatedat
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s
                    );
                    """,
                    (
                        source_id,
                        request_type[:150],
                        description,
                        request_date,
                        street[:255] if street else None,
                        city[:100] if city else None,
                        zip_code[:20] if zip_code else None,
                        lat,
                        lon,
                        precision,
                        new_status_id,
                        closed_at,
                        False,  # Already closed on first sight; do not invent resolution duration
                        sync_ts,
                        sync_ts,
                        sync_ts,
                    ),
                )
                inserted += 1
            else:
                old_status_id = int(existing["statusid"])
                old_status_name = id_to_status_name.get(old_status_id, "")
                old_is_closed = old_status_name.lower() in CLOSED_STATUS_NAMES

                if not old_is_closed and new_is_closed:
                    closed_at = sync_ts
                    has_measured = True
                elif old_is_closed and new_is_closed:
                    closed_at = existing["closedat"]
                    has_measured = bool(existing["hasmeasuredresolution"])
                else:
                    closed_at = None
                    has_measured = False

                old_addr_key = normalize_address_key(
                    existing["streetaddress"], existing["city"], existing["zipcode"]
                )
                if (
                    old_addr_key == addr_key
                    and existing["geocodeprecision"] in HIGH_PRECISION_GEOCODES
                    and precision not in HIGH_PRECISION_GEOCODES
                ):
                    lat = existing["latitude"]
                    lon = existing["longitude"]
                    precision = existing["geocodeprecision"]

                changed = (
                    old_status_id != new_status_id
                    or (existing["requesttype"] or "") != request_type[:150]
                    or (existing["description"] or "") != description
                    or existing["requestdate"] != request_date
                    or (existing["streetaddress"] or None) != (street[:255] if street else None)
                    or (existing["city"] or None) != (city[:100] if city else None)
                    or (existing["zipcode"] or None) != (zip_code[:20] if zip_code else None)
                    or (
                        existing["geocodeprecision"] != precision
                        and precision in HIGH_PRECISION_GEOCODES
                    )
                )

                if changed:
                    cur.execute(
                        """
                        UPDATE ServiceRequest
                        SET requesttype = %s,
                            description = %s,
                            requestdate = %s,
                            streetaddress = %s,
                            city = %s,
                            zipcode = %s,
                            latitude = %s,
                            longitude = %s,
                            geocodeprecision = %s,
                            statusid = %s,
                            closedat = %s,
                            hasmeasuredresolution = %s,
                            lastseenat = %s,
                            updatedat = %s
                        WHERE requestid = %s;
                        """,
                        (
                            request_type[:150],
                            description,
                            request_date,
                            street[:255] if street else None,
                            city[:100] if city else None,
                            zip_code[:20] if zip_code else None,
                            lat,
                            lon,
                            precision,
                            new_status_id,
                            closed_at,
                            has_measured,
                            sync_ts,
                            sync_ts,
                            int(existing["requestid"]),
                        ),
                    )
                    updated += 1
                else:
                    unchanged_ids.append(int(existing["requestid"]))
                    unchanged += 1

        if unchanged_ids:
            cur.execute(
                "UPDATE ServiceRequest SET lastseenat = %s WHERE requestid = ANY(%s);",
                (sync_ts, unchanged_ids),
            )

        conn.commit()
        return {
            "inserted": inserted,
            "updated": updated,
            "unchanged": unchanged,
            "geocoded_count": geo_stats["newly_geocoded"],
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def run_retention_maintenance(conn, sync_ts, fetched_count):
    """
    Daily retention sweep (runs only after a healthy fetch):
      1. Mark still-open tickets missing from the 30-day feed as 'Aged Out'.
      2. Roll up & delete Closed tickets > 30 days old.
      3. Roll up & delete any remaining detail rows > 90 days old.
    """
    if fetched_count < MIN_RECORDS_FOR_RETENTION:
        print(
            f"Skipping retention maintenance: fetched count ({fetched_count}) "
            f"below safety threshold ({MIN_RECORDS_FOR_RETENTION})."
        )
        return {"aged_out": 0, "pruned": 0}

    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute(
            """
            INSERT INTO RequestStatus (statusname)
            VALUES (%s)
            ON CONFLICT (statusname) DO UPDATE SET statusname = EXCLUDED.statusname
            RETURNING statusid;
            """,
            (AGED_OUT_STATUS_NAME,),
        )
        aged_out_status_id = int(cur.fetchone()["statusid"])

        closed_placeholders = ", ".join(["%s"] * len(CLOSED_STATUS_NAMES))

        # Step A: Mark stale open tickets as 'Aged Out'
        cur.execute(
            f"""
            UPDATE ServiceRequest sr
            SET statusid = %s,
                updatedat = %s
            FROM RequestStatus rs
            WHERE sr.statusid = rs.statusid
              AND LOWER(rs.statusname) NOT IN ({closed_placeholders})
              AND rs.statusname <> %s
              AND sr.lastseenat < (%s::TIMESTAMP - INTERVAL '3 days')
              AND COALESCE(sr.requestdate, sr.firstseenat) < (%s::TIMESTAMP - INTERVAL '30 days');
            """,
            (aged_out_status_id, sync_ts)
            + CLOSED_STATUS_NAMES
            + (AGED_OUT_STATUS_NAME, sync_ts, sync_ts),
        )
        aged_out_count = cur.rowcount

        # Step B: Atomic rollup into MonthlyRequestSummary + delete eligible rows
        cur.execute(
            f"""
            WITH eligible AS (
                SELECT
                    sr.requestid,
                    TO_CHAR(COALESCE(sr.requestdate, sr.firstseenat), 'YYYY-MM') AS yearmonth,
                    sr.requesttype,
                    NULLIF(TRIM(sr.city), '') AS city,
                    NULLIF(TRIM(sr.zipcode), '') AS zipcode,
                    rs.statusname AS finalstatus,
                    LOWER(rs.statusname) IN ({closed_placeholders}) AS is_closed,
                    CASE
                        WHEN sr.hasmeasuredresolution = TRUE
                             AND sr.closedat IS NOT NULL
                             AND sr.requestdate IS NOT NULL
                             AND sr.closedat >= sr.requestdate
                        THEN EXTRACT(EPOCH FROM (sr.closedat - sr.requestdate)) / 3600.0
                        ELSE NULL
                    END AS resolution_hours
                FROM ServiceRequest sr
                JOIN RequestStatus rs ON sr.statusid = rs.statusid
                WHERE (
                    LOWER(rs.statusname) IN ({closed_placeholders})
                    AND COALESCE(sr.closedat, sr.requestdate, sr.firstseenat) < (%s::TIMESTAMP - INTERVAL '30 days')
                ) OR (
                    COALESCE(sr.requestdate, sr.firstseenat) < (%s::TIMESTAMP - INTERVAL '90 days')
                )
            ),
            rolled_up AS (
                INSERT INTO MonthlyRequestSummary (
                    yearmonth, requesttype, city, zipcode, finalstatus,
                    requestcount, closedcount, resolutionsamplecount, totalresolutionhours, updatedat
                )
                SELECT
                    yearmonth,
                    requesttype,
                    city,
                    zipcode,
                    finalstatus,
                    COUNT(*)::INTEGER,
                    SUM(CASE WHEN is_closed THEN 1 ELSE 0 END)::INTEGER,
                    COUNT(resolution_hours)::INTEGER,
                    COALESCE(SUM(resolution_hours), 0)::DOUBLE PRECISION,
                    CURRENT_TIMESTAMP
                FROM eligible
                GROUP BY yearmonth, requesttype, city, zipcode, finalstatus
                ON CONFLICT (yearmonth, requesttype, city, zipcode, finalstatus) DO UPDATE SET
                    requestcount = MonthlyRequestSummary.requestcount + EXCLUDED.requestcount,
                    closedcount = MonthlyRequestSummary.closedcount + EXCLUDED.closedcount,
                    resolutionsamplecount = MonthlyRequestSummary.resolutionsamplecount + EXCLUDED.resolutionsamplecount,
                    totalresolutionhours = MonthlyRequestSummary.totalresolutionhours + EXCLUDED.totalresolutionhours,
                    updatedat = CURRENT_TIMESTAMP
                RETURNING 1
            ),
            deleted AS (
                DELETE FROM ServiceRequest sr
                USING eligible e
                WHERE sr.requestid = e.requestid
                RETURNING sr.requestid
            )
            SELECT COUNT(*)::INTEGER AS pruned_count FROM deleted;
            """,
            CLOSED_STATUS_NAMES + CLOSED_STATUS_NAMES + (sync_ts, sync_ts),
        )
        pruned_count = int(cur.fetchone()["pruned_count"])
        conn.commit()

        print(
            f"Retention maintenance complete: marked_aged_out={aged_out_count}, "
            f"rolled_up_and_pruned={pruned_count}"
        )
        return {"aged_out": aged_out_count, "pruned": pruned_count}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _create_run_log(conn, started_at):
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute(
            """
            INSERT INTO IngestionRunLog (startedat, runstatus)
            VALUES (%s, 'RUNNING')
            RETURNING runid;
            """,
            (started_at,),
        )
        run_id = int(cur.fetchone()["runid"])
        conn.commit()
        return run_id
    finally:
        cur.close()


def _finish_run_log(
    conn,
    run_id,
    status,
    fetched=0,
    inserted=0,
    updated=0,
    unchanged=0,
    aged_out=0,
    pruned=0,
    geocoded_count=0,
    error_message=None,
):
    cur = conn.cursor()
    try:
        finished_at = datetime.now(UTC).replace(tzinfo=None)
        cur.execute(
            """
            UPDATE IngestionRunLog
            SET finishedat = %s,
                runstatus = %s,
                recordsfetched = %s,
                recordsinserted = %s,
                recordsupdated = %s,
                recordsunchanged = %s,
                recordsagedout = %s,
                recordspruned = %s,
                geocodedcount = %s,
                errormessage = %s
            WHERE runid = %s;
            """,
            (
                finished_at,
                status,
                fetched,
                inserted,
                updated,
                unchanged,
                aged_out,
                pruned,
                geocoded_count,
                error_message[:2000] if error_message else None,
                run_id,
            ),
        )
        conn.commit()
    finally:
        cur.close()


def _run_vacuum_analyze():
    """Run VACUUM ANALYZE in autocommit mode to reclaim space after migration or pruning."""
    vac_conn = get_db_connection()
    try:
        vac_conn.autocommit = True
        cur = vac_conn.cursor()
        try:
            print("Running VACUUM ANALYZE...")
            cur.execute("VACUUM ANALYZE;")
            print("VACUUM ANALYZE complete.")
        finally:
            cur.close()
    finally:
        vac_conn.close()


def main():
    sync_ts = datetime.now(UTC).replace(tzinfo=None)
    print(f"Starting HNL 311 v2 ingestion at {sync_ts.isoformat()}Z (dataset: {DATASET_ID})")

    conn = get_db_connection()
    run_id = None
    fetched = 0
    upsert_stats = {"inserted": 0, "updated": 0, "unchanged": 0, "geocoded_count": 0}
    ret_stats = {"aged_out": 0, "pruned": 0}

    try:
        migration_info = ensure_v2_schema_and_migrate(conn)
        run_id = _create_run_log(conn, sync_ts)

        records = fetch_311_data()
        fetched = len(records)
        if fetched == 0:
            raise RuntimeError("SODA3 API returned 0 records; aborting to preserve existing data.")

        upsert_stats = upsert_records(conn, records, sync_ts)
        ret_stats = run_retention_maintenance(conn, sync_ts, fetched)

        _finish_run_log(
            conn,
            run_id,
            "SUCCESS",
            fetched=fetched,
            inserted=upsert_stats["inserted"],
            updated=upsert_stats["updated"],
            unchanged=upsert_stats["unchanged"],
            aged_out=ret_stats["aged_out"],
            pruned=ret_stats["pruned"],
            geocoded_count=upsert_stats["geocoded_count"],
        )

        print(
            "Ingestion SUCCESS | "
            f"fetched={fetched}, inserted={upsert_stats['inserted']}, "
            f"updated={upsert_stats['updated']}, unchanged={upsert_stats['unchanged']}, "
            f"aged_out={ret_stats['aged_out']}, pruned={ret_stats['pruned']}, "
            f"newly_geocoded={upsert_stats['geocoded_count']}"
        )
        conn.close()
        conn = None

        if migration_info["migrated"] or ret_stats["pruned"] > 0:
            _run_vacuum_analyze()
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        print("Ingestion FAILED:")
        print(traceback.format_exc())
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
            if run_id is not None:
                try:
                    _finish_run_log(
                        conn,
                        run_id,
                        "FAILED",
                        fetched=fetched,
                        inserted=upsert_stats["inserted"],
                        updated=upsert_stats["updated"],
                        unchanged=upsert_stats["unchanged"],
                        aged_out=ret_stats["aged_out"],
                        pruned=ret_stats["pruned"],
                        geocoded_count=upsert_stats["geocoded_count"],
                        error_message=err_text,
                    )
                except Exception as log_exc:
                    print(f"Failed to update IngestionRunLog: {log_exc}")
            try:
                conn.close()
            except Exception:
                pass
        sys.exit(1)


if __name__ == "__main__":
    main()
