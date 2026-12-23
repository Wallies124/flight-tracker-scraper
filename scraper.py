import os
import re
import time
import random
from datetime import datetime, timezone
import requests
from playwright.sync_api import sync_playwright

APPS_SCRIPT_URL = os.environ.get("APPS_SCRIPT_URL", "").strip()
API_TOKEN = os.environ.get("API_TOKEN", "").strip()


def parse_price(text):
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", str(text))
    return int(digits) if digits else None


def parse_duration_minutes(duration_str):
    if not duration_str:
        return ""
    hours = re.search(r"(\d+)\s*h", str(duration_str), re.I)
    mins = re.search(r"(\d+)\s*m", str(duration_str), re.I)
    total = (int(hours.group(1)) * 60 if hours else 0) + (int(mins.group(1)) if mins else 0)
    return total if total > 0 else str(duration_str)


def build_google_flights_url(origin, dest, dep_date, ret_date, trip_type, seat_class, adults, currency):
    url = f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{dep_date}"
    if trip_type == "round-trip" and ret_date:
        url += f"+returning+{ret_date}"
    else:
        url += "+one+way"
    if seat_class and seat_class != "economy":
        url += f"+{seat_class.replace('-', '+')}"
    if adults > 1:
        url += f"+{adults}+adults"
    url += f"&curr={currency}&hl=en"
    return url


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


def scrape_route_playwright(page, route):
    origin = str(route["origin"]).strip().upper()
    dest = str(route["destination"]).strip().upper()
    dep_date = str(route.get("departure_date", "")).strip()[:10]
    ret_date = str(route.get("return_date", "")).strip()[:10]
    trip_type = str(route.get("trip_type", "round-trip")).strip().lower()
    seat_class = str(route.get("seat_class", "economy")).strip().lower()
    adults = int(route.get("adults") or 1)
    currency = str(route.get("currency", "ZAR")).strip().upper()

    url = build_google_flights_url(origin, dest, dep_date, ret_date, trip_type, seat_class, adults, currency)
    print(f"  Opening: {url}")

    page.goto(url, wait_until="networkidle", timeout=60000)

    # Dismiss cookie consent dialog if Google shows one
    for btn_text in ["Accept all", "Reject all", "I agree"]:
        try:
            btn = page.get_by_role("button", name=btn_text)
            if btn.first.is_visible(timeout=2000):
                btn.first.click()
                page.wait_for_load_state("networkidle", timeout=15000)
                break
        except Exception:
            pass

    page.wait_for_timeout(4000)

    # Log page title so we know whether Google rendered results or a consent/block page
    print(f"  Page title: {page.title()}")

    # Semantic selector: any <li> on the page that contains a flight duration or price
    items = page.locator("li")
    total_li = items.count()
    print(f"  Scanning {total_li} <li> element(s)...")

    parsed_flights = []
    for i in range(total_li):
        card_text = ""
        try:
            card_text = items.nth(i).inner_text(timeout=500)
        except Exception:
            continue

        if not card_text or len(card_text) < 20:
            continue

        # Must look like a flight row: has a duration (e.g. "2 hr 10 min") AND a time range
        dur_match = re.search(r"(\d+\s*hr(?:\s*\d+\s*min)?|\d+\s*min)", card_text, re.I)
        time_match = re.search(r"(\d{1,2}:\d{2}(?:\s?[AP]M)?)\s*[–-]\s*(\d{1,2}:\d{2}(?:\s?[AP]M)?)", card_text)
        if not dur_match or not time_match:
            continue

        lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]

        # Find price in card lines (e.g. "ZAR 2,896", "R 2,896", "$450")
        price_val = None
        for ln in reversed(lines):
            m = re.search(rf"(?:{re.escape(currency)}|R|\$|€|£)\s*([\d,\s]+)", ln)
            if m:
                val = parse_price(m.group(1))
                if val and 200 <= val <= 500000:
                    price_val = val
                    break

        if not price_val:
            continue

        times_str = f"{time_match.group(1)} - {time_match.group(2)}"
        duration_min = parse_duration_minutes(dur_match.group(1))

        if re.search(r"\bNonstop\b", card_text, re.I):
            stops = 0
        else:
            st_match = re.search(r"(\d+)\s*stop", card_text, re.I)
            stops = int(st_match.group(1)) if st_match else ""

        airline = ""
        for ln in lines:
            if any(skip in ln.lower() for skip in ["hr", "min", "nonstop", "stop", "kg co", "round trip", "one way", "zar", "r ", "$", "€", "£", "emissions"]):
                continue
            if re.search(r"\d{1,2}:\d{2}", ln):
                continue
            if len(ln) >= 2:
                airline = ln
                break

        summary = f"{times_str} | {airline} | {url}".strip(" |")
        parsed_flights.append({
            "route_id": route["id"],
            "lowest_price": price_val,
            "currency": currency,
            "airline": airline or "Unknown",
            "stops": stops,
            "duration_minutes": duration_min,
            "flight_summary": summary,
            "url": url,
        })

    if not parsed_flights:
        # Print a short debug sample of body text so we can see what's on the page
        try:
            body_preview = page.locator("body").inner_text(timeout=3000)[:400].replace("\n", " | ")
            print(f"  ! Body preview: {body_preview}")
        except Exception:
            pass
        return None

    print(f"  Parsed {len(parsed_flights)} flight option(s).")
    return min(parsed_flights, key=lambda x: x["lowest_price"])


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
    if not routes:
        return

    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
            viewport={"width": 1280, "height": 900},
        )
        page = context.new_page()

        for i, route in enumerate(routes):
            rid = route.get("id")
            pair = f"{route.get('origin')}->{route.get('destination')}"
            print(f"Checking {rid} ({pair})...")
            try:
                res = scrape_route_playwright(page, route)
                if res:
                    print(
                        f"  ✓ Cheapest: {res['currency']} {res['lowest_price']} | "
                        f"{res['airline']} | stops={res['stops']} | {res['duration_minutes']} min"
                    )
                    results.append(res)
                else:
                    print(f"  ! No rendered flight cards parsed for {rid}")
            except Exception as e:
                print(f"  ✗ Error scraping {rid}: {e}")

            if i < len(routes) - 1:
                time.sleep(random.uniform(3, 6))

        browser.close()

    if results:
        print(f"Posting {len(results)} result(s) to Google Sheet...")
        reply = post_results(results)
        print("Apps Script response:", reply)
    else:
        print("No results to post.")


if __name__ == "__main__":
    main()
