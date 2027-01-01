# File: ingestion/geocoder.py
# Purpose: Free multi-tier geocoder for Honolulu 311 addresses with Postgres caching.
# Tier 1: US Census Batch Geocoder (free, no key, up to 10k addresses per call)
# Tier 2: Nominatim bounded to Oahu (capped per run, 1 req/sec polite limit)
# Tier 3: Built-in Oahu ZIP code & town centroid fallback with deterministic micro-jitter

import csv
import hashlib
import io
import re
import time
import psycopg2.extras
import requests

OAHU_LAT_RANGE = (21.20, 21.75)
OAHU_LON_RANGE = (-158.35, -157.60)

CENSUS_BATCH_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "Honolulu311Visualizer/2.0 (civic-open-data)"

MAX_NOMINATIM_PER_RUN = 35
CENSUS_CHUNK_SIZE = 1000

# Representative centroids for Oahu ZIP codes (City & County of Honolulu)
OAHU_ZIP_CENTROIDS = {
    "96701": (21.3858, -157.9310),  # Aiea
    "96706": (21.3189, -158.0072),  # Ewa Beach
    "96707": (21.3356, -158.0819),  # Kapolei
    "96709": (21.3356, -158.0819),  # Kapolei (PO Box)
    "96712": (21.5928, -158.1034),  # Haleiwa
    "96717": (21.6108, -157.9103),  # Hauula
    "96730": (21.5533, -157.8542),  # Kaaawa
    "96731": (21.6806, -157.9497),  # Kahuku
    "96734": (21.3972, -157.7397),  # Kailua
    "96744": (21.4181, -157.8036),  # Kaneohe
    "96759": (21.4664, -158.0628),  # Kunia
    "96762": (21.6486, -157.9228),  # Laie
    "96782": (21.3972, -157.9733),  # Pearl City
    "96786": (21.5000, -158.0236),  # Wahiawa
    "96789": (21.4513, -158.0153),  # Mililani
    "96791": (21.5767, -158.1264),  # Waialua
    "96792": (21.4481, -158.1856),  # Waianae
    "96795": (21.3478, -157.7200),  # Waimanalo
    "96797": (21.3867, -158.0092),  # Waipahu
    "96813": (21.3099, -157.8581),  # Downtown Honolulu / Punchbowl
    "96814": (21.2947, -157.8481),  # Ala Moana / Kakaako
    "96815": (21.2793, -157.8292),  # Waikiki
    "96816": (21.2814, -157.7989),  # Kaimuki / Waialae
    "96817": (21.3264, -157.8617),  # Kalihi / Nuuanu
    "96818": (21.3511, -157.9258),  # Salt Lake / Moanalua / Hickam
    "96819": (21.3397, -157.8842),  # Kalihi / Mapunapuna / Airport
    "96821": (21.2817, -157.7564),  # Aina Haina / Niu Valley
    "96822": (21.3125, -157.8236),  # Manoa / Makiki
    "96825": (21.2869, -157.7056),  # Hawaii Kai
    "96826": (21.2925, -157.8256),  # McCully / Moiliili
    "96843": (21.3099, -157.8581),  # Honolulu (business/govt)
    "96850": (21.3099, -157.8581),  # Honolulu (govt)
}

OAHU_CITY_CENTROIDS = {
    "aiea": (21.3858, -157.9310),
    "ewa beach": (21.3189, -158.0072),
    "haleiwa": (21.5928, -158.1034),
    "hauula": (21.6108, -157.9103),
    "honolulu": (21.3069, -157.8583),
    "urban honolulu": (21.3069, -157.8583),
    "kaaawa": (21.5533, -157.8542),
    "kahuku": (21.6806, -157.9497),
    "kailua": (21.3972, -157.7397),
    "kaneohe": (21.4181, -157.8036),
    "kapolei": (21.3356, -158.0819),
    "kunia": (21.4664, -158.0628),
    "laie": (21.6486, -157.9228),
    "mililani": (21.4513, -158.0153),
    "pearl city": (21.3972, -157.9733),
    "wahiawa": (21.5000, -158.0236),
    "waialua": (21.5767, -158.1264),
    "waianae": (21.4481, -158.1856),
    "waimanalo": (21.3478, -157.7200),
    "waipahu": (21.3867, -158.0092),
}

HONOLULU_DEFAULT_CENTROID = (21.3049, -157.8573)


def is_within_oahu(lat, lon):
    """Return True if coordinates lie within Oahu bounding box."""
    if lat is None or lon is None:
        return False
    return (
        OAHU_LAT_RANGE[0] <= lat <= OAHU_LAT_RANGE[1]
        and OAHU_LON_RANGE[0] <= lon <= OAHU_LON_RANGE[1]
    )


def _clean_text(value):
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_address_key(street, city, zip_code):
    """Produce a normalized uppercase cache key for an address."""
    s = _clean_text(street).upper()
    c = _clean_text(city).upper()
    z = _clean_text(zip_code)[:5].upper()
    return f"{s}|{c}|{z}"


def parse_census_batch_csv(csv_text):
    """
    Parse US Census batch geocoder CSV output.
    IMPORTANT: Census returns coordinates in column 5 as "longitude,latitude".
    Returns dict mapping input record ID string -> (lat, lon, precision).
    """
    matches = {}
    reader = csv.reader(io.StringIO(csv_text))
    for row in reader:
        if len(row) < 6:
            continue
        rec_id = row[0].strip()
        indicator = row[2].strip()
        if indicator != "Match":
            continue
        match_type = row[3].strip().lower()
        coord_str = row[5].strip()
        if "," not in coord_str:
            continue
        try:
            lon_str, lat_str = coord_str.split(",", 1)
            lon = float(lon_str.strip())
            lat = float(lat_str.strip())
        except (TypeError, ValueError):
            continue
        if not is_within_oahu(lat, lon):
            continue
        precision = "exact" if match_type == "exact" else "non_exact"
        matches[rec_id] = (lat, lon, precision)
    return matches


def geocode_batch_census(items, timeout=60, retries=2):
    """
    Batch-geocode a list of dicts: {"key", "street", "city", "zip_code"}.
    Returns dict mapping address key -> (lat, lon, precision).
    """
    results = {}
    if not items:
        return results

    for chunk_start in range(0, len(items), CENSUS_CHUNK_SIZE):
        chunk = items[chunk_start : chunk_start + CENSUS_CHUNK_SIZE]
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        id_to_key = {}
        for idx, item in enumerate(chunk):
            rec_id = str(idx)
            id_to_key[rec_id] = item["key"]
            writer.writerow(
                [
                    rec_id,
                    item["street"],
                    item["city"] or "Honolulu",
                    "HI",
                    item["zip_code"] or "",
                ]
            )
        csv_bytes = buf.getvalue().encode("utf-8")

        for attempt in range(retries + 1):
            try:
                resp = requests.post(
                    CENSUS_BATCH_URL,
                    headers={"User-Agent": USER_AGENT},
                    files={"addressFile": ("addresses.csv", csv_bytes, "text/csv")},
                    data={"benchmark": "Public_AR_Current"},
                    timeout=timeout,
                )
                if resp.status_code == 200:
                    parsed = parse_census_batch_csv(resp.text)
                    for rec_id, val in parsed.items():
                        key = id_to_key.get(rec_id)
                        if key:
                            results[key] = val
                    break
                print(
                    f"Census geocoder returned HTTP {resp.status_code} "
                    f"(attempt {attempt + 1}/{retries + 1})"
                )
            except requests.RequestException as exc:
                print(
                    f"Census geocoder request failed (attempt {attempt + 1}/{retries + 1}): {exc}"
                )
            if attempt < retries:
                time.sleep(2 ** attempt)

    return results


def geocode_nominatim(street, city, zip_code, timeout=15):
    """Single bounded Nominatim lookup for a street/landmark on Oahu."""
    query_parts = [p for p in [street, city or "Honolulu", "HI", zip_code] if p]
    params = {
        "q": ", ".join(query_parts),
        "format": "jsonv2",
        "limit": 1,
        "viewbox": f"{OAHU_LON_RANGE[0]},{OAHU_LAT_RANGE[1]},{OAHU_LON_RANGE[1]},{OAHU_LAT_RANGE[0]}",
        "bounded": 1,
    }
    try:
        resp = requests.get(
            NOMINATIM_SEARCH_URL,
            params=params,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if not payload:
            return None
        lat = float(payload[0]["lat"])
        lon = float(payload[0]["lon"])
        if is_within_oahu(lat, lon):
            return (lat, lon, "nominatim")
    except (requests.RequestException, ValueError, KeyError, IndexError):
        return None
    return None


def fallback_zip_or_city(address_key, city, zip_code):
    """Return Oahu ZIP/city centroid with tiny deterministic offset (~200m max)."""
    zip5 = _clean_text(zip_code)[:5]
    city_norm = _clean_text(city).lower()

    if zip5 in OAHU_ZIP_CENTROIDS:
        base_lat, base_lon = OAHU_ZIP_CENTROIDS[zip5]
    elif city_norm in OAHU_CITY_CENTROIDS:
        base_lat, base_lon = OAHU_CITY_CENTROIDS[city_norm]
    else:
        base_lat, base_lon = HONOLULU_DEFAULT_CENTROID

    digest = hashlib.md5(address_key.encode("utf-8")).digest()
    # Deterministic offset in [-0.0020, +0.0020] degrees
    lat_offset = ((digest[0] / 255.0) - 0.5) * 0.0040
    lon_offset = ((digest[1] / 255.0) - 0.5) * 0.0040

    lat = base_lat + lat_offset
    lon = base_lon + lon_offset
    if not is_within_oahu(lat, lon):
        lat, lon = base_lat, base_lon
    return (round(lat, 6), round(lon, 6), "zip_centroid")


def _load_cache(conn, keys):
    if not keys:
        return {}
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute(
            """
            SELECT addresskey, latitude, longitude, precision
            FROM GeocodeCache
            WHERE addresskey = ANY(%s);
            """,
            (list(keys),),
        )
        rows = cur.fetchall()
        return {
            r["addresskey"]: (float(r["latitude"]), float(r["longitude"]), r["precision"])
            for r in rows
        }
    finally:
        cur.close()


def _save_cache(conn, entries):
    if not entries:
        return
    cur = conn.cursor()
    try:
        rows = [
            (key, float(lat), float(lon), precision)
            for key, (lat, lon, precision) in entries.items()
        ]
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO GeocodeCache (addresskey, latitude, longitude, precision, cachedat)
            VALUES %s
            ON CONFLICT (addresskey) DO UPDATE SET
                latitude = EXCLUDED.latitude,
                longitude = EXCLUDED.longitude,
                precision = EXCLUDED.precision,
                cachedat = CURRENT_TIMESTAMP;
            """,
            rows,
            template="(%s, %s, %s, %s, CURRENT_TIMESTAMP)",
        )
        conn.commit()
    finally:
        cur.close()


def resolve_coordinates(conn, records, max_nominatim=MAX_NOMINATIM_PER_RUN):
    """
    Resolve (lat, lon, precision) for each record dict using GeocodeCache -> Census -> Nominatim -> ZIP centroid.
    Returns (coords_by_key, stats_dict).
    """
    unique_items = {}
    for rec in records:
        street = _clean_text(rec.get("street"))
        city = _clean_text(rec.get("city"))
        zip_code = _clean_text(rec.get("zip_code"))[:5]
        key = normalize_address_key(street, city, zip_code)
        if key not in unique_items:
            unique_items[key] = {
                "key": key,
                "street": street,
                "city": city,
                "zip_code": zip_code,
            }

    coords = _load_cache(conn, unique_items.keys())
    cache_hits = len(coords)

    uncached_with_street = [
        item for key, item in unique_items.items() if key not in coords and item["street"]
    ]

    new_cache_entries = {}

    # Tier 1: US Census Batch Geocoder
    census_hits = geocode_batch_census(uncached_with_street)
    for key, val in census_hits.items():
        coords[key] = val
        new_cache_entries[key] = val

    # Tier 2: Bounded Nominatim fallback (capped per run, polite 1.05s sleep)
    remaining_for_nominatim = [
        item for item in uncached_with_street if item["key"] not in coords
    ]
    nominatim_count = 0
    for item in remaining_for_nominatim[:max_nominatim]:
        if nominatim_count > 0:
            time.sleep(1.05)
        hit = geocode_nominatim(item["street"], item["city"], item["zip_code"])
        nominatim_count += 1
        if hit:
            coords[item["key"]] = hit
            new_cache_entries[item["key"]] = hit

    if new_cache_entries:
        _save_cache(conn, new_cache_entries)

    # Tier 3: Oahu ZIP/city centroid fallback (not persisted in GeocodeCache so Tier 2 can retry later)
    zip_fallback_count = 0
    for key, item in unique_items.items():
        if key not in coords:
            coords[key] = fallback_zip_or_city(key, item["city"], item["zip_code"])
            zip_fallback_count += 1

    stats = {
        "unique_addresses": len(unique_items),
        "cache_hits": cache_hits,
        "census_hits": len(census_hits),
        "nominatim_hits": len(new_cache_entries) - len(census_hits),
        "zip_fallbacks": zip_fallback_count,
        "newly_geocoded": len(new_cache_entries),
    }
    print(
        f"Geocoding summary: {stats['unique_addresses']} unique addresses | "
        f"cache={cache_hits}, census={stats['census_hits']}, "
        f"nominatim={stats['nominatim_hits']}, zip_fallback={zip_fallback_count}"
    )
    return coords, stats
