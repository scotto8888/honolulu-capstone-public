# File: scripts/migrate_v2.py
# Purpose: Run the atomic v1 -> v2 schema migration and legacy rollup archive manually.

import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INGESTION_DIR = os.path.join(ROOT_DIR, "ingestion")
for path in (ROOT_DIR, INGESTION_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

from dotenv import load_dotenv

from app.db_connect import get_db_connection
from schema_and_migrate import ensure_v2_schema_and_migrate

load_dotenv()


def main():
    conn = get_db_connection()
    if conn is None:
        print("Failed to connect to database.")
        sys.exit(1)
    try:
        result = ensure_v2_schema_and_migrate(conn)
        print("Migration check complete:", result)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
