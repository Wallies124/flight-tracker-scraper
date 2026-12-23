import os
import re
import time
import random
import traceback
from datetime import datetime, timezone
import requests
from fast_flights import FlightQuery, Passengers, create_query, get_flights

APPS_SCRIPT_URL = os.environ.get("APPS_SCRIPT_URL", "").strip()
API_TOKEN = os.environ.get("API_TOKEN", "").strip()

CURRENCY_SYMBOLS = {
    "ZAR": r"(?:ZAR|R)\s?",
    "USD": r"(?:USD|\$)\s?",
    "EUR": r"(?:EUR|€)\s?",
    "GBP": r"(?:GBP|£)\s?",
}


def parse_price(price_val):
    """Extract numeric price from strings like 'ZAR 1,234', 'R 2,450', or raw ints."""
    if isinstance(price_val, (int, float)):
        return int(price_val)
    if not price_val:
        return None
    digits = re.sub(r"[^\d]", "", str(price_val))
    return int(digits) if digits else None


def parse_duration_minutes(duration_str):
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


def extract_flights_list(result):
    if result is None:
        return []
    if isinstance(result, list):
        return result
    if hasattr(result, "flights") and result.flights:
        return list(result.flights)
    try:
        return list(result)
    except TypeError:
        return []


def fallback_regex_scrape(origin, dest, dep_date, ret_date, currency):
    """Extract lowest flight price directly from Google Flights' 1.8 MB HTML."""
    url = f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{dep_date}"
    if ret_date:
        url += f"+returning+{ret_date}"
    url += f"&curr={currency}&hl=en"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    resp = requests.get(url, headers=headers, timeout=30)
    text = resp.text
    print(f"  Fallback HTTP status: {resp.status_code}, bytes: {len(text)}")

    if "Before you continue to Google" in text:
        print("  ! Google returned a cookie consent page.")
        return None

    found = []

    # Pattern 1: Google Flights aria-labels like "From 2450 South African rand"
    for m in re.findall(r"From\s+([\d,\s]+?)\s+(?:South African rand|US dollars|euros|British pounds)", text, re.I):
        val = parse_price(m)
        if val and val >= 200:
            found.append(val)

    # Pattern 2: Visible currency text like "R2,450", "ZAR 2,450", "R\xa02,450"
    sym_pat = CURRENCY_SYMBOLS.get(currency, rf"{re.escape(currency)}\s?")
    for m in re.findall(rf"{sym_pat}([\d,]+(?:\s\d{{3}})*)", text):
        val = parse_price(m)
        if val and 200 <= val <= 500000:
            found.append(val)

    # Pattern 3: Non-breaking space variants inside spans like "R&nbsp;2,450"
    text_unescaped = text.replace("&nbsp;", " ").replace("\\u00a0", " ")
    for m in re.findall(rf"{sym_pat}([\d,]+)", text_unescaped):
        val = parse_price(m)
        if val and 200 <= val <= 500000:
            found.append(val)

    if not found:
        # Debug snippet to see how prices appear if still missed
        sample = re.findall(r"rand|ZAR|round trip|lowest", text, re.I)
        print(f"  ! Debug keyword hits in HTML: {sample[:10]}")
        return None

    lowest = min(found)
    print(f"  Fallback found {len(found)} price candidates; min={lowest} (top 5: {sorted(set(found))[:5]})")

    return {
        "lowest_price": lowest,
        "currency": currency,
        "airline": "Google Flights",
        "stops": "",
        "duration_minutes": "",
        "flight_summary": f"{origin} -> {dest} ({dep_date}{(' / ' + ret_date) if ret_date else ''})",
    }


def scrape_route(route):
    origin = str(route["origin"]).strip().upper()
    dest = str(route["destination"]).strip().upper()
    dep_date = str(route.get("departure_date", "")).strip()[:10]
    ret_date = str(route.get("return_date", "")).strip()[:10]
    trip_type = str(route.get("trip_type", "round-trip")).strip().lower()
    seat_class = str(route.get("seat_class", "economy")).strip().lower()
    adults = int(route.get("adults") or 1)
    currency = str(route.get("currency", "ZAR")).strip().upper()
    max_stops_raw = route.get("max_stops")

    if not dep_date:
        raise ValueError(f"Missing departure_date for route {route.get('id')}")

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

    print(f"  Querying: {origin}->{dest} | {ff_trip} | dep={dep_date} ret={ret_date or 'N/A'} | {seat_class} | {currency}")

    try:
        query = create_query(**kwargs)
        raw_result = get_flights(query)
        flights = extract_flights_list(raw_result)

        cheapest = None
        cheapest_price = None
        for f in flights:
            p = parse_price(getattr(f, "price", None))
            if p and p > 0 and (cheapest_price is None or p < cheapest_price):
                cheapest = f
                cheapest_price = p

        if cheapest:
            airline = getattr(cheapest, "name", "") or ", ".join(getattr(cheapest, "airlines", []) or [])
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
    except IndexError:
        print("  ! fast-flights parser hit IndexError. Trying fallback...")
        fb = fallback_regex_scrape(origin, dest, dep_date, ret_date, currency)
        if fb:
            fb["route_id"] = route["id"]
            return fb
        return None

    return None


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
            traceback.print_exc()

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
