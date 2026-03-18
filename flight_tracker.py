#!/usr/bin/env python3
import json
import logging
import os
import time
from dataclasses import dataclass, asdict, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv

load_dotenv()

# =========================
# Logging
# =========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# =========================
# Config
# =========================
SERPAPI_KEY = os.getenv("SERPAPI_KEY")
ALERT_PRICE_USD = float(os.getenv("ALERT_PRICE_USD", "800"))

if not SERPAPI_KEY:
    raise RuntimeError("Missing SERPAPI_KEY in .env")

ORIGINS = ["HKG", "PVG"]
ORIGINS_CSV = ",".join(ORIGINS)
DESTINATION = "EWR"

DEPARTURE_START = date(2026, 5, 2)
DEPARTURE_END = date(2026, 5, 9)

MIN_TRIP_DAYS = 14
MAX_TRIP_DAYS = 25

# Coarse stage samples: 3 anchor trip lengths instead of all 12
# This is where most of the API savings come from.
COARSE_TRIP_LENGTHS = [14, 19, 25]

# How many top date pairs to validate in the expensive exact-flight stage
SHORTLIST_TOP_PAIRS = 6

MAX_STOPS = 1
MAX_DURATION_MINUTES = 24 * 60
TOP_K = 3
TRAVEL_CLASS = 1   # 1 = Economy
CURRENCY = "USD"

SERPAPI_URL = "https://serpapi.com/search"

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "flight_outputs"
SNAPSHOT_DIR = OUT_DIR / "snapshots"
HISTORY_FILE = OUT_DIR / "history.jsonl"
BEST_FILE = OUT_DIR / "best_current.json"

REQUEST_SLEEP_SECONDS = 1.0

# =========================
# Data model
# =========================
@dataclass
class FlightOption:
    source: str
    origin: str
    destination: str
    departure_date: str
    return_date: str
    airline: str
    price_usd: float
    duration_minutes: int
    stops: int
    booking_link: Optional[str] = None
    currency: str = "USD"

    layovers: List[Dict[str, Any]] = field(default_factory=list)
    layover_summary: List[str] = field(default_factory=list)
    segments: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# =========================
# Utils
# =========================
def ensure_dirs() -> None:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def append_jsonl(path: Path, data: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False) + "\n")


def load_latest_best() -> Optional[Dict[str, Any]]:
    if not BEST_FILE.exists():
        return None
    return json.loads(BEST_FILE.read_text(encoding="utf-8"))


def parse_duration_to_minutes(value: Any) -> int:
    """
    Handles:
    - int/float minutes
    - strings like "18 hr 35 min"
    - None
    """
    if value is None:
        return 999999

    if isinstance(value, (int, float)):
        return int(value)

    if not isinstance(value, str):
        value = str(value)

    text = value.lower().strip()
    hours = 0
    minutes = 0

    if "hr" in text:
        parts = text.split("hr")
        try:
            hours = int(parts[0].strip())
        except ValueError:
            hours = 0
        text = parts[1].strip() if len(parts) > 1 else ""

    if "min" in text:
        try:
            minutes = int(text.replace("min", "").strip())
        except ValueError:
            minutes = 0

    return hours * 60 + minutes

def parse_layovers(item: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    raw = item.get("layovers")
    if not isinstance(raw, list):
        return [], []

    layovers: List[Dict[str, Any]] = []
    layover_summary: List[str] = []

    for layover in raw:
        if not isinstance(layover, dict):
            continue

        airport_id = layover.get("id")
        airport_name = layover.get("name")
        duration_minutes = parse_duration_to_minutes(layover.get("duration"))

        if duration_minutes == 999999:
            duration_minutes = None

        layovers.append(
            {
                "airport_id": airport_id,
                "airport_name": airport_name,
                "duration_minutes": duration_minutes,
            }
        )

        summary_bits = []
        if airport_id:
            summary_bits.append(str(airport_id))
        elif airport_name:
            summary_bits.append(str(airport_name))

        if duration_minutes is not None:
            summary_bits.append(f"{duration_minutes} min")

        if summary_bits:
            layover_summary.append(" | ".join(summary_bits))

    return layovers, layover_summary


def parse_segments(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    flights = item.get("flights")
    if not isinstance(flights, list):
        return []

    segments: List[Dict[str, Any]] = []

    for seg in flights:
        if not isinstance(seg, dict):
            continue

        dep = seg.get("departure_airport", {}) or {}
        arr = seg.get("arrival_airport", {}) or {}

        segments.append(
            {
                "airline": seg.get("airline"),
                "flight_number": seg.get("flight_number"),
                "departure_airport_id": dep.get("id"),
                "departure_airport_name": dep.get("name"),
                "departure_time": dep.get("time"),
                "arrival_airport_id": arr.get("id"),
                "arrival_airport_name": arr.get("name"),
                "arrival_time": arr.get("time"),
                "duration_minutes": parse_duration_to_minutes(seg.get("duration")),
                "airplane": seg.get("airplane"),
                "travel_class": seg.get("travel_class"),
            }
        )

    return segments


def generate_departure_dates() -> List[date]:
    dates = []
    current = DEPARTURE_START
    while current <= DEPARTURE_END:
        dates.append(current)
        current += timedelta(days=1)
    return dates


def generate_coarse_pairs() -> List[Tuple[str, str]]:
    """
    Returns exact date pairs for the coarse stage.
    """
    pairs = []
    for dep in generate_departure_dates():
        for trip_len in COARSE_TRIP_LENGTHS:
            ret = dep + timedelta(days=trip_len)
            pairs.append((dep.isoformat(), ret.isoformat()))
    return pairs


def generate_full_pairs_for_departure(dep_iso: str) -> List[Tuple[str, str]]:
    dep = date.fromisoformat(dep_iso)
    pairs = []
    for trip_len in range(MIN_TRIP_DAYS, MAX_TRIP_DAYS + 1):
        ret = dep + timedelta(days=trip_len)
        pairs.append((dep.isoformat(), ret.isoformat()))
    return pairs


# =========================
# Stage 1: Coarse search with google_travel_explore
# =========================
def search_travel_explore_exact_pair(
    departure_ids_csv: str,
    arrival_id: str,
    outbound_date: str,
    return_date: str,
) -> List[FlightOption]:
    """
    Uses engine=google_travel_explore with exact outbound/return dates.
    This engine supports multiple departure_id values and exact dates. See SerpApi docs.
    """
    params = {
        "engine": "google_travel_explore",
        "departure_id": departure_ids_csv,
        "arrival_id": arrival_id,
        "outbound_date": outbound_date,
        "return_date": return_date,
        "type": 1,                  # round trip
        "travel_class": TRAVEL_CLASS,
        "stops": 2,                 # 1 stop or fewer
        "max_duration": MAX_DURATION_MINUTES,
        "currency": CURRENCY,
        "api_key": SERPAPI_KEY,
    }

    logger.info(
        f"[Stage 1] Explore search | departures={departure_ids_csv} -> {arrival_id} | "
        f"{outbound_date} -> {return_date}"
    )
    response = requests.get(SERPAPI_URL, params=params, timeout=60)
    response.raise_for_status()
    payload = response.json()

    if payload.get("error"):
        raise RuntimeError(payload["error"])

    start_date = payload.get("start_date", outbound_date)
    end_date = payload.get("end_date", return_date)
    flights = payload.get("flights", [])

    logger.info(f"[Stage 1] Raw explore flights returned: {len(flights)}")

    parsed: List[FlightOption] = []
    for item in flights:
        dep_airport = item.get("departure_airport", {}).get("id")
        arr_airport = item.get("arrival_airport", {}).get("id")
        airline = item.get("airline", "Unknown")
        price = item.get("price")
        duration = parse_duration_to_minutes(item.get("duration"))
        stops = int(item.get("number_of_stops", 99))
        booking_link = payload.get("google_flights_url")

        if dep_airport is None or arr_airport is None or price is None:
            continue

        parsed.append(
            FlightOption(
                source="google_travel_explore",
                origin=dep_airport,
                destination=arr_airport,
                departure_date=start_date,
                return_date=end_date,
                airline=airline,
                price_usd=float(price),
                duration_minutes=duration,
                stops=stops,
                booking_link=booking_link,
                currency=CURRENCY,
            )
        )

    return parsed


def coarse_shortlist_pairs() -> List[Tuple[str, str]]:
    """
    Stage 1:
    - Search only anchor trip lengths
    - Use both origins in one request
    - Shortlist the top date pairs by cheapest valid result
    """
    pair_to_best_price: Dict[Tuple[str, str], float] = {}
    pair_to_best_flights: Dict[Tuple[str, str], List[FlightOption]] = {}

    coarse_pairs = generate_coarse_pairs()
    logger.info(f"[Stage 1] Coarse pairs to search: {len(coarse_pairs)}")

    for outbound_date, return_date in coarse_pairs:
        try:
            results = search_travel_explore_exact_pair(
                departure_ids_csv=ORIGINS_CSV,
                arrival_id=DESTINATION,
                outbound_date=outbound_date,
                return_date=return_date,
            )

            valid = [
                f for f in results
                if f.stops <= MAX_STOPS and f.duration_minutes <= MAX_DURATION_MINUTES
            ]

            logger.info(
                f"[Stage 1] Valid coarse flights for {outbound_date}->{return_date}: {len(valid)}"
            )

            if valid:
                best_price = min(f.price_usd for f in valid)
                key = (outbound_date, return_date)
                pair_to_best_price[key] = best_price
                pair_to_best_flights[key] = valid

            time.sleep(REQUEST_SLEEP_SECONDS)

        except Exception as e:
            logger.warning(f"[Stage 1] Failed for {outbound_date}->{return_date}: {e}")

    ranked_pairs = sorted(pair_to_best_price.items(), key=lambda kv: kv[1])

    shortlist = [pair for pair, _ in ranked_pairs[:SHORTLIST_TOP_PAIRS]]
    logger.info(f"[Stage 1] Shortlisted pairs: {shortlist}")
    return shortlist


# =========================
# Stage 2: Validate shortlisted pairs with google_flights
# =========================
def extract_google_flights_items(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = []
    if isinstance(payload.get("best_flights"), list):
        items.extend(payload["best_flights"])
    if isinstance(payload.get("other_flights"), list):
        items.extend(payload["other_flights"])
    return items


def search_google_flights_exact_pair(
    origin: str,
    arrival_id: str,
    outbound_date: str,
    return_date: str,
) -> List[FlightOption]:
    """
    Uses engine=google_flights for exact route/date validation.
    """
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": arrival_id,
        "outbound_date": outbound_date,
        "return_date": return_date,
        "type": 1,
        "travel_class": TRAVEL_CLASS,
        "stops": 2,
        "sort_by": 2,
        "currency": CURRENCY,
        "api_key": SERPAPI_KEY,
    }

    logger.info(
        f"[Stage 2] Exact validation | {origin} -> {arrival_id} | "
        f"{outbound_date} -> {return_date}"
    )

    response = requests.get(SERPAPI_URL, params=params, timeout=60)
    response.raise_for_status()
    payload = response.json()

    if payload.get("error"):
        raise RuntimeError(payload["error"])

    items = extract_google_flights_items(payload)
    logger.info(f"[Stage 2] Raw google_flights items returned: {len(items)}")

    parsed: List[FlightOption] = []

    for item in items:
        price = item.get("price")
        if price is None:
            continue

        segments = parse_segments(item)

        # airline
        airline = item.get("airline")
        if not airline:
            airlines_field = item.get("airlines")
            if isinstance(airlines_field, list) and airlines_field:
                airline = ", ".join(str(x) for x in airlines_field)
            elif segments:
                seg_airlines = []
                for seg in segments:
                    a = seg.get("airline")
                    if a and a not in seg_airlines:
                        seg_airlines.append(a)
                airline = ", ".join(seg_airlines) if seg_airlines else "Unknown"
            else:
                airline = "Unknown"

        # stops
        if "number_of_stops" in item:
            stops = int(item.get("number_of_stops", 99))
        elif "stops" in item and isinstance(item["stops"], int):
            stops = item["stops"]
        else:
            flights_list = item.get("flights")
            if isinstance(flights_list, list):
                stops = max(len(flights_list) - 1, 0)
            else:
                stops = 99

        duration_minutes = parse_duration_to_minutes(item.get("total_duration"))
        if duration_minutes == 999999:
            duration_minutes = parse_duration_to_minutes(item.get("duration"))

        # booking link
        booking_link = None
        booking_options = item.get("booking_options")

        if isinstance(booking_options, list) and booking_options:
            first = booking_options[0]
            if isinstance(first, dict):
                booking_link = first.get("link")

        # fallback to Google Flights results page
        if not booking_link:
            booking_link = payload.get("google_flights_url")

        layovers, layover_summary = parse_layovers(item)

        parsed.append(
            FlightOption(
                source="google_flights",
                origin=origin,
                destination=arrival_id,
                departure_date=outbound_date,
                return_date=return_date,
                airline=airline,
                price_usd=float(price),
                duration_minutes=duration_minutes,
                stops=stops,
                booking_link=booking_link,
                currency=CURRENCY,
                layovers=layovers,
                layover_summary=layover_summary,
                segments=segments,
            )
        )

    return parsed


def validate_shortlisted_pairs(shortlist: List[Tuple[str, str]]) -> List[FlightOption]:
    """
    Stage 2:
    - for each shortlisted date pair
    - validate separately for HKG and PVG using google_flights
    """
    validated: List[FlightOption] = []

    for outbound_date, return_date in shortlist:
        for origin in ORIGINS:
            try:
                results = search_google_flights_exact_pair(
                    origin=origin,
                    arrival_id=DESTINATION,
                    outbound_date=outbound_date,
                    return_date=return_date,
                )
                valid = [
                    f for f in results
                    if f.stops <= MAX_STOPS and f.duration_minutes <= MAX_DURATION_MINUTES
                ]
                logger.info(
                    f"[Stage 2] Valid exact flights for {origin} {outbound_date}->{return_date}: {len(valid)}"
                )
                validated.extend(valid)
                time.sleep(REQUEST_SLEEP_SECONDS)
            except Exception as e:
                logger.warning(
                    f"[Stage 2] Failed for {origin} {outbound_date}->{return_date}: {e}"
                )

    return validated


# =========================
# Final ranking / persistence
# =========================
def rank_best(flights: List[FlightOption]) -> List[FlightOption]:
    logger.info(f"[Rank] Ranking {len(flights)} validated flights")
    return sorted(
        flights,
        key=lambda f: (
            f.price_usd,
            f.stops,
            f.duration_minutes,
        ),
    )[:TOP_K]


def save_run(best_flights: List[FlightOption], coarse_pairs_count: int, shortlist_count: int,
             validated_count: int) -> Dict[str, Any]:
    timestamp = now_iso()

    payload = {
        "timestamp": timestamp,
        "query": {
            "origins": ORIGINS,
            "destination": DESTINATION,
            "departure_start": DEPARTURE_START.isoformat(),
            "departure_end": DEPARTURE_END.isoformat(),
            "min_trip_days": MIN_TRIP_DAYS,
            "max_trip_days": MAX_TRIP_DAYS,
            "coarse_trip_lengths": COARSE_TRIP_LENGTHS,
            "shortlist_top_pairs": SHORTLIST_TOP_PAIRS,
            "max_stops": MAX_STOPS,
            "max_duration_minutes": MAX_DURATION_MINUTES,
            "top_k": TOP_K,
        },
        "stats": {
            "coarse_pairs_count": coarse_pairs_count,
            "shortlist_count": shortlist_count,
            "validated_count": validated_count,
            "saved_count": len(best_flights),
        },
        "best_flights": [f.to_dict() for f in best_flights],
    }

    snapshot_file = SNAPSHOT_DIR / f"flights_{timestamp.replace(':', '-')}.json"
    write_json(snapshot_file, payload)
    append_jsonl(HISTORY_FILE, payload)
    write_json(BEST_FILE, payload)

    logger.info(f"[Save] Snapshot written to {snapshot_file}")
    logger.info(f"[Save] Latest best written to {BEST_FILE}")
    logger.info(f"[Save] History appended to {HISTORY_FILE}")

    return payload


def maybe_alert(current_payload: Dict[str, Any], previous_payload: Optional[Dict[str, Any]]) -> None:
    flights = current_payload.get("best_flights", [])
    if not flights:
        logger.warning("[Alert] No valid flights found this run")
        return

    current_best = min(f["price_usd"] for f in flights)
    logger.info(f"[Alert] Current cheapest validated fare: ${current_best:.2f}")

    if current_best <= ALERT_PRICE_USD:
        logger.warning(
            f"[Alert] Price threshold hit: ${current_best:.2f} <= ${ALERT_PRICE_USD:.2f}"
        )

    if previous_payload and previous_payload.get("best_flights"):
        previous_best = min(f["price_usd"] for f in previous_payload["best_flights"])
        delta = current_best - previous_best
        if delta < 0:
            logger.warning(f"[Alert] Cheapest fare dropped by ${abs(delta):.2f} since last run")
        elif delta > 0:
            logger.info(f"[Alert] Cheapest fare increased by ${delta:.2f} since last run")
        else:
            logger.info("[Alert] Cheapest fare unchanged since last run")


def print_summary(payload: Dict[str, Any]) -> None:
    logger.info("=== Top 3 Validated Flights ===")
    for idx, f in enumerate(payload["best_flights"], start=1):
        logger.info(
            f"{idx}. {f['origin']} -> {f['destination']} | "
            f"{f['airline']} | ${f['price_usd']:.2f} | "
            f"{f['departure_date']} -> {f['return_date']} | "
            f"{f['duration_minutes']} min | {f['stops']} stop(s)"
        )

        if f.get("layover_summary"):
            logger.info(f"   Layovers: {', '.join(f['layover_summary'])}")

        if f.get("booking_link"):
            logger.info(f"   Link: {f['booking_link']}")


# =========================
# Main
# =========================
def main() -> None:
    ensure_dirs()
    previous = load_latest_best()

    logger.info("Flight tracker started")
    logger.info(f"Origins: {ORIGINS}")
    logger.info(f"Destination: {DESTINATION}")
    logger.info(f"Departure window: {DEPARTURE_START} -> {DEPARTURE_END}")
    logger.info(f"Trip length window: {MIN_TRIP_DAYS}-{MAX_TRIP_DAYS} days")
    logger.info(f"Coarse anchor lengths: {COARSE_TRIP_LENGTHS}")

    shortlist = coarse_shortlist_pairs()
    validated = validate_shortlisted_pairs(shortlist)
    best = rank_best(validated)

    payload = save_run(
        best_flights=best,
        coarse_pairs_count=len(generate_coarse_pairs()),
        shortlist_count=len(shortlist),
        validated_count=len(validated),
    )

    print_summary(payload)
    maybe_alert(payload, previous)

    logger.info("Flight tracker finished")


if __name__ == "__main__":
    main()