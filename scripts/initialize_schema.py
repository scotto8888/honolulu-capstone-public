# File: scripts/initialize_schema.py
# Purpose: Initialize or migrate the Honolulu 311 database to v2 using the shared ingestion module.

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


def create_schema():
    conn = get_db_connection()
    if conn is None:
        print("Failed to connect to database.")
        sys.exit(1)
    try:
        result = ensure_v2_schema_and_migrate(conn)
        print("Schema ready:", result)
    finally:
        conn.close()


if __name__ == "__main__":
    create_schema()
