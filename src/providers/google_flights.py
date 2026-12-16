"""
Google Flights — primp TLS-fingerprinted requests + aria-label HTML parser.

Uses Google's internal protobuf/HTML endpoint (same one the website uses).
The SOCS=CAI cookie bypasses the GDPR consent wall without requiring a browser.
No API key required.

Parsing strategy: extracts all flight details from the accessibility aria-label
attribute on the flight row link. This is more stable than CSS class selectors,
which Google changes frequently via A/B testing.

Round-trip handling:
  Searches each leg as a separate one-way. The cheapest available return flight
  for each inbound date is paired with every outbound option. Displayed price is
  the per-person outbound + per-person return combined.

Dependencies (installed via fast-flights in requirements.txt):
  primp, selectolax, protobuf
"""
import json
import logging
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Optional

from ..config import SearchConfig
from ..filters import _in_window, _parse_time
from ..models import FlightOffer, Itinerary, SearchFailure, Segment

_log = logging.getLogger(__name__)

_LAYOVER_ESTIMATE_MIN = 45   # fabricated layover used when stop times are unknown
_INBOUND_TOP_N = 5           # max inbound options stored per return date

# TLS fingerprint to impersonate. Must be in the installed primp's version range
# (primp 1.2.x recognises chrome_144–146; older ids silently fall back to random).
_DEFAULT_IMPERSONATE = "chrome_146"

# Markers that only appear when Google serves a consent wall, verification or block page
# instead of flight results. Verified absent from valid results pages, so matching
# any of these reliably means "blocked" rather than "genuinely no flights".
_BLOCK_MARKERS = (
    "our systems have detected unusual traffic",
    "/sorry/index",
    "consent.google.com",
    "before you continue to google",
    "verifying your request",   # served with HTTP 200, intermittently
)


def _looks_blocked(html: str) -> bool:
    low = html.lower()
    return any(m in low for m in _BLOCK_MARKERS)


# Results pages embed Google's raw search data under the key 'ds:1'. Items 2 and 3 hold
# the "best" and "other" flights, and are both null when there are no flights.
_RESULTS_DATA_RE = re.compile(
    r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(.*?), sideChannel: \{\}\}\);", re.S
)


def _embedded_flights(html: str) -> Optional[list]:
    """Raw flights in the page's embedded data: [] if Google has none, None if unrecognised."""
    m = _RESULTS_DATA_RE.search(html)
    try:
        data = json.loads(m.group(1))
        if len(data) < 4:
            return None
        return [raw for section in data[2:4] if section for raw in section[0] or []]
    except (AttributeError, ValueError, TypeError, LookupError):
        return None


def _parse_embedded(raw_flights: list) -> list:
    """Convert embedded flights to the same dicts as _parse_html, skipping unreadable ones."""
    def _dt(d: list, t: list) -> datetime:
        hour, minute = (list(t) + [0])[:2]   # zeros are sent as null or left out
        return datetime(*d, hour or 0, minute or 0)

    results = []
    for raw in raw_flights:
        try:
            flight = raw[0]
            dep, arr = _dt(flight[4], flight[5]), _dt(flight[7], flight[8])
            price = raw[1][0][1] if raw[1] and raw[1][0] else None
            results.append({
                "name": " and ".join(flight[1]),
                "departure": dep.strftime("%I:%M %p"),
                "dep_date": dep.strftime("%B %d"),
                "arrival": arr.strftime("%I:%M %p"),
                "arr_date": arr.strftime("%B %d"),
                "duration": f"{flight[9] // 60} hr {flight[9] % 60} min",
                "stops": len(flight[2]) - 1,
                "price": str(price or ""),
            })
        except (TypeError, ValueError, LookupError):
            continue
    return results


def _describe_page(html: str) -> str:
    """One-line summary of a page for the logs, to identify new kinds of empty response."""
    from selectolax.lexbor import LexborHTMLParser

    parser = LexborHTMLParser(html)
    title = parser.css_first("title")
    for node in parser.css("script, style"):
        node.decompose()
    main = parser.css_first('[role="main"]') or parser.body
    text = " ".join(main.text(separator=" ").split()) if main else ""
    return f"{len(html)} chars, title={title.text() if title else None!r}, text={text[:300]!r}"


def search(cfg: SearchConfig, failures: list) -> list:
    """Return the offers found; append a SearchFailure for each date that couldn't be checked."""
    try:
        import primp
        from fast_flights.filter import TFSData
        from fast_flights import FlightData, Passengers
    except ImportError:
        raise RuntimeError("fast-flights not installed. Run: pip install fast-flights")

    if not cfg.origin.iata or not cfg.destination.iata:
        raise ValueError("Google Flights provider requires IATA codes for both origin and destination.")

    seat = _seat_class(cfg.cabin_class)
    passengers = Passengers(
        adults=cfg.adults,
        children=cfg.children,
        infants_in_seat=0,
        infants_on_lap=cfg.infants,
    )

    # Single client reused across all requests (avoids repeated TLS handshakes).
    # The impersonate target must be one primp's installed version recognises, or
    # it silently falls back to a *random* fingerprint (some of which Google blocks).
    # primp drops old Chrome versions on upgrades, so this needs an occasional bump —
    # override via PRIMP_IMPERSONATE if your primp build supports a different range.
    client = primp.Client(impersonate=os.getenv("PRIMP_IMPERSONATE", _DEFAULT_IMPERSONATE))
    delay = cfg.request_delay_seconds

    def _fetch(from_iata: str, to_iata: str, d: date) -> list:
        """Return the priced flights, or raise if this route and date couldn't be checked."""
        tfs = TFSData.from_interface(
            flight_data=[FlightData(date=d.strftime("%Y-%m-%d"), from_airport=from_iata, to_airport=to_iata)],
            trip="one-way",
            passengers=passengers,
            seat=seat,
            max_stops=cfg.max_stops,
        )
        params = {"tfs": tfs.as_b64().decode(), "hl": "en", "tfu": "EgQIABABIgA", "curr": cfg.currency}
        resp = client.get("https://www.google.com/travel/flights", params=params, cookies={"SOCS": "CAI"})
        html = resp.text
        if _looks_blocked(html):
            raise RuntimeError("Google returned a verification page instead of results")
        if resp.status_code != 200:
            raise RuntimeError(f"Google returned HTTP {resp.status_code}")
        flights = _parse_html(html)
        reason = None
        if not flights:
            # Google sometimes leaves the flight list out of the page but still embeds its data
            embedded = _embedded_flights(html)
            flights = _parse_embedded(embedded or [])
            if embedded is None:
                reason = "Google returned an unrecognised page"
            elif embedded and not flights:
                reason = "Google listed flights the app couldn't read"
        priced = [f for f in flights if _parse_price(f["price"])]
        if flights and not priced:
            reason = "Google listed flights without prices"
        if not priced:
            _log.info("%s → %s %s: %s (%s)", from_iata, to_iata, d, reason or "no flights", _describe_page(html))
        if reason:
            raise RuntimeError(reason)
        return priced

    # Pre-fetch top inbound options per return date (round-trip only)
    inbound_best: dict = {}   # date -> list of (fd, itin), sorted cheapest-first
    inbound_failed = False
    in_window = cfg.inbound_departure_window
    in_earliest = _parse_time(in_window.earliest)
    in_latest = _parse_time(in_window.latest)
    use_in_window = bool(in_earliest or in_latest)
    for in_date in (cfg.inbound_dates or []):
        try:
            flights = _fetch(cfg.destination.iata, cfg.origin.iata, in_date)
            valid = []
            for f in flights:
                if use_in_window:
                    itin = _build_itinerary(f, in_date, cfg.destination.iata, cfg.origin.iata)
                    if not itin or not _in_window(itin.departure.time(), in_earliest, in_latest):
                        continue
                valid.append(f)
            top = sorted(valid, key=lambda f: _parse_price(f["price"]))[:_INBOUND_TOP_N]
            pairs = []
            for f in top:
                itin = _build_itinerary(f, in_date, cfg.destination.iata, cfg.origin.iata)
                if itin:
                    pairs.append((f, itin))
            if pairs:
                inbound_best[in_date] = pairs
        except Exception as e:
            inbound_failed = True
            failures.append(SearchFailure(cfg.destination.iata, cfg.origin.iata, in_date, str(e)))
        time.sleep(delay)

    # Without any return flight, offers would show one-way prices as round-trip ones
    if inbound_failed and not inbound_best:
        return []

    all_offers: list = []
    seen: set = set()

    for out_date in cfg.outbound_dates:
        try:
            flights = _fetch(cfg.origin.iata, cfg.destination.iata, out_date)
        except Exception as e:
            failures.append(SearchFailure(cfg.origin.iata, cfg.destination.iata, out_date, str(e)))
            continue
        finally:
            time.sleep(delay)

        for fd in flights:
            out_price = _parse_price(fd["price"])
            out_itin = _build_itinerary(fd, out_date, cfg.origin.iata, cfg.destination.iata)
            if not out_itin:
                continue

            full_name = (fd.get("name") or "").strip()
            raw = {"airline_full_name": full_name}
            if not cfg.inbound_dates or not inbound_best:
                _add(_make_offer(out_itin, None, out_price, 0.0, cfg, raw=raw), seen, all_offers)
            else:
                for in_date in cfg.inbound_dates:
                    if in_date not in inbound_best:
                        continue
                    for in_fd, in_itin in inbound_best[in_date]:
                        in_price = _parse_price(in_fd["price"])
                        _add(_make_offer(out_itin, in_itin, out_price, in_price, cfg, raw=raw), seen, all_offers)

    return all_offers


def _parse_html(html: str) -> list:
    from selectolax.lexbor import LexborHTMLParser

    parser = LexborHTMLParser(html)
    results = []

    for fl in parser.css('div[jsname="IWWDBc"], div[jsname="YdtKid"]'):
        for item in fl.css("ul.Rk10dc li"):
            link = item.css_first("div.JMc5Xc[aria-label]")
            if not link:
                continue
            lbl = link.attributes.get("aria-label", "")

            # Stops + airline from the opening phrase
            flight_m = re.search(r"(Nonstop|\d+ stops?) flight with (.+?)\. Leaves", lbl, re.I)
            if not flight_m:
                continue
            stops_str = flight_m.group(1).lower()
            stops_num = 0 if stops_str == "nonstop" else int(stops_str.split()[0])
            name = flight_m.group(2).strip()

            # Departure: "Leaves ... at {time} on {weekday}, {month} {day}"
            dep_m = re.search(r"Leaves .+? at ([\d:]+\s*(?:AM|PM)) on \w+, (\w+ \d+)", lbl)
            # Arrival: "arrives ... at {time} on {weekday}, {month} {day}"
            arr_m = re.search(r"arrives .+? at ([\d:]+\s*(?:AM|PM)) on \w+, (\w+ \d+)", lbl)
            if not dep_m or not arr_m:
                continue

            # Duration: "Total duration N hr M min"
            dur_m = re.search(r"Total duration (.+?)\.", lbl)
            duration = dur_m.group(1).strip() if dur_m else ""

            # Price from DOM (more precise than the aria-label "From X euros"); empty if Google has none
            price_el = item.css_first(".YMlIz.FpEdX")
            price = (price_el.text(strip=True) if price_el else "").replace(",", "")

            results.append({
                "name": name,
                "departure": dep_m.group(1),
                "dep_date": dep_m.group(2),
                "arrival": arr_m.group(1),
                "arr_date": arr_m.group(2),
                "duration": duration,
                "stops": stops_num,
                "price": price,
            })

    return results


def _add(offer, seen: set, all_offers: list) -> None:
    if offer is None:
        return
    key = (offer.outbound.departure, offer.outbound.airline, offer.price)
    if key not in seen:
        seen.add(key)
        all_offers.append(offer)


def _make_offer(out_itin: Itinerary, in_itin: Optional[Itinerary], out_price: float, in_price: float, cfg: SearchConfig, raw: Optional[dict] = None) -> FlightOffer:
    return FlightOffer(
        id=str(uuid.uuid4()),
        provider="google_flights",
        outbound=out_itin,
        inbound=in_itin,
        price=(out_price + in_price) * cfg.adults,
        outbound_price=out_price,
        inbound_price=in_price,
        currency=cfg.currency,
        cabin_class=cfg.cabin_class or "economy",
        adults=cfg.adults,
        price_available=True,
        raw=raw or {},
    )


def _build_itinerary(fd: dict, flight_date: date, origin_iata: str, dest_iata: str) -> Optional[Itinerary]:
    try:
        dep_dt = _parse_aria_dt(fd["departure"], fd.get("dep_date", ""), flight_date.year)
        arr_dt = _parse_aria_dt(fd["arrival"], fd.get("arr_date", ""), flight_date.year)
        # Fix year rollover: a flight departing 31 Dec arriving 1 Jan gets arr_dt in wrong year
        if arr_dt < dep_dt:
            arr_dt = arr_dt.replace(year=arr_dt.year + 1)
        duration = _parse_duration(fd["duration"])
        stops = fd["stops"]
        airline_name = (fd["name"] or "Unknown").split("·")[0].strip() or "Unknown"
        code = _airline_code(airline_name)
        segments = _build_segments(stops, origin_iata, dest_iata, dep_dt, arr_dt, duration, code, airline_name)
        return Itinerary(segments=segments)
    except Exception:
        return None


def _parse_aria_dt(time_str: str, date_str: str, year: int) -> datetime:
    """Parse from aria-label pieces like '9:35 PM' + 'July 10'."""
    full = f"{time_str.strip()} {date_str.strip()}"
    for fmt in ("%I:%M %p %B %d", "%I:%M %p %b %d"):
        try:
            return datetime.strptime(full, fmt).replace(year=year)
        except ValueError:
            continue
    raise ValueError(f"Cannot parse datetime: time={time_str!r} date={date_str!r}")


def _build_segments(stops: int, origin: str, dest: str, dep_dt: datetime, arr_dt: datetime,
                    total_min: int, code: str, name: str) -> list:
    if stops == 0:
        return [Segment(
            origin=origin, destination=dest,
            departure=dep_dt, arrival=arr_dt,
            airline=code, airline_name=name,
            flight_number=f"{code}????",
            duration_minutes=total_min,
        )]
    leg_min = total_min // (stops + 1)
    segments = []
    cur = dep_dt
    for i in range(stops + 1):
        is_last = i == stops
        seg_arr = arr_dt if is_last else cur + timedelta(minutes=leg_min)
        segments.append(Segment(
            origin=origin if i == 0 else "???",
            destination=dest if is_last else "???",
            departure=cur,
            arrival=seg_arr,
            airline=code, airline_name=name,
            flight_number=f"{code}????",
            duration_minutes=leg_min,
        ))
        cur = seg_arr + timedelta(minutes=_LAYOVER_ESTIMATE_MIN)
    return segments


def _parse_duration(s: str) -> int:
    h = re.search(r"(\d+)\s*hr", s)
    m = re.search(r"(\d+)\s*min", s)
    return (int(h.group(1)) if h else 0) * 60 + (int(m.group(1)) if m else 0)


def _parse_price(s: str) -> float:
    digits = re.sub(r"[^\d.]", "", (s or "").replace(",", ""))
    return float(digits) if digits else 0.0


def _seat_class(cabin_str: str) -> str:
    return {
        "economy": "economy",
        "premium_economy": "premium-economy",
        "business": "business",
        "first": "first",
    }.get((cabin_str or "economy").lower(), "economy")


_AIRLINE_CODES = {
    "vueling": "VY", "ryanair": "FR", "iberia": "IB", "british airways": "BA",
    "easyjet": "U2", "lufthansa": "LH", "air france": "AF", "klm": "KL",
    "american airlines": "AA", "delta": "DL", "united": "UA", "wizz air": "W6",
    "norwegian": "DY", "tap air portugal": "TP", "swiss": "LX",
    "brussels airlines": "SN", "finnair": "AY", "turkish airlines": "TK",
    "aer lingus": "EI", "transavia": "TO", "volotea": "V7", "binter": "NT",
    "tui": "BY", "jet2": "LS",
}

# Pre-compiled regex: longest names first to avoid prefix collisions (O(1) per lookup vs O(n) scan)
_AIRLINE_REGEX = re.compile(
    "|".join(re.escape(k) for k in sorted(_AIRLINE_CODES, key=len, reverse=True)),
    re.I,
)


def _airline_code(name: str) -> str:
    m = _AIRLINE_REGEX.search(name)
    if m:
        return _AIRLINE_CODES[m.group(0).lower()]
    return name[:2].upper() if len(name) >= 2 else "??"
