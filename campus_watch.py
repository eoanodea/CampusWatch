#!/usr/bin/env python3
"""Campus Groningen watcher: push to your phone (ntfy) the moment a viewing slot
opens on any self-contained listing (not a room) priced at or above MIN_PRICE_EUR.

Two loops in one:
  - sweep: every SWEEP_SECONDS, read all listing pages to find candidates
  - fast:  every INTERVAL_SECONDS, check each candidate's detail page for a
           bookable ("Deelnemen") viewing slot

Env vars:
  NTFY_TOPIC        required - your private ntfy topic
  NTFY_SERVER       default https://ntfy.sh
  MIN_PRICE_EUR     default 800
  MAX_PRICE_EUR     default none (no upper limit)
  INTERVAL_SECONDS  default 30
  SWEEP_SECONDS     default 180
  OPEN_BROWSER      default 1 - also open the listing on this computer
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from bs4 import BeautifulSoup

BASE_URL = "https://campusgroningen.com"
LIST_URL = BASE_URL + "/huren-groningen?page_id=222&p={page}&per-page=18"
MAX_PAGES = 10
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
STATE_FILE = Path(__file__).with_name("state.json")

MIN_PRICE = int(os.environ.get("MIN_PRICE_EUR", "800"))
MAX_PRICE = int(os.environ["MAX_PRICE_EUR"]) if os.environ.get("MAX_PRICE_EUR") else None
INTERVAL = int(os.environ.get("INTERVAL_SECONDS", "30"))
SWEEP = int(os.environ.get("SWEEP_SECONDS", "180"))
OPEN_BROWSER = os.environ.get("OPEN_BROWSER", "1") == "1"
REQUEST_GAP = 1.0  # seconds between requests, so we don't hammer the site
# RUN_ONCE=1: do one sweep + one slot check, then exit (for GitHub Actions/cron).
RUN_ONCE = os.environ.get("RUN_ONCE") == "1"
if RUN_ONCE:
    OPEN_BROWSER = False


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def fetch(url, attempts=3):
    """GET with retries: the site occasionally stalls on the TLS handshake."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == attempts:
                raise  # 403/404 etc: retrying just annoys them more
            log(f"fetch retry {attempt}/{attempts - 1} for {url}: {exc!r}")
            time.sleep(5 * attempt)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == attempts:
                raise
            log(f"fetch retry {attempt}/{attempts - 1} for {url}: {exc!r}")
            time.sleep(5 * attempt)


def parse_price(text):
    m = re.search(r"€\s*([\d.]+)", text)
    return int(m.group(1).replace(".", "")) if m else None


def fetch_listings():
    """{path: {url, street, price_text, price}} across all result pages."""
    listings = {}
    for page in range(1, MAX_PAGES + 1):
        soup = BeautifulSoup(fetch(LIST_URL.format(page=page)), "html.parser")
        added = False
        for panel in soup.select("div.panel[data-key]"):
            link = panel.find("a", href=re.compile(r"^/woning/"))
            if not link or link["href"] in listings:
                continue
            paras = [p.get_text(" ", strip=True) for p in link.find_all("p")]
            footer = link.select_one(".panel-footer")
            price_text = footer.get_text(" ", strip=True) if footer else ""
            listings[link["href"]] = {
                "url": BASE_URL + link["href"],
                "street": paras[0] if paras else link["href"],
                "price_text": price_text,
                "price": parse_price(price_text),
            }
            added = True
        if not added:  # past the last page the site repeats or shows nothing
            break
        time.sleep(REQUEST_GAP)
    return listings


def fetch_detail(url):
    """(woningtype or None, {slot_text: is_bookable})"""
    soup = BeautifulSoup(fetch(url), "html.parser")
    m = re.search(r"woningtype\s+(\S+)", soup.get_text(" ", strip=True))
    slots = {}
    # The slot table is rendered twice (desktop + mobile); dict dedupes.
    for row in soup.select(".makelaarButtons table tr"):
        cells = row.find_all("td")
        if len(cells) >= 2:
            slots[cells[0].get_text(" ", strip=True)] = (
                "deelnemen" in cells[1].get_text(" ", strip=True).lower())
    return (m.group(1).lower() if m else None), slots


def in_range(listing):
    p = listing["price"]
    if p is None:  # unknown price: better a false alarm than a miss
        return True
    return p >= MIN_PRICE and (MAX_PRICE is None or p <= MAX_PRICE)


def notify(title, body, url, urgent):
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(
        f"{server}/{os.environ['NTFY_TOPIC']}", data=body.encode(),
        headers={"Title": title.encode("utf-8").decode("latin-1", "replace"),
                 "Click": url, "Priority": "urgent" if urgent else "default",
                 "Tags": "rotating_light" if urgent else "house"},
    )
    try:
        urllib.request.urlopen(req, timeout=20).close()
    except Exception as exc:  # noqa: BLE001
        log(f"ntfy failed: {exc!r}")
    if urgent and OPEN_BROWSER:
        webbrowser.open(url)


def load_state():
    if STATE_FILE.exists():
        s = json.loads(STATE_FILE.read_text())
        return {"seen": set(s["seen"]), "types": s["types"], "alerted": set(s["alerted"]),
                "baselined": True}
    return {"seen": set(), "types": {}, "alerted": set(), "baselined": False}


def save_state(st):
    STATE_FILE.write_text(json.dumps({
        "seen": sorted(st["seen"]), "types": st["types"],
        "alerted": sorted(st["alerted"])}, indent=1))


def check_candidates(candidates, st, new_paths):
    """Check each candidate's detail page; alert on new bookable slots."""
    still_open = set()
    for path, listing in list(candidates.items()):
        try:
            htype, slots = fetch_detail(listing["url"])
        except Exception as exc:  # noqa: BLE001 - keep alert state on a failed fetch
            log(f"detail fetch failed {path}: {exc!r}")
            still_open |= {k for k in st["alerted"] if k.startswith(path + "|")}
            continue
        finally:
            time.sleep(REQUEST_GAP)

        if htype:
            st["types"][path] = htype
        if htype == "kamer":
            candidates.pop(path)  # never check this one again
            continue

        if path in new_paths:
            new_paths.discard(path)
            notify(f"New listing: {listing['street']}", listing["price_text"],
                   listing["url"], urgent=False)
            log(f"NEW LISTING {listing['street']} | {listing['price_text']}")

        for slot, bookable in slots.items():
            if not bookable:
                continue
            key = f"{path}|{slot}"
            still_open.add(key)
            if key not in st["alerted"]:
                notify(f"BOOK NOW: {listing['street']}",
                       f"{slot} - {listing['price_text']}", listing["url"], urgent=True)
                log(f"OPEN SLOT {listing['street']} | {slot} | {listing['url']}")
    # A slot that fills up drops out, so if it reopens you get alerted again.
    st["alerted"] = still_open


def main():
    if not os.environ.get("NTFY_TOPIC"):
        sys.exit("Set NTFY_TOPIC first.")
    st = load_state()
    candidates, new_paths, last_sweep = {}, set(), 0.0
    log(f"Watching: >= EUR {MIN_PRICE}" + (f" and <= {MAX_PRICE}" if MAX_PRICE else "")
        + f", no rooms, slots every {INTERVAL}s, sweep every {SWEEP}s")

    while True:
        start = time.time()
        try:
            if start - last_sweep >= SWEEP:
                listings = fetch_listings()
                last_sweep = start
                if not listings:
                    log("0 listings parsed - site down or layout changed")
                    if RUN_ONCE:
                        sys.exit(1)  # make the Actions run go red
                else:
                    fresh = set(listings) - st["seen"]
                    if st["baselined"]:
                        new_paths |= {p for p in fresh if in_range(listings[p])}
                    st["seen"] |= set(listings)
                    st["baselined"] = True
                    candidates = {p: l for p, l in listings.items()
                                  if in_range(l) and st["types"].get(p) != "kamer"}
                    log(f"sweep: {len(listings)} listings, {len(candidates)} candidates")
            check_candidates(candidates, st, new_paths)
            save_state(st)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - keep going through blips
            log(f"error: {exc!r}")
            if RUN_ONCE:
                sys.exit(1)
        if RUN_ONCE:
            return
        time.sleep(max(0.0, INTERVAL - (time.time() - start)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
