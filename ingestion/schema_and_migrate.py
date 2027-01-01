# File: ingestion/schema_and_migrate.py
# Purpose: Self-contained v2 PostgreSQL schema initializer and atomic v1 -> v2 migration.
# Note: Lives inside ingestion/ because Railway builds ingestion-service with rootDirectory="ingestion".

import psycopg2.extras

CLOSED_STATUS_NAMES = ("closed", "canceled", "cancelled", "completed", "resolved")
DEFAULT_STATUSES = ("Received", "In Progress", "Closed", "Canceled", "Open", "Aged Out")

SUPPORT_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS MonthlyRequestSummary (
    summaryid SERIAL PRIMARY KEY,
    yearmonth CHAR(7) NOT NULL,
    requesttype VARCHAR(150) NOT NULL,
    city VARCHAR(100),
    zipcode VARCHAR(20),
    finalstatus VARCHAR(50) NOT NULL,
    requestcount INTEGER NOT NULL DEFAULT 0,
    closedcount INTEGER NOT NULL DEFAULT 0,
    resolutionsamplecount INTEGER NOT NULL DEFAULT 0,
    totalresolutionhours DOUBLE PRECISION NOT NULL DEFAULT 0,
    updatedat TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_monthly_summary UNIQUE NULLS NOT DISTINCT (
        yearmonth, requesttype, city, zipcode, finalstatus
    )
);

CREATE INDEX IF NOT EXISTS idx_mrs_yearmonth ON MonthlyRequestSummary(yearmonth);
CREATE INDEX IF NOT EXISTS idx_mrs_requesttype ON MonthlyRequestSummary(requesttype);

CREATE TABLE IF NOT EXISTS GeocodeCache (
    addresskey VARCHAR(350) PRIMARY KEY,
    latitude DOUBLE PRECISION NOT NULL,
    longitude DOUBLE PRECISION NOT NULL,
    precision VARCHAR(30) NOT NULL,
    cachedat TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS IngestionRunLog (
    runid SERIAL PRIMARY KEY,
    startedat TIMESTAMP NOT NULL,
    finishedat TIMESTAMP,
    runstatus VARCHAR(20) NOT NULL,
    recordsfetched INTEGER NOT NULL DEFAULT 0,
    recordsinserted INTEGER NOT NULL DEFAULT 0,
    recordsupdated INTEGER NOT NULL DEFAULT 0,
    recordsunchanged INTEGER NOT NULL DEFAULT 0,
    recordsagedout INTEGER NOT NULL DEFAULT 0,
    recordspruned INTEGER NOT NULL DEFAULT 0,
    geocodedcount INTEGER NOT NULL DEFAULT 0,
    errormessage TEXT
);

CREATE INDEX IF NOT EXISTS idx_irl_startedat ON IngestionRunLog(startedat DESC);
"""

CORE_V2_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS RequestStatus (
    statusid SERIAL PRIMARY KEY,
    statusname VARCHAR(50) UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS ServiceRequest (
    requestid SERIAL PRIMARY KEY,
    sourcerequestid VARCHAR(50) UNIQUE NOT NULL,
    requesttype VARCHAR(150) NOT NULL DEFAULT 'Unknown',
    description TEXT,
    requestdate TIMESTAMP,
    streetaddress VARCHAR(255),
    city VARCHAR(100),
    zipcode VARCHAR(20),
    latitude DOUBLE PRECISION,
    longitude DOUBLE PRECISION,
    geocodeprecision VARCHAR(30),
    statusid INTEGER NOT NULL REFERENCES RequestStatus(statusid),
    closedat TIMESTAMP,
    hasmeasuredresolution BOOLEAN NOT NULL DEFAULT FALSE,
    firstseenat TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    lastseenat TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updatedat TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_sr_status_reqdate ON ServiceRequest(statusid, requestdate DESC);
CREATE INDEX IF NOT EXISTS idx_sr_requesttype ON ServiceRequest(requesttype);
CREATE INDEX IF NOT EXISTS idx_sr_city ON ServiceRequest(city);
CREATE INDEX IF NOT EXISTS idx_sr_zipcode ON ServiceRequest(zipcode);
CREATE INDEX IF NOT EXISTS idx_sr_coords
    ON ServiceRequest(latitude, longitude)
    WHERE latitude IS NOT NULL AND longitude IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_sr_lastseen ON ServiceRequest(lastseenat);

CREATE TABLE IF NOT EXISTS StatusChangeLog (
    logid SERIAL PRIMARY KEY,
    requestid INTEGER NOT NULL REFERENCES ServiceRequest(requestid) ON DELETE CASCADE,
    oldstatusid INTEGER REFERENCES RequestStatus(statusid),
    newstatusid INTEGER NOT NULL REFERENCES RequestStatus(statusid),
    changedat TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_scl_requestid_changedat
    ON StatusChangeLog(requestid, changedat ASC);
"""

TRIGGERS_DDL = """
CREATE OR REPLACE FUNCTION log_initial_status()
RETURNS TRIGGER AS $$
BEGIN
    INSERT INTO StatusChangeLog (requestid, oldstatusid, newstatusid, changedat)
    VALUES (NEW.requestid, NULL, NEW.statusid, COALESCE(NEW.requestdate, CURRENT_TIMESTAMP));
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_status_initial ON ServiceRequest;
CREATE TRIGGER trg_status_initial
AFTER INSERT ON ServiceRequest
FOR EACH ROW
EXECUTE FUNCTION log_initial_status();

CREATE OR REPLACE FUNCTION log_status_change()
RETURNS TRIGGER AS $$
BEGIN
    IF OLD.statusid IS DISTINCT FROM NEW.statusid THEN
        INSERT INTO StatusChangeLog (requestid, oldstatusid, newstatusid, changedat)
        VALUES (NEW.requestid, OLD.statusid, NEW.statusid, CURRENT_TIMESTAMP);
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_status_change ON ServiceRequest;
CREATE TRIGGER trg_status_change
AFTER UPDATE ON ServiceRequest
FOR EACH ROW
WHEN (OLD.statusid IS DISTINCT FROM NEW.statusid)
EXECUTE FUNCTION log_status_change();
"""


def _table_exists(cur, table_name):
    cur.execute(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = %s;
        """,
        (table_name.lower(),),
    )
    return cur.fetchone() is not None


def _column_exists(cur, table_name, column_name):
    cur.execute(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s AND column_name = %s;
        """,
        (table_name.lower(), column_name.lower()),
    )
    return cur.fetchone() is not None


def _seed_default_statuses(cur):
    for status_name in DEFAULT_STATUSES:
        cur.execute(
            """
            INSERT INTO RequestStatus (statusname)
            VALUES (%s)
            ON CONFLICT (statusname) DO NOTHING;
            """,
            (status_name,),
        )


def _archive_legacy_v1_rows(cur):
    """Roll up all legacy v1 ServiceRequest rows into MonthlyRequestSummary."""
    cur.execute("SELECT COUNT(*) AS cnt FROM ServiceRequest;")
    legacy_count = int(cur.fetchone()["cnt"])

    cur.execute(
        "SELECT COALESCE(SUM(requestcount), 0) AS total FROM MonthlyRequestSummary;"
    )
    before_total = int(cur.fetchone()["total"])

    if legacy_count == 0:
        return 0

    has_location = _table_exists(cur, "location")
    has_status = _table_exists(cur, "requeststatus")
    has_changelog = _table_exists(cur, "statuschangelog")

    loc_join = "LEFT JOIN Location loc ON sr.locationid = loc.locationid" if has_location else ""
    city_expr = "NULLIF(TRIM(loc.city), '')" if has_location else "NULL::VARCHAR(100)"
    zip_expr = "NULLIF(TRIM(loc.zipcode), '')" if has_location else "NULL::VARCHAR(20)"

    status_join = "LEFT JOIN RequestStatus rs ON sr.statusid = rs.statusid" if has_status else ""
    status_expr = "COALESCE(NULLIF(TRIM(rs.statusname), ''), 'Unknown')" if has_status else "'Unknown'"

    if has_changelog:
        changelog_join = """
            LEFT JOIN (
                SELECT requestid, newstatusid, MAX(changedat) AS closed_ts
                FROM StatusChangeLog
                GROUP BY requestid, newstatusid
            ) scl ON scl.requestid = sr.requestid AND scl.newstatusid = sr.statusid
        """
        closed_ts_expr = "scl.closed_ts"
    else:
        changelog_join = ""
        closed_ts_expr = "NULL::TIMESTAMP"

    closed_placeholders = ", ".join(["%s"] * len(CLOSED_STATUS_NAMES))

    cur.execute(
        f"""
        INSERT INTO MonthlyRequestSummary (
            yearmonth,
            requesttype,
            city,
            zipcode,
            finalstatus,
            requestcount,
            closedcount,
            resolutionsamplecount,
            totalresolutionhours,
            updatedat
        )
        SELECT
            TO_CHAR(COALESCE(sr.requestdate, CURRENT_TIMESTAMP), 'YYYY-MM') AS yearmonth,
            COALESCE(NULLIF(TRIM(sr.requesttype), ''), 'Unknown') AS requesttype,
            {city_expr} AS city,
            {zip_expr} AS zipcode,
            {status_expr} AS finalstatus,
            COUNT(*)::INTEGER AS requestcount,
            SUM(
                CASE WHEN LOWER({status_expr}) IN ({closed_placeholders}) THEN 1 ELSE 0 END
            )::INTEGER AS closedcount,
            SUM(
                CASE
                    WHEN LOWER({status_expr}) IN ({closed_placeholders})
                         AND {closed_ts_expr} IS NOT NULL
                         AND sr.requestdate IS NOT NULL
                         AND {closed_ts_expr} >= sr.requestdate
                    THEN 1 ELSE 0
                END
            )::INTEGER AS resolutionsamplecount,
            COALESCE(SUM(
                CASE
                    WHEN LOWER({status_expr}) IN ({closed_placeholders})
                         AND {closed_ts_expr} IS NOT NULL
                         AND sr.requestdate IS NOT NULL
                         AND {closed_ts_expr} >= sr.requestdate
                    THEN EXTRACT(EPOCH FROM ({closed_ts_expr} - sr.requestdate)) / 3600.0
                    ELSE 0
                END
            ), 0)::DOUBLE PRECISION AS totalresolutionhours,
            CURRENT_TIMESTAMP
        FROM ServiceRequest sr
        {loc_join}
        {status_join}
        {changelog_join}
        GROUP BY 1, 2, 3, 4, 5
        ON CONFLICT (yearmonth, requesttype, city, zipcode, finalstatus) DO UPDATE SET
            requestcount = MonthlyRequestSummary.requestcount + EXCLUDED.requestcount,
            closedcount = MonthlyRequestSummary.closedcount + EXCLUDED.closedcount,
            resolutionsamplecount = MonthlyRequestSummary.resolutionsamplecount + EXCLUDED.resolutionsamplecount,
            totalresolutionhours = MonthlyRequestSummary.totalresolutionhours + EXCLUDED.totalresolutionhours,
            updatedat = CURRENT_TIMESTAMP;
        """,
        CLOSED_STATUS_NAMES + CLOSED_STATUS_NAMES + CLOSED_STATUS_NAMES,
    )

    cur.execute(
        "SELECT COALESCE(SUM(requestcount), 0) AS total FROM MonthlyRequestSummary;"
    )
    after_total = int(cur.fetchone()["total"])
    archived_delta = after_total - before_total

    if archived_delta != legacy_count:
        raise RuntimeError(
            f"Legacy rollup count mismatch: expected {legacy_count}, archived {archived_delta}. Aborting migration."
        )

    return archived_delta


def ensure_v2_schema_and_migrate(conn):
    """Ensure the v2 schema exists, atomically migrating legacy v1 tables if detected."""
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    migrated = False
    legacy_rows_archived = 0

    try:
        has_sr = _table_exists(cur, "servicerequest")
        has_street_addr = _column_exists(cur, "servicerequest", "streetaddress") if has_sr else False
        is_legacy_v1 = has_sr and not has_street_addr

        if is_legacy_v1:
            print("Legacy v1 schema detected. Starting atomic v1 -> v2 migration...")
            cur.execute(SUPPORT_TABLES_DDL)
            legacy_rows_archived = _archive_legacy_v1_rows(cur)
            print(f"Archived {legacy_rows_archived} legacy ServiceRequest row(s) into MonthlyRequestSummary.")

            cur.execute("DROP TRIGGER IF EXISTS trg_status_change ON ServiceRequest;")
            cur.execute("DROP TRIGGER IF EXISTS trg_status_initial ON ServiceRequest;")
            cur.execute(
                "DROP TABLE IF EXISTS StatusChangeLog, ServiceRequest, Location, AppUser, RequestStatus CASCADE;"
            )
            cur.execute(CORE_V2_TABLES_DDL)
            cur.execute(TRIGGERS_DDL)
            _seed_default_statuses(cur)
            conn.commit()
            migrated = True
            print("Atomic v1 -> v2 migration completed successfully.")
        else:
            cur.execute(SUPPORT_TABLES_DDL)
            cur.execute(CORE_V2_TABLES_DDL)
            cur.execute(TRIGGERS_DDL)
            _seed_default_statuses(cur)
            conn.commit()

        return {
            "migrated": migrated,
            "schema_version": "v2",
            "legacy_rows_archived": legacy_rows_archived,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
