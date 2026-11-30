"""Gmail (IMAP) scanner: finds tracking numbers in shipping emails.

Read-only: mailbox is opened with readonly=True and messages are fetched with
BODY.PEEK[], so nothing is marked as read or modified.
"""
import email
import email.header
import email.utils
import html
import imaplib
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, unquote, urlparse

# ------------------------------------------------------------------ validators
def usps_ok(n: str) -> bool:
    """USPS IMpb mod-10 check digit (20–22 digit numbers starting 92–95)."""
    if not n.isdigit() or not 20 <= len(n) <= 22:
        return False
    body, chk = n[:-1], int(n[-1])
    s = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - s % 10) % 10 == chk


def s10_ok(n: str) -> bool:
    """UPU S10 international (e.g. RR123456789CN) check digit."""
    m = re.fullmatch(r"[A-Z]{2}(\d{8})(\d)[A-Z]{2}", n)
    if not m:
        return False
    s = sum(int(d) * w for d, w in zip(m.group(1), (8, 6, 4, 2, 3, 5, 9, 7)))
    c = 11 - s % 11
    c = 0 if c == 10 else 5 if c == 11 else c
    return c == int(m.group(2))


def ups_ok(n: str) -> bool:
    m = re.fullmatch(r"1Z([0-9A-Z]{15})(\d)", n)
    if not m:
        return False
    total = 0
    for i, ch in enumerate(m.group(1)):
        v = int(ch) if ch.isdigit() else (ord(ch) - 63) % 10
        total += v * (2 if i % 2 else 1)
    return (10 - total % 10) % 10 == int(m.group(2))


# ------------------------------------------------------------------ patterns
# (regex, confidence, validator)  — "high" numbers are auto-added, "low" go to review.
STRONG = [
    (r"\b1Z[0-9A-Z]{16}\b", None),                       # UPS
    (r"\b(?:420\d{5})?(9[2-5]\d{18,20})\b", usps_ok),      # USPS (optionally ZIP-routed)
    (r"\b[A-Z]{2}\d{9}[A-Z]{2}\b", s10_ok),                # International postal (China Post, Yanwen, etc.)
    (r"\bLP\d{14}\b", None),                               # AliExpress / Cainiao
    (r"\bYT\d{16}\b", None),                               # YunExpress
    (r"\bTBA\d{12}\b", None),                              # Amazon Logistics
    (r"\b1LS[A-Z0-9]{12,20}\b", None),                     # LaserShip / OnTrac
    (r"\bGM\d{16,20}\b", None),                            # DHL eCommerce
    (r"\bUUS[A-Z0-9]{13,20}\b", None),                     # Cainiao US
    (r"\bCNUS[A-Z0-9]{10,20}\b", None),                    # Cainiao US
]
# A number written right after a "tracking number" label.
LABELED = re.compile(
    r"(?:tracking|track(?:ing)?\s*(?:no\.?|number|num|#|id|code)|waybill|air\s*waybill|AWB|shipment\s*(?:no\.?|number|id))"
    r"\s*(?:number|no\.?|#|id|code)?\s*[:#]?\s*(?:is\s*)?[:#]?\s*([A-Z0-9][A-Z0-9\- ]{7,34}[A-Z0-9])",
    re.I,
)
NUMERIC_CTX = re.compile(r"\b(\d{10}|\d{12}|\d{15}|\d{20})\b")   # FedEx / DHL — only near "track"
TRACK_WORD = re.compile(r"track|waybill|shipment|fedex|dhl", re.I)
NEG_CTX = re.compile(r"order|invoice|phone|tel|call|account|member|confirmation|reference|receipt|zip|sku|item", re.I)

URL_PARAM = re.compile(
    r"^(?:track(?:ing)?(?:_?num(?:ber)?s?|_?id|_?no)?|tracknum(?:bers)?|trknbr|tlabels|nums?|inquirynumber\d?|awb|"
    r"tracking_numbers?|shipmentnumber|mailno(?:list)?|logisticsno|number|id|q|trackingid)$",
    re.I,
)
CARRIER_HOSTS = (
    "ups.com", "usps.com", "fedex.com", "dhl.", "17track", "aftership", "parcelsapp", "cainiao", "aliexpress",
    "ontrac", "lasership", "track.", "tracking.", "narvar", "route.com", "shipup", "parcel", "yunexpress",
    "4px", "yanwen", "canadapost", "royalmail", "amazon", "shipstation", "pirateship", "trackingmore",
)
STOP_WORDS = {"TRACKING", "NUMBER", "SHIPMENT", "AVAILABLE", "PROVIDED", "UNAVAILABLE"}


def _norm(s: str) -> str:
    return re.sub(r"[\s\-]", "", s).upper()


def _looks_like_tracking(n: str) -> bool:
    return 8 <= len(n) <= 35 and sum(c.isdigit() for c in n) >= 6 and n not in STOP_WORDS


def extract(text: str, urls: list[str]) -> dict[str, str]:
    """Return {number: 'high'|'low'}."""
    found: dict[str, str] = {}

    def put(n, conf):
        if found.get(n) != "high":
            found[n] = conf

    up = text.upper()
    for pat, check in STRONG:
        for m in re.finditer(pat, up):
            n = m.group(1) if m.groups() else m.group(0)
            if check is None or check(n):
                put(n, "high")
            elif TRACK_WORD.search(text[max(0, m.start() - 120): m.start()]):
                put(n, "low")

    for m in LABELED.finditer(text):
        n = _norm(m.group(1).split("  ")[0])
        n = re.split(r"[^A-Z0-9]", n)[0]
        if _looks_like_tracking(n):
            put(n, "high" if sum(c.isdigit() for c in n) >= 8 else "low")

    for m in NUMERIC_CTX.finditer(text):
        before = text[max(0, m.start() - 80): m.start()]
        if TRACK_WORD.search(before) and not NEG_CTX.search(before[-30:]):
            put(m.group(1), "low")

    for u in urls:
        try:
            p = urlparse(html.unescape(u))
        except ValueError:
            continue
        host = p.netloc.lower()
        known = any(h in host for h in CARRIER_HOSTS)
        cands = [v for k, v in parse_qsl(p.query) if URL_PARAM.match(k)]
        seg = re.search(r"/(?:track|tracking|trackings|package|parcel)s?/(?:[a-z\-]+/)?([A-Za-z0-9]{8,35})(?:[/?#]|$)", p.path, re.I)
        if seg:
            cands.append(seg.group(1))
        for v in cands:
            for part in re.split(r"[,\s;|]+", unquote(v)):
                n = _norm(part)
                if _looks_like_tracking(n) and re.fullmatch(r"[A-Z0-9]+", n):
                    put(n, "high" if known else "low")
    return found


# ------------------------------------------------------------------ email parsing
def _dec(s) -> str:
    if not s:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(s)))
    except Exception:
        return str(s)


def message_text(msg) -> tuple[str, list[str]]:
    texts, urls = [], []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html") or part.get_filename():
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            body = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            continue
        if ctype == "text/html":
            urls += re.findall(r'href\s*=\s*["\']([^"\']+)["\']', body, re.I)
            body = re.sub(r"(?is)<(script|style).*?</\1>", " ", body)
            body = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|td|li|h\d)>", "\n", body)
            body = html.unescape(re.sub(r"<[^>]+>", " ", body))
        urls += re.findall(r"https?://[^\s<>\"')\]]+", body)
        texts.append(body)
    text = re.sub(r"[ \t ​]+", " ", "\n".join(texts))
    return text, urls


SEARCH = ('{tracking shipped shipment "out for delivery" "on its way" "has shipped" dispatched '
          '"delivery update" "track your" "tracking number" waybill} -in:chats -in:spam -in:trash')


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


MAX_BYTES = 256 * 1024  # shipping details are near the top; skip big attachments


class _Conn:
    """IMAP connection that can reconnect and re-select the mailbox."""

    def __init__(self, host, user, password, log):
        self.host, self.user, self.password, self.log = host, user, password, log
        self.imap = None
        self.mailbox = "INBOX"
        self.uidv = "0"

    def open(self):
        self.close()
        self.imap = imaplib.IMAP4_SSL(self.host, 993, timeout=60)
        self.imap.login(self.user, self.password)
        mailbox = "INBOX"
        _typ, boxes = self.imap.list()
        for b in boxes or []:
            line = b.decode(errors="replace") if isinstance(b, bytes) else str(b)
            if "\\All" in line:
                mailbox = line.rsplit(' "/" ', 1)[-1].strip()
                break
        if not mailbox.startswith('"'):
            mailbox = _q(mailbox)
        typ, _ = self.imap.select(mailbox, readonly=True)
        if typ != "OK":
            mailbox = "INBOX"
            self.imap.select(mailbox, readonly=True)
        self.mailbox = mailbox
        uidv = (self.imap.response("UIDVALIDITY")[1] or [b"0"])[0]
        self.uidv = uidv.decode() if isinstance(uidv, bytes) else str(uidv)

    def close(self):
        if self.imap is not None:
            try:
                self.imap.logout()
            except Exception:
                pass
        self.imap = None


def _search(conn: _Conn, lookback_days: int, log) -> list[str]:
    query = f"newer_than:{lookback_days}d {SEARCH}"
    imap = conn.imap
    try:
        # Send the Gmail query as an IMAP literal: avoids quoting problems with nested "phrases".
        imap.literal = query.encode("utf-8")
        typ, data = imap.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
        if typ != "OK":
            raise imaplib.IMAP4.error(f"search returned {typ}")
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error as e:  # not Gmail, or Gmail refused the query: plain date search
        log.warning("Gmail search not accepted (%s); falling back to date-only search", e)
        since = (datetime.now() - timedelta(days=lookback_days)).strftime("%d-%b-%Y")
        typ, data = imap.uid("SEARCH", "SINCE", since)
    uids = (data[0] or b"").split() if data else []
    return [u.decode() for u in uids][::-1]  # newest first


def _parse(key: str, raw: bytes) -> dict:
    msg = email.message_from_bytes(raw)
    subject = _dec(msg.get("Subject"))
    name, addr = email.utils.parseaddr(_dec(msg.get("From")))
    if subject.startswith("📦"):  # our own notifications
        return {"key": key, "numbers": {}}
    text, urls = message_text(msg)
    return {
        "key": key, "subject": subject[:200], "sender": name or addr.split("@")[0], "from": addr,
        "date": msg.get("Date", ""), "numbers": extract(subject + "\n" + text, urls),
    }


def scan(host: str, user: str, password: str, lookback_days: int, seen: set[str], max_msgs: int = 150,
         log=None) -> dict:
    """Blocking. Returns {'messages': [...], 'checked', 'matched', 'skipped', 'error'?}.

    Keeps whatever was read before a failure, reconnects once per problem, and skips a message
    Gmail refuses twice — so one bad message or a dropped connection can't stall every future scan.
    """
    import logging
    log = log or logging.getLogger("parceldeck")
    conn = _Conn(host, user, password, log)
    out, skipped, step = [], 0, "connect"
    try:
        conn.open()
        step = "search"
        try:
            uids = _search(conn, lookback_days, log)
        except (imaplib.IMAP4.abort, OSError) as e:
            log.warning("Email scan: connection dropped during search (%s); reconnecting", e)
            conn.open()
            uids = _search(conn, lookback_days, log)
        todo = [u for u in uids if f"{conn.uidv}:{u}" not in seen][:max_msgs]
        log.info("Email scan: %d shipping-type email(s) in the last %d day(s), %d not read yet",
                 len(uids), lookback_days, len(todo))

        consecutive_fail = 0
        for uid in todo:
            step = f"fetch UID {uid}"
            key = f"{conn.uidv}:{uid}"
            raw = None
            for attempt in (1, 2):
                try:
                    _typ, msgdata = conn.imap.uid("FETCH", uid, f"(BODY.PEEK[]<0.{MAX_BYTES}>)")
                    raw = next((x[1] for x in msgdata or [] if isinstance(x, tuple)), b"")
                    break
                except (imaplib.IMAP4.abort, OSError) as e:
                    log.warning("Email scan: connection dropped on UID %s (attempt %d): %s", uid, attempt, e)
                    conn.open()
            if raw is None:  # refused twice: skip it so it can't block later scans
                skipped += 1
                consecutive_fail += 1
                out.append({"key": key, "numbers": {}})
                if consecutive_fail >= 3:
                    # The connection is dead, not one bad message: un-skip these so the next scan retries them.
                    del out[-consecutive_fail:]
                    skipped -= consecutive_fail
                    raise imaplib.IMAP4.abort("Gmail keeps dropping the connection")
                continue
            consecutive_fail = 0
            try:
                out.append(_parse(key, raw) if raw else {"key": key, "numbers": {}})
            except Exception as e:  # malformed message: skip, don't fail the scan
                log.warning("Email scan: could not parse UID %s: %s", uid, e)
                out.append({"key": key, "numbers": {}})
        return {"messages": out, "checked": len(out), "matched": len(uids), "skipped": skipped}
    except Exception as e:
        if not out:
            raise RuntimeError(f"{step}: {e}") from e
        log.warning("Email scan stopped at %s (%s); keeping %d email(s) read so far", step, e, len(out))
        return {"messages": out, "checked": len(out), "matched": len(out), "skipped": skipped,
                "error": f"partial scan, stopped at {step}: {e}"}
    finally:
        conn.close()
