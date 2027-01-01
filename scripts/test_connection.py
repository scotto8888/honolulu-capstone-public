# File: scripts/test_connection.py
# Purpose: Verify database connectivity using app.db_connect.get_db_connection.

import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from dotenv import load_dotenv

from app.db_connect import get_db_connection

def main():
    load_dotenv()

    conn = get_db_connection()
    if conn:
        print("Connection successful!")
        conn.close()
    else:
        print("Connection failed.")
        sys.exit(1)


if __name__ == "__main__":
    main()
