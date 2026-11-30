"""Turning carrier scan locations into map coordinates.

Carrier locations are free text ("KEARNY NJ DISTRIBUTION CENTER", "Guangzhou, CN", "BROOKLYN, NY 11201").
We clean them into a place query, geocode with Nominatim (OpenStreetMap) at most 1 request/second as its
usage policy requires, and cache every answer (including misses) in SQLite so each place is looked up once.
17TRACK sometimes includes coordinates on events; those are used directly.
"""
import asyncio
import logging
import os
import re
import time

import httpx

log = logging.getLogger("parceldeck")

GEOCODER_URL = os.getenv("GEOCODER_URL", "https://nominatim.openstreetmap.org").rstrip("/")
MAP_ENABLED = os.getenv("MAP_ENABLED", "true").lower() in ("1", "true", "yes")
# Map tiles: Esri gray canvas works without a key. CARTO (since Sept 2026) needs a free key from
# carto.com/basemaps/apikey; when CARTO_API_KEY is set, CARTO's Positron / Dark Matter are used instead.
CARTO_API_KEY = os.getenv("CARTO_API_KEY", "").strip()
USER_AGENT = os.getenv("GEOCODER_USER_AGENT", "ParcelDeck/1.2 (self-hosted package tracker; github.com/mstras/ParcelDeck)")

US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
                "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR GU VI".split())
COUNTRY_NAMES = {
    "UNITED STATES": "us", "USA": "us", "U.S.": "us", "CHINA": "cn", "CANADA": "ca", "UNITED KINGDOM": "gb",
    "GERMANY": "de", "JAPAN": "jp", "HONG KONG": "hk", "SOUTH KOREA": "kr", "KOREA": "kr", "MEXICO": "mx",
    "NETHERLANDS": "nl", "BELGIUM": "be", "FRANCE": "fr", "SINGAPORE": "sg", "TAIWAN": "tw", "VIETNAM": "vn",
    "INDIA": "in", "AUSTRALIA": "au", "POLAND": "pl", "SPAIN": "es", "ITALY": "it", "THAILAND": "th",
}
NOT_A_PLACE = re.compile(r"^\s*(?:in[ -]?transit|en route|unknown|n/?a|none|null|-+|origin|destination|"
                         r"departed|arrived|on the way|pending|not available)\s*$", re.I)
FACILITY_WORDS = re.compile(
    r"\b(?:NETWORK|REGIONAL|INTERNATIONAL|INTL|ISC|USPS|UPS|FEDEX|DHL|CAINIAO|LOGISTICS|PROCESSING|DISTRIBUTION|"
    r"SORT(?:ING)?|DELIVERY|POST(?:AL)?|EXCHANGE|CUSTOMS|SERVICE|PARCEL|SHIPPING|MAIL|AIRPORT|"
    r"CENTER|CENTRE|FACILITY|HUB|STATION|OFFICE|DEPOT|ANNEX|GATEWAY|TERMINAL|WAREHOUSE|BRANCH|P&DC|P&DF|"
    r"NDC|RDC|DC|PO)\b\.?", re.I)


def clean_location(loc: str, country_hint: str = "") -> tuple[str, str] | None:
    """Return (query, countrycode) for Nominatim, or None if there's nothing city-level to look up."""
    if not loc:
        return None
    s = re.sub(r"\s+", " ", loc.replace(" ", " ")).strip(" ,-")
    s = re.sub(r"\(.*?\)", "", s)
    cc = (country_hint or "").lower()[:2]
    if s.upper().strip(" .") in ("HONG KONG", "SINGAPORE"):  # city-states: a country name is a real place
        return s.title(), COUNTRY_NAMES[s.upper().strip(" .")]
    if s.upper().strip(" .") in COUNTRY_NAMES or NOT_A_PLACE.match(s):
        return None

    # Trailing country name/code: "Guangzhou, CN", "Shenzhen, China", "Kearny, NJ, United States"
    m = re.search(r"(?:,|\s)\s*([A-Za-z .]+)$", s)
    if m and m.group(1).strip().upper() in COUNTRY_NAMES:
        cc = cc or COUNTRY_NAMES[m.group(1).strip().upper()]
        s = s[: m.start()].strip(" ,")
    m = re.search(r",\s*([A-Z]{2})$", s)
    if m and m.group(1) not in US_STATES:
        cc = cc or m.group(1).lower()
        s = s[: m.start()].strip(" ,")

    s = FACILITY_WORDS.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,-/")

    # US: "BROOKLYN, NY 11201" / "KEARNY NJ" / "Louisville, KY, United States"
    m = re.match(r"^(.*?)[,\s]+([A-Za-z]{2})(?:[,\s]+(\d{5})(?:-\d{4})?)?$", s)
    if m and m.group(2).upper() in US_STATES and m.group(1).strip():
        city = m.group(1).strip(" ,").title()
        q = f"{city}, {m.group(2).upper()}" + (f" {m.group(3)}" if m.group(3) else "")
        return q, "us"
    if re.fullmatch(r"\d{5}", s):  # bare ZIP
        return s, "us"
    if len(re.sub(r"[^A-Za-zÀ-ɏ一-鿿]", "", s)) < 3:  # nothing usable (or only a country)
        return None
    return s.title() if s.isupper() else s, cc


class Geocoder:
    def __init__(self, db):
        self.db = db
        self.queue: asyncio.Queue = asyncio.Queue()
        self.pending: set[str] = set()
        self._last = 0.0

    def init_table(self):
        with self.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS geocache (
                key TEXT PRIMARY KEY, lat REAL, lon REAL, name TEXT, ok INTEGER, created_at REAL)""")

    @staticmethod
    def key(q: str, cc: str) -> str:
        return f"{cc}|{q.lower()}"

    def lookup(self, keys: list[str]) -> dict[str, tuple]:
        if not keys:
            return {}
        out = {}
        with self.db() as c:
            for i in range(0, len(keys), 500):
                chunk = keys[i : i + 500]
                for r in c.execute(f"SELECT key, lat, lon, name, ok FROM geocache WHERE key IN ({','.join('?' * len(chunk))})", chunk):
                    out[r[0]] = (r[1], r[2], r[3], r[4])
        return out

    def enqueue(self, items: list[tuple[str, str]]):
        """items: (query, countrycode). Skips cached and already-queued places."""
        if not MAP_ENABLED:
            return 0
        keys = {self.key(q, cc): (q, cc) for q, cc in items}
        cached = self.lookup(list(keys))
        n = 0
        for k, qc in keys.items():
            if k in cached or k in self.pending:
                continue
            self.pending.add(k)
            self.queue.put_nowait((k, *qc))
            n += 1
        return n

    async def _fetch(self, q: str, cc: str):
        wait = 1.1 - (time.monotonic() - self._last)  # Nominatim policy: max 1 request/second
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.monotonic()
        params = {"q": q, "format": "jsonv2", "limit": 1}
        if cc:
            params["countrycodes"] = cc
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT}) as client:
            r = await client.get(f"{GEOCODER_URL}/search", params=params)
        r.raise_for_status()
        res = r.json()
        if not res and cc:  # retry without the country filter (e.g. odd codes)
            return await self._fetch(q, "")
        return res[0] if res else None

    async def worker(self):
        while True:
            k, q, cc = await self.queue.get()
            try:
                hit = await self._fetch(q, cc)
                with self.db() as c:
                    c.execute("INSERT OR REPLACE INTO geocache VALUES (?,?,?,?,?,?)",
                              (k, float(hit["lat"]) if hit else None, float(hit["lon"]) if hit else None,
                               (hit or {}).get("display_name", "")[:200], 1 if hit else 0, time.time()))
                log.debug("geocoded %r -> %s", q, (hit or {}).get("display_name", "no match"))
            except Exception as e:  # network trouble: forget it so it's retried later
                log.warning("geocoding %r failed: %s", q, e)
                await asyncio.sleep(5)
            finally:
                self.pending.discard(k)
