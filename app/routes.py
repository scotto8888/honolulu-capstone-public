# File: app/routes.py
# Purpose: Flask routes, GeoJSON/CSV export, filters, status timeline, analytics, and health API.

import csv
import io
import json
from datetime import UTC, datetime

import psycopg2.extras
from flask import Blueprint, Response, jsonify, render_template, request

from .db_connect import get_db_connection

routes = Blueprint("routes", __name__)

CLOSED_STATUS_NAMES = ("closed", "canceled", "cancelled", "completed", "resolved")
_schema_is_v2 = False


def _detect_v2_schema(cur):
    """Return True once the v2 ServiceRequest.streetaddress column exists (cached when True)."""
    global _schema_is_v2
    if _schema_is_v2:
        return True
    cur.execute(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'servicerequest'
          AND column_name = 'streetaddress';
        """
    )
    if cur.fetchone() is not None:
        _schema_is_v2 = True
        return True
    return False


@routes.route("/")
def index():
    return render_template("index.html")


@routes.route("/api/requests")
def get_requests():
    conn = get_db_connection()
    if conn is None:
        return jsonify({"error": "Database connection failed"}), 500

    cur = None
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        is_v2 = _detect_v2_schema(cur)

        category_filter = request.args.get("category", "").strip()
        type_filter = request.args.get("type", "").strip()
        desc_filter = request.args.get("desc", "").strip()
        status_filter = request.args.get("status", "").strip()
        city_filter = request.args.get("city", "").strip()
        zip_filter = request.args.get("zip", "").strip()
        start_date = request.args.get("start", "").strip()
        end_date = request.args.get("end", "").strip()
        output_format = request.args.get("format", "json").strip().lower()

        if is_v2:
            query = """
                SELECT
                    sr.requestid,
                    sr.requesttype,
                    sr.sourcerequestid,
                    sr.description,
                    sr.requestdate,
                    sr.streetaddress,
                    sr.city,
                    sr.zipcode,
                    sr.latitude,
                    sr.longitude,
                    sr.geocodeprecision,
                    sr.closedat,
                    rs.statusname
                FROM ServiceRequest sr
                JOIN RequestStatus rs ON sr.statusid = rs.statusid
                WHERE sr.latitude IS NOT NULL
                  AND sr.longitude IS NOT NULL
                  AND sr.latitude != 0
                  AND sr.longitude != 0
            """
        else:
            query = """
                SELECT
                    sr.requestid,
                    sr.requesttype,
                    sr.sourcerequestid,
                    sr.description,
                    sr.requestdate,
                    NULL::TEXT AS streetaddress,
                    loc.city,
                    loc.zipcode,
                    loc.latitude,
                    loc.longitude,
                    NULL::TEXT AS geocodeprecision,
                    NULL::TIMESTAMP AS closedat,
                    rs.statusname
                FROM ServiceRequest sr
                JOIN RequestStatus rs ON sr.statusid = rs.statusid
                JOIN Location loc ON sr.locationid = loc.locationid
                WHERE loc.latitude IS NOT NULL
                  AND loc.longitude IS NOT NULL
                  AND loc.latitude != 0
                  AND loc.longitude != 0
            """

        params = []

        if category_filter:
            query += " AND LOWER(sr.requesttype) = LOWER(%s)"
            params.append(category_filter)
        elif type_filter:
            query += " AND sr.requesttype ILIKE %s"
            params.append(f"%{type_filter}%")

        if desc_filter:
            like_val = f"%{desc_filter}%"
            if is_v2:
                query += (
                    " AND (COALESCE(sr.description, '') ILIKE %s"
                    " OR COALESCE(sr.streetaddress, '') ILIKE %s"
                    " OR sr.sourcerequestid ILIKE %s"
                    " OR sr.requesttype ILIKE %s)"
                )
                params.extend([like_val, like_val, like_val, like_val])
            else:
                query += " AND COALESCE(sr.description, '') ILIKE %s"
                params.append(like_val)

        status_lower = status_filter.lower()
        if status_lower == "active":
            query += " AND rs.statusname <> 'Aged Out'"
        elif status_lower == "open_only":
            placeholders = ", ".join(["%s"] * len(CLOSED_STATUS_NAMES))
            query += f" AND LOWER(rs.statusname) NOT IN ({placeholders}) AND rs.statusname <> 'Aged Out'"
            params.extend(CLOSED_STATUS_NAMES)
        elif status_lower and status_lower != "all":
            query += " AND LOWER(rs.statusname) = LOWER(%s)"
            params.append(status_filter)

        if city_filter:
            city_col = "sr.city" if is_v2 else "loc.city"
            query += f" AND LOWER(COALESCE({city_col}, '')) = LOWER(%s)"
            params.append(city_filter)

        if zip_filter:
            zip_col = "sr.zipcode" if is_v2 else "loc.zipcode"
            query += f" AND {zip_col} = %s"
            params.append(zip_filter)

        if start_date:
            query += " AND sr.requestdate >= %s::DATE"
            params.append(start_date)

        if end_date:
            query += " AND sr.requestdate < (%s::DATE + INTERVAL '1 day')"
            params.append(end_date)

        query += " ORDER BY sr.requestdate DESC NULLS LAST"

        cur.execute(query, params)
        rows = cur.fetchall()

        if output_format == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    "source_request_id",
                    "request_type",
                    "status",
                    "requested_datetime",
                    "closed_at",
                    "street_address",
                    "city",
                    "zip_code",
                    "latitude",
                    "longitude",
                    "geocode_precision",
                    "description",
                ]
            )
            for row in rows:
                writer.writerow(
                    [
                        row["sourcerequestid"],
                        row["requesttype"],
                        row["statusname"],
                        row["requestdate"].isoformat() if row["requestdate"] else "",
                        row["closedat"].isoformat() if row["closedat"] else "",
                        row["streetaddress"] or "",
                        row["city"] or "",
                        row["zipcode"] or "",
                        row["latitude"],
                        row["longitude"],
                        row["geocodeprecision"] or "",
                        row["description"] or "",
                    ]
                )
            return Response(
                buf.getvalue(),
                mimetype="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": 'attachment; filename="honolulu_311_requests.csv"'
                },
            )

        features = []
        for row in rows:
            feature = {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [float(row["longitude"]), float(row["latitude"])],
                },
                "properties": {
                    "id": row["requestid"],
                    "service": row["requesttype"],
                    "status": row["statusname"],
                    "source_request_id": row["sourcerequestid"],
                    "description": row["description"],
                    "requested_datetime": row["requestdate"].isoformat() if row["requestdate"] else None,
                    "street_address": row["streetaddress"],
                    "city": row["city"],
                    "zip_code": row["zipcode"],
                    "geocode_precision": row["geocodeprecision"],
                    "closed_at": row["closedat"].isoformat() if row["closedat"] else None,
                },
            }
            features.append(feature)

        geojson_payload = {"type": "FeatureCollection", "features": features}
        if output_format == "geojson":
            return Response(
                json.dumps(geojson_payload),
                mimetype="application/geo+json; charset=utf-8",
                headers={
                    "Content-Disposition": 'attachment; filename="honolulu_311_requests.geojson"'
                },
            )

        return jsonify(geojson_payload)
    except Exception as exc:
        print("Error fetching data:", exc)
        return jsonify({"error": "Something went wrong on the server"}), 500
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@routes.route("/api/filters")
def get_filters():
    conn = get_db_connection()
    if conn is None:
        return jsonify({"error": "Database connection failed"}), 500

    cur = None
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        cur.execute(
            """
            SELECT requesttype AS name, COUNT(*)::INTEGER AS count
            FROM ServiceRequest
            WHERE latitude IS NOT NULL AND longitude IS NOT NULL
            GROUP BY requesttype
            ORDER BY count DESC, requesttype ASC;
            """
        )
        categories = [{"name": r["name"], "count": int(r["count"])} for r in cur.fetchall()]

        cur.execute(
            """
            SELECT rs.statusname AS name, COUNT(*)::INTEGER AS count
            FROM ServiceRequest sr
            JOIN RequestStatus rs ON sr.statusid = rs.statusid
            WHERE sr.latitude IS NOT NULL AND sr.longitude IS NOT NULL
            GROUP BY rs.statusname
            ORDER BY count DESC, rs.statusname ASC;
            """
        )
        statuses = [{"name": r["name"], "count": int(r["count"])} for r in cur.fetchall()]

        cur.execute(
            """
            SELECT TRIM(city) AS name, COUNT(*)::INTEGER AS count
            FROM ServiceRequest
            WHERE latitude IS NOT NULL AND longitude IS NOT NULL
              AND city IS NOT NULL AND TRIM(city) <> ''
            GROUP BY TRIM(city)
            ORDER BY count DESC, name ASC;
            """
        )
        cities = [{"name": r["name"], "count": int(r["count"])} for r in cur.fetchall()]

        cur.execute(
            """
            SELECT TRIM(zipcode) AS name, COUNT(*)::INTEGER AS count
            FROM ServiceRequest
            WHERE latitude IS NOT NULL AND longitude IS NOT NULL
              AND zipcode IS NOT NULL AND TRIM(zipcode) <> ''
            GROUP BY TRIM(zipcode)
            ORDER BY name ASC;
            """
        )
        zip_codes = [{"name": r["name"], "count": int(r["count"])} for r in cur.fetchall()]

        return jsonify(
            {
                "categories": categories,
                "statuses": statuses,
                "cities": cities,
                "zip_codes": zip_codes,
            }
        )
    except Exception as exc:
        print("Error fetching filters:", exc)
        return jsonify({"error": "Failed to load filter metadata"}), 500
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@routes.route("/api/requests/<int:request_id>/timeline")
def get_request_timeline(request_id):
    conn = get_db_connection()
    if conn is None:
        return jsonify({"error": "Database connection failed"}), 500

    cur = None
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            """
            SELECT
                sr.requestid,
                sr.sourcerequestid,
                sr.requesttype,
                sr.requestdate,
                sr.closedat,
                sr.hasmeasuredresolution,
                rs.statusname
            FROM ServiceRequest sr
            JOIN RequestStatus rs ON sr.statusid = rs.statusid
            WHERE sr.requestid = %s;
            """,
            (request_id,),
        )
        req_row = cur.fetchone()
        if req_row is None:
            return jsonify({"error": "Request not found"}), 404

        cur.execute(
            """
            SELECT
                old_rs.statusname AS old_status,
                new_rs.statusname AS new_status,
                scl.changedat
            FROM StatusChangeLog scl
            LEFT JOIN RequestStatus old_rs ON scl.oldstatusid = old_rs.statusid
            JOIN RequestStatus new_rs ON scl.newstatusid = new_rs.statusid
            WHERE scl.requestid = %s
            ORDER BY scl.changedat ASC, scl.logid ASC;
            """,
            (request_id,),
        )
        events = [
            {
                "old_status": r["old_status"],
                "new_status": r["new_status"],
                "changed_at": r["changedat"].isoformat() if r["changedat"] else None,
            }
            for r in cur.fetchall()
        ]

        now_utc = datetime.now(UTC).replace(tzinfo=None)
        req_dt = req_row["requestdate"]
        closed_at = req_row["closedat"]
        is_closed = (req_row["statusname"] or "").lower() in CLOSED_STATUS_NAMES
        has_measured = bool(req_row["hasmeasuredresolution"])

        resolution_hours = None
        if is_closed and has_measured and closed_at and req_dt and closed_at >= req_dt:
            resolution_hours = round((closed_at - req_dt).total_seconds() / 3600.0, 1)

        age_hours = None
        if req_dt:
            age_hours = round(max((now_utc - req_dt).total_seconds(), 0.0) / 3600.0, 1)

        return jsonify(
            {
                "request_id": int(req_row["requestid"]),
                "source_request_id": req_row["sourcerequestid"],
                "service": req_row["requesttype"],
                "status": req_row["statusname"],
                "is_closed": is_closed,
                "has_measured_resolution": has_measured,
                "requested_datetime": req_dt.isoformat() if req_dt else None,
                "closed_at": closed_at.isoformat() if closed_at else None,
                "age_hours": age_hours,
                "resolution_hours": resolution_hours,
                "events": events,
            }
        )
    except Exception as exc:
        print("Error fetching timeline:", exc)
        return jsonify({"error": "Failed to load request timeline"}), 500
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@routes.route("/api/analytics")
def get_analytics():
    conn = get_db_connection()
    if conn is None:
        return jsonify({"error": "Database connection failed"}), 500

    cur = None
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        category_filter = request.args.get("category", "").strip()
        city_filter = request.args.get("city", "").strip()
        zip_filter = request.args.get("zip", "").strip()

        where_clauses = []
        filter_params = []
        if category_filter:
            where_clauses.append("LOWER(requesttype) = LOWER(%s)")
            filter_params.append(category_filter)
        if city_filter:
            where_clauses.append("LOWER(COALESCE(city, '')) = LOWER(%s)")
            filter_params.append(city_filter)
        if zip_filter:
            where_clauses.append("zipcode = %s")
            filter_params.append(zip_filter)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        closed_placeholders = ", ".join(["%s"] * len(CLOSED_STATUS_NAMES))

        combined_cte = f"""
            WITH combined AS (
                SELECT
                    TO_CHAR(COALESCE(sr.requestdate, sr.firstseenat), 'YYYY-MM') AS yearmonth,
                    sr.requesttype,
                    NULLIF(TRIM(sr.city), '') AS city,
                    NULLIF(TRIM(sr.zipcode), '') AS zipcode,
                    rs.statusname AS finalstatus,
                    1::INTEGER AS requestcount,
                    CASE WHEN LOWER(rs.statusname) IN ({closed_placeholders}) THEN 1 ELSE 0 END AS closedcount,
                    CASE
                        WHEN sr.hasmeasuredresolution = TRUE
                             AND sr.closedat IS NOT NULL
                             AND sr.requestdate IS NOT NULL
                             AND sr.closedat >= sr.requestdate
                        THEN 1 ELSE 0
                    END AS resolutionsamplecount,
                    CASE
                        WHEN sr.hasmeasuredresolution = TRUE
                             AND sr.closedat IS NOT NULL
                             AND sr.requestdate IS NOT NULL
                             AND sr.closedat >= sr.requestdate
                        THEN EXTRACT(EPOCH FROM (sr.closedat - sr.requestdate)) / 3600.0
                        ELSE 0.0
                    END AS totalresolutionhours,
                    TRUE AS is_live
                FROM ServiceRequest sr
                JOIN RequestStatus rs ON sr.statusid = rs.statusid
                UNION ALL
                SELECT
                    mrs.yearmonth,
                    mrs.requesttype,
                    mrs.city,
                    mrs.zipcode,
                    mrs.finalstatus,
                    mrs.requestcount,
                    mrs.closedcount,
                    mrs.resolutionsamplecount,
                    mrs.totalresolutionhours,
                    FALSE AS is_live
                FROM MonthlyRequestSummary mrs
            ),
            filtered AS (
                SELECT * FROM combined {where_sql}
            )
        """
        base_params = list(CLOSED_STATUS_NAMES) + filter_params

        # 1. KPI summary across live + archived
        cur.execute(
            combined_cte
            + f"""
            SELECT
                COALESCE(SUM(CASE WHEN is_live THEN requestcount ELSE 0 END), 0)::INTEGER AS live_total,
                COALESCE(SUM(
                    CASE
                        WHEN is_live
                             AND LOWER(finalstatus) NOT IN ({closed_placeholders})
                             AND finalstatus <> 'Aged Out'
                        THEN requestcount ELSE 0
                    END
                ), 0)::INTEGER AS live_open,
                COALESCE(SUM(
                    CASE WHEN is_live AND LOWER(finalstatus) = 'in progress' THEN requestcount ELSE 0 END
                ), 0)::INTEGER AS live_in_progress,
                COALESCE(SUM(CASE WHEN is_live THEN closedcount ELSE 0 END), 0)::INTEGER AS live_closed,
                COALESCE(SUM(
                    CASE WHEN is_live AND finalstatus = 'Aged Out' THEN requestcount ELSE 0 END
                ), 0)::INTEGER AS live_aged_out,
                COALESCE(SUM(requestcount), 0)::INTEGER AS all_time_total,
                COALESCE(SUM(closedcount), 0)::INTEGER AS all_time_closed,
                COALESCE(SUM(resolutionsamplecount), 0)::INTEGER AS resolution_sample_count,
                COALESCE(SUM(totalresolutionhours), 0)::DOUBLE PRECISION AS total_resolution_hours
            FROM filtered;
            """,
            base_params + list(CLOSED_STATUS_NAMES),
        )
        kpi_row = cur.fetchone()
        sample_cnt = int(kpi_row["resolution_sample_count"])
        avg_res_hours = (
            round(float(kpi_row["total_resolution_hours"]) / sample_cnt, 1)
            if sample_cnt > 0
            else None
        )

        kpis = {
            "live_total": int(kpi_row["live_total"]),
            "live_open": int(kpi_row["live_open"]),
            "live_in_progress": int(kpi_row["live_in_progress"]),
            "live_closed": int(kpi_row["live_closed"]),
            "live_aged_out": int(kpi_row["live_aged_out"]),
            "all_time_total": int(kpi_row["all_time_total"]),
            "all_time_closed": int(kpi_row["all_time_closed"]),
            "avg_resolution_hours": avg_res_hours,
            "resolution_sample_count": sample_cnt,
        }

        # 2. Top 10 active live categories
        cur.execute(
            combined_cte
            + """
            SELECT
                requesttype AS category,
                SUM(requestcount)::INTEGER AS total,
                SUM(closedcount)::INTEGER AS closed,
                (SUM(requestcount) - SUM(closedcount))::INTEGER AS open
            FROM filtered
            WHERE is_live = TRUE
            GROUP BY requesttype
            ORDER BY total DESC, requesttype ASC
            LIMIT 10;
            """,
            base_params,
        )
        live_top_categories = [
            {
                "category": r["category"],
                "total": int(r["total"]),
                "open": int(r["open"]),
                "closed": int(r["closed"]),
            }
            for r in cur.fetchall()
        ]

        # 3. Live status breakdown
        cur.execute(
            combined_cte
            + """
            SELECT
                finalstatus AS status,
                SUM(requestcount)::INTEGER AS count
            FROM filtered
            WHERE is_live = TRUE
            GROUP BY finalstatus
            ORDER BY count DESC, finalstatus ASC;
            """,
            base_params,
        )
        status_breakdown = [
            {"status": r["status"], "count": int(r["count"])} for r in cur.fetchall()
        ]

        # 4. Measured resolution time by category (combined live + archived)
        cur.execute(
            combined_cte
            + """
            SELECT
                requesttype AS category,
                SUM(resolutionsamplecount)::INTEGER AS sample_count,
                ROUND((SUM(totalresolutionhours) / NULLIF(SUM(resolutionsamplecount), 0))::NUMERIC, 1) AS avg_hours
            FROM filtered
            GROUP BY requesttype
            HAVING SUM(resolutionsamplecount) > 0
            ORDER BY sample_count DESC, avg_hours DESC
            LIMIT 10;
            """,
            base_params,
        )
        resolution_by_category = [
            {
                "category": r["category"],
                "avg_hours": float(r["avg_hours"]),
                "sample_count": int(r["sample_count"]),
            }
            for r in cur.fetchall()
        ]

        # 5. Historical monthly volume trends (last 24 months, chronological)
        cur.execute(
            combined_cte
            + """
            SELECT yearmonth, total, closed, open_or_other
            FROM (
                SELECT
                    yearmonth,
                    SUM(requestcount)::INTEGER AS total,
                    SUM(closedcount)::INTEGER AS closed,
                    (SUM(requestcount) - SUM(closedcount))::INTEGER AS open_or_other
                FROM filtered
                GROUP BY yearmonth
                ORDER BY yearmonth DESC
                LIMIT 24
            ) recent
            ORDER BY yearmonth ASC;
            """,
            base_params,
        )
        monthly_trends = [
            {
                "year_month": r["yearmonth"],
                "total": int(r["total"]),
                "closed": int(r["closed"]),
                "open_or_other": int(r["open_or_other"]),
            }
            for r in cur.fetchall()
        ]

        return jsonify(
            {
                "kpis": kpis,
                "live_top_categories": live_top_categories,
                "status_breakdown": status_breakdown,
                "resolution_by_category": resolution_by_category,
                "monthly_trends": monthly_trends,
            }
        )
    except Exception as exc:
        print("Error fetching analytics:", exc)
        return jsonify({"error": "Failed to compute analytics"}), 500
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@routes.route("/api/health")
def health():
    conn = get_db_connection()
    if conn is None:
        return jsonify({"status": "error", "error": "Database connection failed"}), 503

    cur = None
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        is_v2 = _detect_v2_schema(cur)

        cur.execute("SELECT COUNT(*)::INTEGER AS cnt FROM ServiceRequest;")
        active_requests = int(cur.fetchone()["cnt"])

        monthly_summary_rows = 0
        archived_requests_total = 0
        geocode_cache_entries = 0
        last_ingestion = None

        if is_v2:
            cur.execute(
                """
                SELECT
                    COUNT(*)::INTEGER AS row_cnt,
                    COALESCE(SUM(requestcount), 0)::INTEGER AS req_total
                FROM MonthlyRequestSummary;
                """
            )
            summary_row = cur.fetchone()
            monthly_summary_rows = int(summary_row["row_cnt"])
            archived_requests_total = int(summary_row["req_total"])

            cur.execute("SELECT COUNT(*)::INTEGER AS cnt FROM GeocodeCache;")
            geocode_cache_entries = int(cur.fetchone()["cnt"])

            cur.execute(
                """
                SELECT
                    runid, startedat, finishedat, runstatus,
                    recordsfetched, recordsinserted, recordsupdated,
                    recordsagedout, recordspruned, geocodedcount, errormessage
                FROM IngestionRunLog
                ORDER BY startedat DESC
                LIMIT 1;
                """
            )
            last_run = cur.fetchone()

            cur.execute(
                """
                SELECT finishedat
                FROM IngestionRunLog
                WHERE runstatus = 'SUCCESS'
                ORDER BY finishedat DESC
                LIMIT 1;
                """
            )
            last_success = cur.fetchone()
            now_utc = datetime.now(UTC).replace(tzinfo=None)
            is_stale = True
            if last_success and last_success["finishedat"]:
                age_hours = (now_utc - last_success["finishedat"]).total_seconds() / 3600.0
                is_stale = age_hours > 36.0

            if last_run:
                last_ingestion = {
                    "run_id": int(last_run["runid"]),
                    "started_at": last_run["startedat"].isoformat() if last_run["startedat"] else None,
                    "finished_at": last_run["finishedat"].isoformat() if last_run["finishedat"] else None,
                    "run_status": last_run["runstatus"],
                    "records_fetched": int(last_run["recordsfetched"]),
                    "records_inserted": int(last_run["recordsinserted"]),
                    "records_updated": int(last_run["recordsupdated"]),
                    "records_aged_out": int(last_run["recordsagedout"]),
                    "records_pruned": int(last_run["recordspruned"]),
                    "geocoded_count": int(last_run["geocodedcount"]),
                    "is_stale": is_stale,
                }
            else:
                last_ingestion = {"run_status": "NEVER_RUN", "is_stale": True}

        return jsonify(
            {
                "status": "ok",
                "schema_version": "v2" if is_v2 else "v1",
                "counts": {
                    "active_requests": active_requests,
                    "monthly_summary_rows": monthly_summary_rows,
                    "archived_requests_total": archived_requests_total,
                    "geocode_cache_entries": geocode_cache_entries,
                },
                "last_ingestion": last_ingestion,
            }
        )
    except Exception as exc:
        print("Health check error:", exc)
        return jsonify({"status": "error", "error": "Health check failed"}), 503
    finally:
        if cur is not None:
            cur.close()
        conn.close()
