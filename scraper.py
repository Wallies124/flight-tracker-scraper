import os
import re
import time
import random
from datetime import datetime, timezone
import requests
from fast_flights import FlightQuery, Passengers, create_query, get_flights

APPS_SCRIPT_URL = os.environ.get("APPS_SCRIPT_URL", "").strip()
API_TOKEN = os.environ.get("API_TOKEN", "").strip()


def parse_price(price_val):
    """Extract numeric price from strings like 'ZAR 1,234', '$450', or raw ints."""
    if isinstance(price_val, (int, float)):
        return int(price_val)
    if not price_val:
        return None
    digits = re.sub(r"[^\d]", "", str(price_val))
    return int(digits) if digits else None


def parse_duration_minutes(duration_str):
    """Convert strings like '2 hr 15 min' to total minutes."""
    if not duration_str:
        return ""
    if isinstance(duration_str, int):
        return duration_str
    hours = re.search(r"(\d+)\s*h", str(duration_str))
    mins = re.search(r"(\d+)\s*m", str(duration_str))
    total = (int(hours.group(1)) * 60 if hours else 0) + (int(mins.group(1)) if mins else 0)
    return total if total > 0 else str(duration_str)


def fetch_active_routes():
    resp = requests.get(
        APPS_SCRIPT_URL,
        params={"mode": "api", "token": API_TOKEN},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Apps Script error: {data.get('error')}")
    return data.get("routes", [])


def scrape_route(route):
    origin = str(route["origin"]).strip().upper()
    dest = str(route["destination"]).strip().upper()
    dep_date = str(route["departure_date"])[:10]
    ret_date = str(route.get("return_date", ""))[:10]
    trip_type = str(route.get("trip_type", "round-trip")).strip().lower()
    seat_class = str(route.get("seat_class", "economy")).strip().lower()
    adults = int(route.get("adults") or 1)
    currency = str(route.get("currency", "ZAR")).strip().upper()
    max_stops_raw = route.get("max_stops")

    flight_queries = [
        FlightQuery(date=dep_date, from_airport=origin, to_airport=dest)
    ]
    if trip_type == "round-trip" and ret_date:
        flight_queries.append(
            FlightQuery(date=ret_date, from_airport=dest, to_airport=origin)
        )
        ff_trip = "round-trip"
    else:
        ff_trip = "one-way"

    kwargs = {
        "flights": flight_queries,
        "seat": seat_class,
        "trip": ff_trip,
        "passengers": Passengers(adults=adults),
        "currency": currency,
    }
    if max_stops_raw not in (None, ""):
        kwargs["max_stops"] = int(max_stops_raw)

    query = create_query(**kwargs)
    flights = get_flights(query)

    if not flights:
        return None

    # Find cheapest valid flight
    cheapest = None
    cheapest_price = None
    for f in flights:
        p = parse_price(getattr(f, "price", None))
        if p and p > 0 and (cheapest_price is None or p < cheapest_price):
            cheapest = f
            cheapest_price = p

    if not cheapest:
        return None

    # Normalize fields across fast-flights versions
    airline = getattr(cheapest, "name", "") or ", ".join(getattr(cheapest, "airlines", []))
    stops = getattr(cheapest, "stops", "")
    duration = parse_duration_minutes(getattr(cheapest, "duration", ""))
    dep_time = getattr(cheapest, "departure", "")
    arr_time = getattr(cheapest, "arrival", "")
    summary = f"{origin} {dep_time} -> {dest} {arr_time}".strip()

    return {
        "route_id": route["id"],
        "lowest_price": cheapest_price,
        "currency": currency,
        "airline": str(airline),
        "stops": stops,
        "duration_minutes": duration,
        "flight_summary": summary,
    }


def post_results(results):
    resp = requests.post(
        APPS_SCRIPT_URL,
        json={"token": API_TOKEN, "results": results},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def main():
    if not APPS_SCRIPT_URL or not API_TOKEN:
        raise SystemExit("Missing APPS_SCRIPT_URL or API_TOKEN environment variables.")

    print(f"[{datetime.now(timezone.utc).isoformat()}] Fetching active routes...")
    routes = fetch_active_routes()
    print(f"Found {len(routes)} active route(s).")

    results = []
    for i, route in enumerate(routes):
        rid = route.get("id")
        pair = f"{route.get('origin')}->{route.get('destination')}"
        print(f"Checking {rid} ({pair})...")
        try:
            res = scrape_route(route)
            if res:
                print(f"  ✓ Cheapest: {res['currency']} {res['lowest_price']} ({res['airline']})")
                results.append(res)
            else:
                print(f"  ! No priced flights returned for {rid}")
        except Exception as e:
            print(f"  ✗ Error scraping {rid}: {e}")

        if i < len(routes) - 1:
            time.sleep(random.uniform(3, 7))

    if results:
        print(f"Posting {len(results)} result(s) to Google Sheet...")
        reply = post_results(results)
        print("Apps Script response:", reply)
    else:
        print("No results to post.")


if __name__ == "__main__":
    main()
