"""USPS tracking read from usps.com by the browser extension.

Since April 2026 USPS only gives API tracking data to shippers and licensed providers, and 17TRACK
rejects USPS numbers on unlicensed plans. For those packages the ParcelDeck Chrome extension opens the
public tracking page on tools.usps.com in the user's own browser and sends the scan history here.
"""
import re
from datetime import datetime

# Order matters: first match wins.
STATUS_RULES = [
    (r"\bdelivered\b(?!.*\b(?:attempt|exception)\b)", "Delivered"),
    (r"out for delivery", "OutForDelivery"),
    (r"available for pickup|ready for pickup|held at post office|at post office.*pickup", "AvailableForPickup"),
    (r"delivery attempted|notice left|no access to delivery|attempted", "DeliveryFailure"),
    (r"\balert\b|exception|return(?:ed)? to sender|undeliverable|damaged|refused|insufficient address|"
     r"held in customs|customs.*(?:held|required)|delayed|seized", "Exception"),
    (r"label created|pre-shipment|shipping label created|awaiting item|shipment received, package acceptance pending",
     "InfoReceived"),
    (r"in transit|in-transit|arrived|departed|accepted|processed|processing|moving through network|"
     r"on its way|en route|forwarded|origin post|picked up|arriving", "InTransit"),
    (r"not available|label created, not yet in system|status not available", "NotFound"),
]


def status_from_text(*texts: str) -> str:
    for t in texts:
        if not t:
            continue
        low = t.lower()
        for pat, status in STATUS_RULES:
            if re.search(pat, low):
                return status
    return "InTransit"


MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], 1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})


def parse_usps_time(text: str) -> str:
    """'November 20, 2026, 2:15 pm' / 'November 20, 2026' / 'Nov 20, 2026 at 2:15 PM' -> ISO local time."""
    if not text:
        return ""
    m = re.search(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})(?:[,\s]+(?:at\s+)?(\d{1,2}):(\d{2})\s*([ap])\.?m\.?)?",
                  text, re.I)
    if not m or m.group(1).lower() not in MONTHS:
        return ""
    month, day, year = MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3))
    hour, minute = 0, 0
    if m.group(4):
        hour, minute = int(m.group(4)) % 12, int(m.group(5))
        if m.group(6).lower() == "p":
            hour += 12
    try:
        return datetime(year, month, day, hour, minute).isoformat(timespec="minutes")
    except ValueError:
        return ""


def parse_expected(text: str) -> str:
    """'Expected Delivery by TUESDAY 2 December 2026' / 'Expected Delivery on Tuesday, December 2, 2026' -> date."""
    if not text:
        return ""
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})", text) or None
    if m and m.group(2).lower() in MONTHS:
        try:
            return datetime(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1))).strftime("%Y-%m-%dT00:00:00Z")
        except ValueError:
            return ""
    iso = parse_usps_time(text)
    return iso[:10] + "T00:00:00Z" if iso else ""


def build(payload: dict) -> dict:
    """Extension payload -> package columns (same shape as main.parse_track)."""
    events = []
    for e in payload.get("events") or []:
        desc = (e.get("description") or "").strip()
        if not desc:
            continue
        events.append({
            "time": parse_usps_time(e.get("time") or ""), "time_utc": "",
            "description": desc[:300], "location": (e.get("location") or "").strip()[:120],
            "stage": "", "provider": "USPS", "country": "US", "city": "", "state": "", "postal": "",
            "lat": None, "lon": None,
        })
    # USPS lists newest first; keep that order but make sure of it when times are known.
    if all(e["time"] for e in events):
        events.sort(key=lambda e: e["time"], reverse=True)
    latest = events[0] if events else {}
    headline = (payload.get("status") or "").strip()
    status = status_from_text(headline, latest.get("description", "")) if (headline or events) else "NotFound"
    eta = parse_expected(payload.get("expected") or "")
    import json
    return {
        "carrier_name": "USPS",
        "status": status,
        "sub_status": headline[:120],
        "last_event": latest.get("description", headline)[:300],
        "last_location": latest.get("location", ""),
        "last_event_time": latest.get("time", ""),
        "eta_from": eta, "eta_to": eta,
        "events_json": json.dumps(events),
        "providers_json": json.dumps([{"key": 21051, "name": "USPS", "homepage": "https://www.usps.com", "tel": None,
                                       "country": "US"}]),
    }


def is_usps_block(err: dict) -> bool:
    """17TRACK rejection meaning 'USPS not available on this plan'."""
    msg = str(err.get("message", ""))
    return err.get("code") == -18019823 or ("USPS" in msg and "21051" in msg) or "-18019823" in msg
