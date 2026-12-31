"""Conservative, evidence-first extraction for shopping email events.

The parser does not infer fulfillment from time and does not send email text
to an external model. Unknown values remain None.
"""
import base64
import html
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser


# Domain suffixes, not substring matches or sender display names. These are
# candidate merchant domains, not proof of authenticated sender identity.
MERCHANT_DOMAINS = {
    "Amazon": ("amazon.in", "amazon.com"),
    "Flipkart": ("flipkart.com",),
    "Myntra": ("myntra.com",),
    "Ajio": ("ajio.com",),
    "Nykaa": ("nykaa.com",),
    "Meesho": ("meesho.com", "meeshomails.com"),
    "Tira": ("tirabeauty.com",),
    "Savana": ("savana.com",),
}


def merchant_from_sender(header):
    address = parseaddr(header or "")[1].lower()
    domain = address.rpartition("@")[2]
    for merchant, domains in MERCHANT_DOMAINS.items():
        if any(domain == d or domain.endswith("." + d) for d in domains):
            return merchant
    return None


class _EmailHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "blockquote"):
            self.hidden += 1
        if self.hidden:
            return
        if tag in ("br", "p", "div", "tr", "li", "table", "h1", "h2", "h3"):
            self.parts.append("\n")
        if tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "blockquote"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ("p", "div", "tr", "li", "table"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def email_body(payload):
    """Traverse MIME trees; ignore attachments and forwarded message parts."""
    plain, rich = [], []

    def walk(part):
        mime = part.get("mimeType", "")
        if part.get("filename") or mime == "message/rfc822":
            return
        for header in part.get("headers") or []:
            if header.get("name", "").lower() == "content-disposition" and header.get("value", "").lower().startswith("attachment"):
                return
        data = (part.get("body") or {}).get("data")
        if data:
            try:
                decoded = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
            except (ValueError, TypeError):
                decoded = ""
            if mime == "text/plain":
                plain.append(decoded)
            elif mime == "text/html":
                parser = _EmailHTML()
                parser.feed(decoded)
                rich.append("".join(parser.parts))
        for child in part.get("parts") or []:
            walk(child)

    if isinstance(payload, dict):
        walk(payload)
    result = "\n".join(plain if any(s.strip() for s in plain) else rich)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(result)).strip()


def current_text(text):
    """Exclude common quoted-message boundaries and policy/footer sections."""
    lines = []
    for line in (text or "").splitlines():
        if re.match(r"^\s*(?:-{2,}\s*(?:original|forwarded) message|On .+ wrote:|From:\s|Return policy\b|Terms and conditions\b|Unsubscribe\b|Privacy policy\b)", line, re.I):
            break
        if not line.lstrip().startswith(">"):
            lines.append(line)
    return "\n".join(lines)


def gmail_date(internal_ms=None, header=None):
    if internal_ms is not None:
        try:
            return datetime.fromtimestamp(int(internal_ms) / 1000, tz=timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    if header:
        try:
            dt = parsedate_to_datetime(header)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, IndexError):
            pass
    return None


# A monetary value must be tied to a semantic label, not just currency.
_AMOUNT = r"(?:₹\s*|Rs\.?\s*|INR\s*)?([0-9]+(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)(?![\d,.])"
_MONEY_LABELS = {
    "price": r"item\s+price|product\s+price|unit\s+price|selling\s+price|price",
    "order_total": r"grand\s+total|order\s+total|total\s+amount|amount\s+paid|amount\s+payable|total\s+paid|paid|total",
    "shipping_charge": r"shipping\s+(?:charge|fee|cost)s?|delivery\s+(?:charge|fee|cost)s?|shipping",
    "discount": r"discount|coupon\s+discount",
    "refund_amount": r"refund\s+amount|amount\s+refunded",
}


def money_fields(text):
    out = {}
    for field, labels in _MONEY_LABELS.items():
        # Do not match "price" inside MRP/list/original/discounted-price labels.
        pattern = rf"(?im)(?:^|[;|\n])\s*(?:{labels})\s*(?:[:=|]\s*|\s+){_AMOUNT}"
        matches = list(re.finditer(pattern, text or ""))
        values = {float(m.group(1).replace(",", "")) for m in matches}
        values = {v for v in values if 0 <= v < 1000000}
        if len(values) == 1:
            out[field] = values.pop()
    return out


def confirmed_price(text):
    """Only an explicitly labeled item price; order totals are separate."""
    return money_fields(text).get("price")


ORDER_ID = re.compile(r"\border\s*(?:id|number|no\.?|#)\s*[:#|]?\s*([A-Z0-9][A-Z0-9_-]{4,})\b", re.I)
ITEM_ID = re.compile(r"\b(?:order\s+item\s+id|line\s+item\s+id|item\s+id)\s*[:#|]?\s*([A-Z0-9][A-Z0-9_-]{3,})\b", re.I)


def confirmed_order_id(text):
    candidates = {m.group(1).upper().strip("-_") for m in ORDER_ID.finditer(text or "")}
    candidates = {v for v in candidates if any(c.isdigit() for c in v)}
    return next(iter(candidates)) if len(candidates) == 1 else None


# Specific affirmative event phrases. Pending returns/refunds are not completed.
_EVENT_PATTERNS = (
    ("refund_completed", None, r"\b(?:refund (?:has been |was )?(?:processed|completed|credited|issued)|amount (?:has been )?refunded)\b"),
    ("refund_initiated", None, r"\brefund (?:has been |was )?(?:initiated|requested|pending|approved)\b"),
    ("return_requested", None, r"\breturn (?:has been |was )?(?:initiated|requested|approved|scheduled)\b"),
    ("exchange_requested", None, r"\bexchange (?:has been |was )?(?:initiated|requested|approved|scheduled)\b"),
    ("cancelled", "Cancelled", r"\b(?:order|item|shipment)\s+(?:has been |was |is )?cancell?ed\b|^\s*cancell?ed\s*[:!-]"),
    ("returned", "Returned", r"\b(?:item|order|product)\s+(?:has been |was |is )?returned\b|\breturn (?:completed|received)\b"),
    ("exchanged", "Exchanged", r"\b(?:item|order|product)\s+(?:has been |was |is )?exchanged\b|\bexchange completed\b"),
    ("delivered", "Delivered", r"\b(?:has been|was|successfully|is)\s+delivered\b|\b(?:order|item|shipment|package)\s+delivered\b|^\s*delivered\s*[:!-]|\bdelivery\s+completed\b"),
    ("out_for_delivery", "Out for Delivery", r"\bout for delivery\b"),
    ("shipped", "Shipped", r"\b(?:has been|was|is|has)\s+(?:shipped|dispatched)\b|\b(?:order|item|shipment|package)\s+(?:shipped|dispatched)\b|\b(?:in transit|on its way)\b|^\s*shipped\s*[:!-]"),
    ("ordered", "Ordered", r"\border\s+(?:(?:has been|is|was)\s+)?(?:placed|confirmed|confirmation)\b|\border\s*#\s*[A-Z0-9_-]+\s+(?:is\s+)?confirmed\b|\bthank you for your order\b|\b(?:we have|we've) received your order\b"),
)
_NEGATED = re.compile(r"\b(?:not|never|cannot|can't|unable to|failed to|will be|may be|can be|if|once|when|yet|scheduled to|expected to|to be)\b", re.I)


def confirmed_event(subject, body=""):
    for source in (subject or "", current_text(body)):
        found = {}
        for line in source.splitlines():
            for sentence in re.split(r"[.!?;]+\s*", line):
                if _NEGATED.search(sentence):
                    continue
                for event, status, pattern in _EVENT_PATTERNS:
                    if re.search(pattern, sentence, re.I):
                        found[event] = (event, status, sentence.strip())
        if len(found) == 1:
            return next(iter(found.values()))
        if len(found) > 1:
            # Contradictory events require explicit item-level evidence.
            return None, None, None
    return None, None, None


def confirmed_status(subject, body=""):
    return confirmed_event(subject, body)[1]


def explicit_date(body, label):
    # Do not infer missing years or use notification time as delivery time.
    match = re.search(rf"(?im)\b(?:{label})\s*[:|]?\s*(\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}\s+[A-Za-z]{{3,9}}\s+\d{{4}})\b", body or "")
    if match:
        for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y"):
            try:
                return datetime.strptime(match.group(1), fmt).date().isoformat()
            except ValueError:
                pass
    return None


_SECTION = re.compile(r"^\s*(?:items ordered|products ordered|ordered items|order items)\s*[:|]\s*$", re.I)
_PRODUCT = re.compile(r"^\s*(?:product|item|product name|item name|article|style)\s*[:|]\s*(.+)$", re.I)
_STOP = re.compile(r"^(?:subtotal|grand total|order total|total|shipping|delivery|order id|tax|payment|amount|discount|refund|thank you|track order|view order|need help|return policy|contact us|customer support|shop now|you may also like|recommended|manage your order|view details|order details)\b", re.I)
_META = re.compile(r"^(?:price|item price|product price|unit price|selling price|qty|quantity|item id|line item id|order item id|size|color|colour|sku|mrp)\s*[:|]", re.I)


def extract_items(body):
    """Parse explicitly named item rows; no free-text first-line fallback."""
    records = []
    active = False
    current = None
    table_columns = None
    for raw in (body or "").splitlines():
        line = raw.strip(" \t|-*•")
        if not line:
            continue
        if raw.lstrip().startswith("|"):
            cells = [cell.strip() for cell in raw.strip(" |").split("|")]
            if _STOP.match(cells[0]):
                table_columns = None
            elif len(cells) > 1:
                headers = [cell.lower().strip(":") for cell in cells]
                product_headers = {"product", "item", "product name", "item name", "description"}
                if headers[0] in product_headers and any(h in ("price", "item price", "product price", "unit price", "qty", "quantity", "item id") for h in headers[1:]):
                    table_columns = headers
                    continue
                if table_columns and len(cells) == len(table_columns) and re.search(r"[A-Za-z]", cells[0]):
                    details = [f"Product: {cells[0]}"]
                    for label, value in zip(table_columns[1:], cells[1:]):
                        if label in ("price", "item price", "product price", "unit price", "qty", "quantity", "item id"):
                            details.append(f"{label}: {value}")
                    current = {"product_name": cells[0], "text": "\n".join(details)}
                    records.append(current)
                    continue
                table_columns = None
        if _SECTION.match(line):
            active = True
            continue
        labeled = _PRODUCT.match(line)
        if _STOP.match(line):
            active = False
            current = None
            continue
        if _META.match(line) and not labeled:
            if current:
                current["text"] += "\n" + line
            continue
        if not (active or labeled):
            continue
        name = labeled.group(1) if labeled else line
        # Preserve variants; only remove explicit metadata from the name.
        name = re.split(r"\s*\|\s*|\s+(?:qty|quantity|item price|price)\s*[:=]", name, maxsplit=1, flags=re.I)[0].strip()
        name = re.sub(r"\s+(?:qty|quantity)\s*:?\s*\d+\s*$", "", name, flags=re.I).strip()
        if name.lower() in ("product", "item", "product name", "item name", "name", "price", "quantity", "qty", "description"):
            continue
        if len(name) < 3 or not re.search(r"[A-Za-z]", name) or len(name) > 250:
            continue
        current = {"product_name": name, "text": line}
        records.append(current)
    for record in records:
        text = record.pop("text")
        record["price"] = confirmed_price(text)
        qty = re.search(r"\b(?:qty|quantity)\s*[:=]?\s*(\d+)\b", text, re.I)
        record["quantity"] = int(qty.group(1)) if qty and int(qty.group(1)) > 0 else None
        item_id = ITEM_ID.search(text)
        record["item_id"] = item_id.group(1).upper() if item_id else None
    return records


def explicit_products(body):
    return [item["product_name"] for item in extract_items(body)]


def parse_order_message(message_id, subject, sender, email_date, body):
    """Return zero or more evidence-backed records for one merchant message."""
    merchant = merchant_from_sender(sender)
    if not merchant:
        return []
    body = current_text(body)
    if re.match(r"(?i)^\s*(?:re|fw|fwd):", subject or ""):
        return []
    event, status, evidence = confirmed_event(subject, body)
    identity_text = (subject or "") + "\n" + body
    order_id = confirmed_order_id(identity_text)
    if not order_id and ORDER_ID.search(identity_text):
        return []
    # Require a confirmed transaction event and order reference, or explicit
    # item details for confirmations lacking a visible order reference.
    items = extract_items(body)
    if not confirmed_event(subject)[0] and re.search(r"\b(?:sale|shop now|ends tonight|exclusive offer|% off|save big)\b", subject or "", re.I):
        return []
    if not event or (not order_id and (event != "ordered" or not items)):
        return []
    amounts = money_fields(body)
    base = {
        "message_id": message_id, "email_subject": subject, "email_from": sender,
        "email_date": email_date, "platform": merchant, "order_id": order_id,
        "status": status, "event_type": event, "status_evidence": evidence,
        "order_date": explicit_date(body, r"order date|ordered on|placed on"),
        "expected_delivery": explicit_date(body, r"expected delivery|estimated delivery|delivery by|arriving by"),
        "actual_delivery": explicit_date(body, r"delivered on|delivered date") if status == "Delivered" else None,
        **{k: v for k, v in amounts.items() if k != "price"},
    }
    if event != "ordered" and len(items) > 1:
        # A shipment/return email may repeat the full original order list.
        # A message-level event does not prove every listed item changed.
        items = []
    if not items:
        # Some notification subjects identify the item clearly.
        match = re.search(r"\border of\s+(.+?)(?:\s+(?:has been|has|was|is)\s+|$)", subject or "", re.I)
        if not match:
            match = re.match(r"^\s*(?:shipped|delivered)\s*:\s*(.+)$", subject or "", re.I)
        if match and len(match.group(1)) <= 250 and not ORDER_ID.search(match.group(1)) and re.search(r"[A-Za-z]", match.group(1)):
            items = [{"product_name": match.group(1).strip(), "price": amounts.get("price"), "quantity": None, "item_id": None}]
    if not items:
        return [{**base, "product_name": None, "price": None, "quantity": None, "item_id": None, "line_index": 0}]
    return [{**base, **item, "line_index": i} for i, item in enumerate(items)]


def message_timestamp(value):
    if not value:
        return 0
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        try:
            dt = parsedate_to_datetime(value)
        except (ValueError, TypeError, IndexError):
            return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _product_key(item):
    return re.sub(r"\s+", " ", (item.product_name or "").strip()).casefold()


def order_key(item):
    platform = (item.platform or "unknown").strip().casefold()
    if item.order_id:
        return ("order", platform, item.order_id.strip().upper(), getattr(item, "item_id", None) or _product_key(item))
    return ("message", item.message_id, getattr(item, "line_index", 0), _product_key(item))


def merge_by_evidence(items):
    """Reconcile exact stable identities; never guess which shipment/item changed."""
    by_order = defaultdict(list)
    standalone = {}
    seen = set()
    for item in items:
        identity = (item.message_id, getattr(item, "line_index", 0), _product_key(item), getattr(item, "item_id", None))
        if identity in seen:
            continue
        seen.add(identity)
        if item.order_id:
            by_order[order_key(item)[:3]].append(item)
        else:
            standalone[order_key(item)] = item
    merged = list(standalone.values())
    for group in by_order.values():
        group.sort(key=lambda x: message_timestamp(x.email_date))
        # Same name may be two different items in one confirmation.
        counts = Counter((x.message_id, _product_key(x)) for x in group if x.product_name and not getattr(x, "item_id", None))
        ambiguous = {name for (_, name), count in counts.items() if count > 1}
        ids_by_name = defaultdict(set)
        for item in group:
            if item.product_name and getattr(item, "item_id", None):
                ids_by_name[_product_key(item)].add(item.item_id)
        named = {}
        unresolved = []
        for item in group:
            name = _product_key(item)
            explicit_id = getattr(item, "item_id", None)
            matches = ids_by_name.get(name, set())
            key = ("id", explicit_id) if explicit_id else (("id", next(iter(matches))) if len(matches) == 1 and name not in ambiguous else ("name", name))
            if not explicit_id and not name:
                unresolved.append(item)
                continue
            if not explicit_id and (name in ambiguous or len(matches) > 1):
                key = (key, item.message_id, getattr(item, "line_index", 0))
            previous = named.get(key)
            if previous is not None:
                _merge_fields(previous, item)
            named[key] = item
        # A message with no item identity is not evidence for every item.
        # Keep it as a separate order-level record rather than guess.
        merged.extend(named.values())
        if unresolved:
            if named:
                events = [
                    {"message_id": x.message_id, "email_date": x.email_date,
                     "status": x.status, "event_type": getattr(x, "event_type", None),
                     "evidence": getattr(x, "status_evidence", None)}
                    for x in unresolved
                ]
                for item in named.values():
                    if hasattr(item, "unassigned_events"):
                        item.unassigned_events = events
                    # Only carry order-level amounts/dates, not shipment fields.
                    for field in ("order_total", "shipping_charge", "discount", "refund_amount", "order_date"):
                        values = {getattr(x, field, None) for x in unresolved} - {None}
                        if hasattr(item, field) and getattr(item, field, None) is None and len(values) == 1:
                            setattr(item, field, next(iter(values)))
            else:
                # No identifiable product: retain each explicit event in a
                # single order summary, separately from the last known status.
                record = unresolved[0]
                events = [
                    {"message_id": x.message_id, "email_date": x.email_date,
                     "status": x.status, "event_type": getattr(x, "event_type", None),
                     "evidence": getattr(x, "status_evidence", None)}
                    for x in unresolved
                ]
                for item in unresolved[1:]:
                    _merge_fields(record, item)
                    record = item
                if hasattr(record, "unassigned_events"):
                    record.unassigned_events = events
                merged.append(record)
    return merged


def _merge_fields(previous, item):
    for field in ("product_name", "item_id", "price", "order_date", "expected_delivery", "quantity", "order_total", "shipping_charge", "discount", "refund_amount", "actual_delivery"):
        if getattr(item, field, None) is None and hasattr(item, field):
            setattr(item, field, getattr(previous, field, None))
    ranks = {"Ordered": 1, "Shipped": 2, "Out for Delivery": 3, "Delivered": 4}
    old, new = previous.status, item.status
    if not new or (old in ranks and new in ranks and ranks[new] < ranks[old]) or (old in ("Cancelled", "Returned", "Exchanged") and new in ranks):
        item.status = old
        if hasattr(item, "status_evidence"):
            item.status_evidence = getattr(previous, "status_evidence", None)
