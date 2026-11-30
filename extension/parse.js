// Parsers for Amazon order-history and package-tracking pages.
// Text-based on purpose: Amazon's CSS class names change often, the visible wording much less.

const TRACK_SEL = 'a[href*="ship-track"], a[href*="progress-tracker"]';
const ITEM_SEL = 'a[href*="/dp/"], a[href*="/gp/product/"]';
const ORDER_RE = /Order\s*#\s*:?\s*((?:\d{3}|D\d{2})-\d{7}-\d{7})/i;
const STATUS_RE = /(?:^|\n)\s*((?:Arriving|Now arriving|Out for delivery|Delivered|Shipped|Running late|Delayed|In transit|Not yet shipped|Preparing for shipment|Package was handed|Arrived)[^\n]{0,80})/i;
const ITEM_NOISE = /buy it again|view your item|write a (product )?review|return or replace|track package|get product support|leave seller feedback|share gift receipt|ask product question/i;

const BLOCK = new Set(["ADDRESS", "ARTICLE", "ASIDE", "BLOCKQUOTE", "BR", "DD", "DIV", "DL", "DT", "FIELDSET",
  "FIGCAPTION", "FIGURE", "FOOTER", "FORM", "H1", "H2", "H3", "H4", "H5", "H6", "HEADER", "HR", "LI", "MAIN",
  "NAV", "OL", "P", "PRE", "SECTION", "TABLE", "TR", "TD", "TH", "UL"]);

// innerText-like text with line breaks between blocks (works on DOMParser documents, which aren't rendered).
function docText(node) {
  const out = [];
  (function walk(n) {
    if (n.nodeType === 3) { out.push(n.nodeValue); return; }
    if (n.nodeType !== 1) return;
    const t = n.tagName;
    if (t === "SCRIPT" || t === "STYLE" || t === "NOSCRIPT" || t === "TEMPLATE") return;
    const block = BLOCK.has(t);
    if (block) out.push("\n");
    for (const c of n.childNodes) walk(c);
    if (block) out.push("\n");
  })(node);
  return out.join("").replace(/[ \t ]+/g, " ").replace(/ *\n[\s\n]*/g, "\n").trim();
}

function isSignIn(doc, url) {
  return /\/ap\/(signin|mfa|cvf)|\/ax\/claim/.test(url || "") ||
    !!doc.querySelector('form[name="signIn"], #ap_email, #ap_password, input[name="cvf_captcha_input"]');
}

function parseOrders(doc, base) {
  const shipments = [], seen = new Set();
  for (const a of doc.querySelectorAll(TRACK_SEL)) {
    let u;
    try { u = new URL(a.getAttribute("href"), base); } catch { continue; }
    // Shipment block: the largest ancestor that still contains only this tracking link.
    let block = a;
    while (block.parentElement && block.parentElement.querySelectorAll(TRACK_SEL).length === 1 &&
           !ORDER_RE.test(docText(block.parentElement))) block = block.parentElement;
    let card = block;
    while (card && !ORDER_RE.test(docText(card))) card = card.parentElement;
    const orderId = (card && (docText(card).match(ORDER_RE) || [])[1]) || u.searchParams.get("orderId") || "";
    const shipmentId = u.searchParams.get("shipmentId") || u.searchParams.get("packageId") || "";
    const pkg = u.searchParams.get("packageIndex") || "0";
    const key = `${orderId}|${shipmentId}|${pkg}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const scope = block.querySelector(ITEM_SEL) ? block : (card || block);
    const items = [...new Set([...scope.querySelectorAll(ITEM_SEL)]
      .map(x => docText(x).replace(/\n/g, " ").trim())
      .filter(t => t.length > 3 && !ITEM_NOISE.test(t)))];
    const text = docText(block);
    const status = ((text.match(STATUS_RE) || [])[1] || "").trim();
    const delivered = /^Delivered\b/i.test(status);
    shipments.push({ key, order_id: orderId, shipment_id: shipmentId, url: u.href, items, status, delivered });
  }
  return shipments;
}

function parseTracking(doc) {
  const t = docText(doc.body || doc);
  const tid = (t.match(/Tracking ID\s*:?\s*\n?\s*([A-Z0-9][A-Z0-9\-]{7,39})/i) || [])[1] || "";
  const carrier = ((t.match(/(?:Shipped with|Delivered by|Delivery by|Carrier)\s*:?\s*([^\n]{2,40})/i) || [])[1] || "").trim();
  const status = ((t.match(STATUS_RE) || [])[1] || "").trim();
  return { tracking_id: tid.replace(/-/g, "").toUpperCase(), carrier, status };
}

// ---------------------------------------------------------------- USPS (tools.usps.com TrackConfirmAction)
const USPS_DATE = /^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})(?:[,\s]+(?:at\s+)?\d{1,2}:\d{2}\s*[ap]\.?m\.?)?$/i;
const USPS_LOC = /^[A-Z][A-Z0-9 .'&\/-]*,?\s+[A-Z]{2}(?:\s+\d{5})?$|DISTRIBUTION CENTER|NETWORK|FACILITY|^[A-Z][A-Z .'-]+, [A-Z]{2}$/;
const USPS_NOISE = /^(see (all|less) tracking history|tracking history|product information|feedback|text & email updates|remove|copy|edit)$/i;

function parseUsps(doc, url) {
  const t = docText(doc.body || doc);
  let number = "";
  try { number = (new URL(url).searchParams.get("tLabels") || "").split(",")[0]; } catch {}
  number = (number || (t.match(/Tracking Number:?\s*\n?\s*([A-Z0-9]{10,34})/i) || [])[1] || "").replace(/\s/g, "").toUpperCase();

  const events = [], seen = new Set();
  const push = (description, location, time) => {
    description = (description || "").replace(/\s+/g, " ").trim();
    if (!description || USPS_NOISE.test(description) || description.length > 200) return;
    const k = description + "|" + time;
    if (seen.has(k)) return;
    seen.add(k);
    events.push({ description, location: (location || "").replace(/\s+/g, " ").trim(), time: (time || "").replace(/\s+/g, " ").trim() });
  };
  // 1) Structured scan steps.
  for (const st of doc.querySelectorAll(".tb-step")) {
    const q = sel => { const el = st.querySelector(sel); return el ? docText(el).replace(/\n/g, " ").trim() : ""; };
    push(q(".tb-status-detail") || docText(st).split("\n")[0], q(".tb-location"), q(".tb-date"));
  }
  // 2) Plain-text fallback: "<status>\n<CITY, ST ZIP>\n<Month D, YYYY, h:mm pm>".
  if (!events.length) {
    const lines = t.split("\n").map(x => x.trim()).filter(Boolean);
    lines.forEach((ln, i) => {
      if (ln.length > 45 || !USPS_DATE.test(ln)) return;
      const prev = lines[i - 1] || "", prev2 = lines[i - 2] || "";
      if (USPS_LOC.test(prev) && prev2 && !USPS_DATE.test(prev2)) push(prev2, prev, ln);
      else if (prev && !USPS_DATE.test(prev)) push(prev, "", ln);
    });
  }
  const head = doc.querySelector(".tb-status, .delivery_status h2, .banner-header, .current-step .tb-status-detail");
  const status = head ? docText(head).split("\n")[0].trim() : (events[0]?.description || "");
  const expected = ((t.match(/Expected Delivery (?:by|on)[\s\S]{0,80}?\d{4}/i) || [])[0] || "").replace(/\s+/g, " ");
  const notFound = !events.length && /not yet in system|Status Not Available|could not locate|no record of that item|tracking information.*not available/i.test(t);
  const looksLikeUsps = /usps|tracking number|track another package/i.test(t);
  return { number, status, expected, events, not_found: notFound, blocked: !events.length && !notFound && !looksLikeUsps };
}

function parseHtml(kind, html, url, base) {
  const doc = new DOMParser().parseFromString(html, "text/html");
  if (kind === "usps") return parseUsps(doc, url);
  if (isSignIn(doc, url)) return { signin: true };
  if (kind === "orders") return { signin: false, shipments: parseOrders(doc, base) };
  return { signin: false, ...parseTracking(doc) };
}

if (typeof module !== "undefined") module.exports = { docText, parseOrders, parseTracking, parseUsps, parseHtml };
