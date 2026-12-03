#!/usr/bin/env python3
"""Groundwork billing: hours go onto a draft Zoho invoice per client per month,
and month-end sends those invoices. Zoho Invoice is the system of record; this
repository is public, so no client or bank data is stored here.

Run `python3 billing/billing.py --help`, or see billing/README.md.
"""

from __future__ import annotations

import argparse
import calendar
import dataclasses
import datetime as dt
import email.utils
import json
import os
import pathlib
import re
import sys
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import invoice_pdf  # noqa: E402
from zoho import ConfigError, Zoho, ZohoError, clean  # noqa: E402

OUT_DIR = pathlib.Path(__file__).resolve().parent / "out"
PROFILE_OPEN = "[groundwork-billing]"
PROFILE_CLOSE = "[/groundwork-billing]"
PAYMENT_MODES = ("bank-transfer", "online")
HOURS_UNIT = "hrs"
LABEL_RE = re.compile(r"^([A-Z][a-z]{2}) (\d{1,2})(?:–(\d{1,2}))?, (\d{4})$")
INVOICE_NUMBER_RE = re.compile(r"^[A-Za-z0-9]{2,8}\d{4}(?:-\d+)?$")
MONTHS = {name: number for number, name in enumerate(calendar.month_abbr) if name}


class BillingError(RuntimeError):
    pass


# -- small helpers -----------------------------------------------------------


def today() -> dt.date:
    return dt.datetime.now(ZoneInfo(os.environ.get("GW_TIMEZONE", "America/Chicago"))).date()


def parse_date(text: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise BillingError(f"'{text}' is not a date. Use YYYY-MM-DD.")


def parse_month(text: str) -> dt.date:
    try:
        year, month = text.split("-")
        return dt.date(int(year), int(month), 1)
    except ValueError:
        raise BillingError(f"'{text}' is not a month. Use YYYY-MM.")


def month_end(month: dt.date) -> dt.date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def default_month() -> dt.date:
    """The month being closed: the previous month until the 20th, then the current one."""
    now = today()
    first = now.replace(day=1)
    return first if now.day > 20 else (first - dt.timedelta(days=1)).replace(day=1)


def parse_decimal(value, what: str) -> Decimal:
    try:
        number = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        raise BillingError(f"'{value}' is not a valid {what}.")
    if not number.is_finite():
        raise BillingError(f"'{value}' is not a valid {what}.")
    return number


def date_label(start: dt.date, end: dt.date | None = None) -> str:
    if end and end != start:
        return f"{start:%b} {start.day}–{end.day}, {start.year}"
    return f"{start:%b} {start.day}, {start.year}"


def parse_label(name: str):
    match = LABEL_RE.match((name or "").strip())
    if not match or match.group(1) not in MONTHS:
        return None
    month, first, last, year = match.groups()
    try:
        start = dt.date(int(year), MONTHS[month], int(first))
        end = start.replace(day=int(last)) if last else start
    except ValueError:
        return None
    return start, end


def fmt_table(rows, aligns):
    widths = [max(len(str(row[i])) for row in rows) for i in range(len(aligns))]
    lines = []
    for row in rows:
        cells = [
            str(cell).rjust(widths[i]) if aligns[i] == "r" else str(cell).ljust(widths[i])
            for i, cell in enumerate(row)
        ]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


# -- client profile, stored in the Zoho contact's internal remarks -----------


def parse_profile(notes: str) -> dict:
    notes = notes or ""
    start = notes.find(PROFILE_OPEN)
    if start < 0:
        return {}
    end = notes.find(PROFILE_CLOSE, start)
    block = notes[start + len(PROFILE_OPEN) : end if end >= 0 else None]
    profile = {}
    for line in block.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() and value.strip():
            profile[key.strip().lower()] = value.strip()
    return profile


def write_profile(notes: str, profile: dict) -> str:
    notes = notes or ""
    start = notes.find(PROFILE_OPEN)
    if start >= 0:
        end = notes.find(PROFILE_CLOSE, start)
        tail = notes[end + len(PROFILE_CLOSE) :] if end >= 0 else ""
        notes = (notes[:start].rstrip() + "\n" + tail.lstrip()).strip()
    body = "\n".join(f"{key}: {value}" for key, value in profile.items() if value not in (None, ""))
    block = f"{PROFILE_OPEN}\n{body}\n{PROFILE_CLOSE}"
    return f"{notes.strip()}\n\n{block}" if notes.strip() else block


@dataclasses.dataclass
class Client:
    id: str
    name: str
    profile: dict
    terms: int
    terms_label: str
    persons: list
    raw: dict

    @property
    def code(self) -> str:
        return self.profile.get("code", "")

    @property
    def payment(self) -> str:
        return self.profile.get("payment", "bank-transfer")

    @property
    def rate(self) -> Decimal:
        if not self.profile.get("rate"):
            raise BillingError(
                f"{self.name} has no hourly rate. Run: billing.py client-set \"{self.name}\" --rate <rate>"
            )
        return parse_decimal(self.profile["rate"], "rate")

    def require_code(self) -> str:
        if not self.code:
            raise BillingError(
                f"{self.name} has no billing code. Run: billing.py client-set \"{self.name}\" --code <CODE>"
            )
        return self.code

    def emails(self) -> list:
        return [person["email"] for person in self.persons if person.get("email")]


def pays(mode: str) -> str:
    return "pays online" if mode == "online" else "pays by bank transfer"


def client_from_contact(contact: dict) -> Client:
    contact = clean(contact)
    terms = contact.get("payment_terms")
    terms = int(terms) if str(terms or "").lstrip("-").isdigit() else 0
    return Client(
        id=str(contact["contact_id"]),
        name=contact.get("contact_name") or contact.get("company_name") or "",
        profile=parse_profile(contact.get("notes", "")),
        terms=terms,
        terms_label=contact.get("payment_terms_label")
        or (f"Net {terms}" if terms > 0 else "Due on receipt"),
        persons=[
            {
                "id": str(person.get("contact_person_id", "")),
                "name": " ".join(
                    part for part in (person.get("first_name"), person.get("last_name")) if part
                ),
                "first_name": person.get("first_name") or "",
                "email": person.get("email") or "",
                "primary": bool(person.get("is_primary_contact")),
            }
            for person in contact.get("contact_persons", [])
        ],
        raw=contact,
    )


def load_client(z: Zoho, contact_id) -> Client:
    return client_from_contact(z.request("GET", f"/contacts/{contact_id}")["contact"])


def list_contacts(z: Zoho) -> list:
    rows = [clean(row) for row in z.list_all("/contacts", "contacts")]
    return [
        row
        for row in rows
        if row.get("status", "active") == "active" and row.get("contact_type", "customer") == "customer"
    ]


def list_clients(z: Zoho) -> list:
    return [load_client(z, row["contact_id"]) for row in list_contacts(z)]


def resolve_client(z: Zoho, query: str) -> Client:
    wanted = query.strip().lower()
    if not wanted:
        raise BillingError("Name a client.")
    rows = list_contacts(z)
    names = [(row, (row.get("contact_name") or "").lower()) for row in rows]
    for test in (str.__eq__, str.startswith, str.__contains__):
        hits = [row for row, name in names if test(name, wanted)]
        if len(hits) == 1:
            return load_client(z, hits[0]["contact_id"])
        if len(hits) > 1:
            listing = ", ".join(row["contact_name"] for row in hits)
            raise BillingError(f"'{query}' matches more than one client: {listing}. Be more specific.")
    by_code = [client for client in (load_client(z, row["contact_id"]) for row in rows) if client.code.lower() == wanted]
    if len(by_code) == 1:
        return by_code[0]
    known = ", ".join(row["contact_name"] for row in rows) or "none yet"
    raise BillingError(f"No client matches '{query}'. Clients in Zoho: {known}.")


# -- invoices ----------------------------------------------------------------


def invoice_number(client: Client, month: dt.date, sequence: int = 1) -> str:
    base = f"{client.require_code()}{month:%y%m}"
    return base if sequence == 1 else f"{base}-{sequence}"


def find_invoice(z: Zoho, number: str):
    # Zoho matches the invoice number exactly, while the numbers this tool
    # creates are uppercase, so a lowercase query gets one more try.
    for candidate in dict.fromkeys((number, number.upper())):
        rows = z.list_all("/invoices", "invoices", {"invoice_number": candidate})
        hits = [row for row in rows if str(row.get("invoice_number", "")).lower() == number.lower()]
        if hits:
            return clean(z.request("GET", f"/invoices/{hits[0]['invoice_id']}")["invoice"])
    return None


def is_hours_line(line: dict) -> bool:
    return (line.get("unit") or "").lower() == HOURS_UNIT or parse_label(line.get("name", "")) is not None


def sorted_lines(lines: list) -> list:
    def key(indexed):
        index, line = indexed
        parsed = parse_label(line.get("name", ""))
        return (0, parsed[0], index) if parsed else (1, dt.date.max, index)

    return [line for _, line in sorted(enumerate(lines), key=key)]


def total_hours(lines: list) -> Decimal:
    return sum((Decimal(str(line["quantity"])) for line in lines if is_hours_line(line)), Decimal(0))


def line_amount(line: dict) -> Decimal:
    if line.get("item_total") not in (None, ""):
        return Decimal(str(line["item_total"]))
    return Decimal(str(line["quantity"])) * Decimal(str(line["rate"]))


KEEP_LINE_FIELDS = (
    "line_item_id", "item_id", "name", "description", "rate", "quantity", "unit",
    "discount", "tax_id", "project_id", "time_entry_ids", "expense_id",
)


def line_payload(line: dict, order: int) -> dict:
    payload = {key: line[key] for key in KEEP_LINE_FIELDS if line.get(key) not in (None, "", [])}
    payload["item_order"] = order
    return payload


def fmt_hours(value) -> str:
    return invoice_pdf.hours(value)


def invoice_notes(client: Client, month: dt.date, hours_total: Decimal) -> str:
    period = f"Billing period: {month:%B %Y}. Total hours: {fmt_hours(hours_total)}."
    service = client.profile.get("service")
    return f"{service}\n{period}" if service else period


def remit_to() -> str:
    return os.environ.get("GW_REMIT_TO", "").replace("\\n", "\n").strip()


def ensure_item(z: Zoho) -> str:
    name = os.environ.get("ZOHO_ITEM_NAME", "Consulting services")
    for item in z.list_all("/items", "items", {"name": name}):
        if str(item.get("name", "")).lower() == name.lower():
            return str(item["item_id"])
    created = z.request("POST", "/items", body={"name": name, "rate": 0, "product_type": "service"})
    return str(created["item"]["item_id"])


@dataclasses.dataclass
class Entry:
    start: dt.date
    end: dt.date
    hours: Decimal
    description: str
    rate: Decimal | None = None

    @property
    def month(self) -> dt.date:
        return self.start.replace(day=1)


def make_entry(date, hours, description, end=None, rate=None) -> Entry:
    start = parse_date(date) if isinstance(date, str) else date
    finish = (parse_date(end) if isinstance(end, str) else end) or start
    if finish < start:
        raise BillingError(f"End date {finish} is before {start}.")
    if (finish.year, finish.month) != (start.year, start.month):
        raise BillingError(f"{start} to {finish} crosses a month. Log each month separately.")
    if finish > today():
        raise BillingError(f"{finish} is in the future. Check the year.")
    amount = parse_decimal(hours, "number of hours")
    days = (finish - start).days + 1
    if amount <= 0 or amount > 24 * days:
        raise BillingError(f"{amount} hours is not possible for {date_label(start, finish)}.")
    text = " ".join(str(description or "").split())
    if not text:
        raise BillingError("Each entry needs a description of the work.")
    if len(text) > 2000:
        raise BillingError("Zoho limits a line description to 2,000 characters.")
    return Entry(start, finish, amount, text, parse_decimal(rate, "rate") if rate not in (None, "") else None)


def open_invoice(z: Zoho, client: Client, month: dt.date, supplemental: bool):
    """Return (invoice or None, number) for the draft that new work for this month goes on."""
    sequence = 1
    while True:
        number = invoice_number(client, month, sequence)
        invoice = find_invoice(z, number)
        if invoice is None or invoice.get("status") == "draft":
            return invoice, number
        if not supplemental:
            raise BillingError(
                f"Invoice {number} for {client.name} ({month:%B %Y}) is already {invoice.get('status')}. "
                "Pass --supplemental to put this work on a follow-up invoice for the same month."
            )
        sequence += 1


def save_invoice(z: Zoho, client: Client, month: dt.date, invoice, number: str, lines: list) -> dict:
    lines = sorted_lines(lines)
    payload = {
        "customer_id": client.id,
        "line_items": [line_payload(line, order) for order, line in enumerate(lines, start=1)],
        "notes": invoice_notes(client, month, total_hours(lines)),
    }
    if invoice is not None:
        if not lines:
            z.request("DELETE", f"/invoices/{invoice['invoice_id']}")
            return {}
        result = z.request("PUT", f"/invoices/{invoice['invoice_id']}", body=payload)
        return clean(result["invoice"])
    payload.update(
        invoice_number=number,
        date=month_end(month).isoformat(),
        payment_terms=client.terms,
        payment_terms_label=client.terms_label,
    )
    person_ids = [person["id"] for person in client.persons if person["id"] and person["email"]]
    if person_ids:
        payload["contact_persons"] = person_ids
    if remit_to():
        payload["terms"] = remit_to()
    gateway = os.environ.get("ZOHO_PAYMENT_GATEWAY", "").strip()
    if client.payment == "online" and gateway:
        payload["payment_options"] = {"payment_gateways": [{"configured": True, "gateway_name": gateway}]}
    result = z.request("POST", "/invoices", params={"ignore_auto_number_generation": True}, body=payload)
    return clean(result["invoice"])


def add_entries(z: Zoho, client: Client, month: dt.date, entries: list, supplemental=False):
    invoice, number = open_invoice(z, client, month, supplemental)
    lines = list(invoice["line_items"]) if invoice else []
    seen = {(line.get("name"), line.get("description")) for line in lines}
    item_id = None
    added, skipped = [], []
    for entry in entries:
        label = date_label(entry.start, entry.end)
        if (label, entry.description) in seen:
            skipped.append(entry)
            continue
        item_id = item_id or ensure_item(z)
        lines.append(
            {
                "item_id": item_id,
                "name": label,
                "description": entry.description,
                "quantity": float(entry.hours),
                "rate": float(entry.rate if entry.rate is not None else client.rate),
                "unit": HOURS_UNIT,
            }
        )
        seen.add((label, entry.description))
        added.append(entry)
    if added:
        invoice = save_invoice(z, client, month, invoice, number, lines)
    return invoice, added, skipped


def invoice_month(invoice: dict) -> dt.date:
    return dt.date.fromisoformat(invoice["date"]).replace(day=1)


def describe_invoice(invoice: dict) -> str:
    lines = sorted_lines(invoice.get("line_items", []))
    month = invoice_month(invoice)
    head = (
        f"{invoice['invoice_number']} · {invoice.get('customer_name', '')} · {month:%B %Y} · "
        f"{str(invoice.get('status', '')).upper()}"
    )
    rows = [("#", "Date", "Hours", "Rate", "Amount", "Work completed")]
    for index, line in enumerate(lines, start=1):
        rows.append(
            (
                index,
                line.get("name", ""),
                fmt_hours(line["quantity"]),
                invoice_pdf.money(line["rate"]),
                invoice_pdf.money(line_amount(line)),
                line.get("description", ""),
            )
        )
    total = sum((line_amount(line) for line in lines), Decimal(0))
    rows.append(("", "Total", fmt_hours(total_hours(lines)), "", invoice_pdf.money(invoice.get("total", total)), ""))
    out = [head, fmt_table(rows, "rlrrrl")]
    if invoice.get("status") not in ("draft", None) and invoice.get("balance") not in (None, ""):
        out.append(f"Balance due: {invoice_pdf.money(invoice['balance'])} (due {invoice.get('due_date', 'n/a')})")
    return "\n".join(out)


# -- branded PDF and email ---------------------------------------------------


def address_lines(address: dict) -> list:
    address = clean(address or {})
    lines = []
    if address.get("attention"):
        lines.append(f"Attn: {address['attention']}")
    for key in ("address", "street_address1", "street2", "street_address2"):
        if address.get(key):
            lines.append(str(address[key]))
    locality = ", ".join(part for part in (address.get("city"), address.get("state")) if part)
    locality = " ".join(part for part in (locality, str(address.get("zip") or "")) if part)
    if locality:
        lines.append(locality)
    country = str(address.get("country") or "")
    if country and country.replace(".", "").upper() not in ("USA", "US", "UNITED STATES"):
        lines.append(country)
    return lines


def get_org(z: Zoho) -> dict:
    return clean(z.request("GET", f"/organizations/{z.organization_id()}")["organization"])


def build_doc(invoice: dict, client: Client, org: dict, status=None) -> dict:
    lines = []
    for line in sorted_lines(invoice["line_items"]):
        parsed = parse_label(line.get("name", ""))
        row = {
            "hours": line["quantity"],
            "rate": line["rate"],
            "amount": str(line_amount(line)),
            "description": line.get("description", ""),
        }
        if parsed:
            row["date"] = date_label(*parsed).rsplit(",", 1)[0]
        else:
            row["title"] = line.get("name", "")
        lines.append(row)
    subtotal = invoice.get("sub_total")
    if subtotal in (None, ""):
        subtotal = sum((Decimal(row["amount"]) for row in lines), Decimal(0))
    total = invoice.get("total") if invoice.get("total") not in (None, "") else subtotal
    paid = Decimal(str(invoice.get("payment_made") or 0)) + Decimal(str(invoice.get("credits_applied") or 0))
    balance = invoice.get("balance") if invoice.get("balance") not in (None, "") else Decimal(str(total)) - paid
    billing = invoice.get("billing_address") or {}
    if not address_lines(billing):
        billing = client.raw.get("billing_address") or {}
    online = client.payment == "online"
    return {
        "number": invoice["invoice_number"],
        "status": status or invoice.get("status", "draft"),
        "date": invoice["date"],
        "due_date": invoice.get("due_date") or "",
        "terms": invoice.get("payment_terms_label") or client.terms_label,
        "period": f"{invoice_month(invoice):%B %Y}",
        "from": {
            "name": org.get("name") or "Groundwork Security & Compliance",
            "lines": address_lines(org.get("address") or {}),
            "email": org.get("email") or "",
            "phone": org.get("phone") or "",
        },
        "bill_to": {"name": invoice.get("customer_name") or client.name, "lines": address_lines(billing)},
        "service": client.profile.get("service", ""),
        "lines": lines,
        "total_hours": str(total_hours(invoice["line_items"])),
        "subtotal": str(subtotal),
        "total": str(total),
        "paid": str(paid),
        "balance": str(balance),
        "remit_to": invoice.get("terms") or remit_to(),
        "pay_online_url": (invoice.get("invoice_url") or "") if online else "",
        "portal_url": os.environ.get("GW_PORTAL_URL", "").strip(),
    }


def pdf_name(doc: dict) -> str:
    return f"Groundwork-Invoice-{re.sub(r'[^A-Za-z0-9-]+', '-', doc['number'])}.pdf"


def email_content(doc: dict, client: Client, org: dict):
    sender = org.get("name") or "Groundwork Security & Compliance"
    primary = next((p for p in client.persons if p["primary"] and p["email"]), None)
    greeting = f"Hi {primary['first_name']}," if primary and primary["first_name"] else "Hello,"
    due = invoice_pdf.long_date(doc["due_date"]) if doc["due_date"] else "on receipt"
    paragraphs = [
        greeting,
        f"Attached is invoice {doc['number']} for {doc['period']}: "
        f"{fmt_hours(doc['total_hours'])} hours, {invoice_pdf.money(doc['balance'])} due {due}.",
    ]
    if doc["pay_online_url"]:
        paragraphs.append(
            f'You can pay online by bank debit (ACH) or card here: <a href="{doc["pay_online_url"]}">'
            f'{doc["pay_online_url"]}</a>'
        )
    elif doc["remit_to"]:
        paragraphs.append("Payment is by ACH or bank transfer. The remittance details are on the invoice.")
    if doc["portal_url"]:
        paragraphs.append(
            f'This invoice and your earlier ones are in the client portal: <a href="{doc["portal_url"]}">'
            f'{doc["portal_url"]}</a>'
        )
    signature = "<br>".join(
        part
        for part in (
            "Thank you,",
            org.get("contact_name") or "",
            sender,
            " · ".join(part for part in (org.get("phone"), org.get("email")) if part),
        )
        if part
    )
    paragraphs.append(signature)
    subject = f"Invoice {doc['number']} from {sender} ({doc['period']})"
    return subject, "<br><br>".join(paragraphs)


def send_invoice(z: Zoho, invoice: dict, client: Client, org: dict, recipients: list, cc: list, with_pdf=True):
    invoice_id = invoice["invoice_id"]
    doc = build_doc(invoice, client, org, status="sent")
    if with_pdf:
        pdf = invoice_pdf.render_pdf(doc, OUT_DIR / pdf_name(doc))
        if invoice.get("has_attachment") or invoice.get("attachment_name"):
            z.request("DELETE", f"/invoices/{invoice_id}/attachment")
        z.request(
            "POST",
            f"/invoices/{invoice_id}/attachment",
            params={"can_send_in_mail": True},
            upload=("attachment", pdf.name, pdf.read_bytes(), "application/pdf"),
        )
    subject, body = email_content(doc, client, org)
    message = {"to_mail_ids": recipients, "subject": subject, "body": body}
    if cc:
        message["cc_mail_ids"] = cc
    z.request("POST", f"/invoices/{invoice_id}/email", params={"send_attachment": with_pdf}, body=message)
    refreshed = clean(z.request("GET", f"/invoices/{invoice_id}")["invoice"])
    if refreshed.get("status") == "draft":
        z.request("POST", f"/invoices/{invoice_id}/status/sent")
        refreshed = clean(z.request("GET", f"/invoices/{invoice_id}")["invoice"])
    return refreshed


# -- commands ----------------------------------------------------------------


def cmd_doctor(z: Zoho, args) -> int:
    org = get_org(z)
    print(f"Connected to Zoho Invoice organization: {org.get('name')} ({z.organization_id()})")
    problems = []
    if not address_lines(org.get("address") or {}):
        problems.append("The Zoho organization has no address; invoices will print without one.")
    if not remit_to():
        problems.append(
            "GW_REMIT_TO is not set. Invoices will carry bank details only if Zoho's default "
            "invoice Terms & Conditions hold them."
        )
    try:
        print(f"Chrome for branded PDFs: {invoice_pdf.find_chrome()}")
    except invoice_pdf.RenderError as error:
        problems.append(str(error))
    clients = list_clients(z)
    print(f"Clients: {len(clients)}")
    for client in clients:
        gaps = [name for name in ("code", "rate") if not client.profile.get(name)]
        if gaps:
            problems.append(f"{client.name} is missing {' and '.join(gaps)} (billing.py client-set).")
        if not client.emails():
            problems.append(f"{client.name} has no contact person with an email address.")
        if client.payment == "online" and not os.environ.get("ZOHO_PAYMENT_GATEWAY"):
            problems.append(
                f"{client.name} pays online but ZOHO_PAYMENT_GATEWAY is not set, so new invoices "
                "get no Pay Now option unless you tick the gateway in Zoho."
            )
    for problem in problems:
        print(f"  ! {problem}")
    print("All good." if not problems else f"{len(problems)} item(s) need attention.")
    return 0


def cmd_clients(z: Zoho, args) -> int:
    clients = list_clients(z)
    if not clients:
        print("No clients in Zoho yet. Add one with: billing.py client-add")
        return 0
    rows = [("Code", "Client", "Rate", "Terms", "Pays by", "Outstanding", "Invoices go to")]
    for client in sorted(clients, key=lambda c: c.name.lower()):
        rate = client.profile.get("rate")
        rows.append(
            (
                client.code or "-",
                client.name,
                invoice_pdf.money(rate) if rate else "-",
                client.terms_label,
                client.payment,
                invoice_pdf.money(client.raw.get("outstanding_receivable_amount") or 0),
                ", ".join(client.emails()) or "-",
            )
        )
    print(fmt_table(rows, "llrllrl"))
    return 0


def profile_from_args(args, base=None) -> dict:
    profile = dict(base or {})
    if args.code:
        if not re.fullmatch(r"[A-Za-z0-9]{2,8}", args.code):
            raise BillingError("A billing code is 2 to 8 letters or digits, for example GL.")
        profile["code"] = args.code.upper()
    if args.rate is not None:
        rate = parse_decimal(args.rate, "rate")
        if rate <= 0:
            raise BillingError("The hourly rate must be above zero.")
        profile["rate"] = f"{rate:f}"
    if args.payment:
        profile["payment"] = args.payment
    if args.service:
        profile["service"] = " ".join(args.service.split())
    return profile


def check_code_free(z: Zoho, code: str, except_id=None):
    for other in list_clients(z):
        if other.id != except_id and other.code.lower() == code.lower():
            raise BillingError(f"Billing code {code} is already used by {other.name}.")


def cmd_client_add(z: Zoho, args) -> int:
    profile = profile_from_args(args)
    profile.setdefault("payment", "bank-transfer")
    if any((row.get("contact_name") or "").lower() == args.name.lower() for row in list_contacts(z)):
        raise BillingError(f"{args.name} already exists in Zoho. Use client-set to change it.")
    check_code_free(z, profile["code"])
    persons = []
    for index, raw in enumerate(args.email):
        name, address = email.utils.parseaddr(raw)
        if "@" not in address:
            raise BillingError(f"'{raw}' is not an email address.")
        first, _, last = name.partition(" ")
        person = {"email": address}
        if first:
            person["first_name"] = first
        if last:
            person["last_name"] = last
        if index == 0:
            person["is_primary_contact"] = True
        persons.append(person)
    terms_label = f"Net {args.terms}" if args.terms > 0 else "Due on receipt"
    contact = {
        "contact_name": args.name,
        "company_name": args.name,
        "payment_terms": args.terms,
        "payment_terms_label": terms_label,
        "contact_persons": persons,
        "notes": write_profile("", profile),
    }
    address = {
        key: value
        for key, value in (
            ("attention", args.attention),
            ("address", args.address),
            ("street2", args.address2),
            ("city", args.city),
            ("state", args.state),
            ("zip", args.zip),
            ("country", args.country),
        )
        if value
    }
    if address:
        contact["billing_address"] = address
    created = client_from_contact(z.request("POST", "/contacts", body=contact)["contact"])
    print(
        f"Added {created.name} ({created.code}): {invoice_pdf.money(created.rate)}/hour, "
        f"{created.terms_label}, {pays(created.payment)}."
    )
    if created.payment == "online":
        print(
            "For ACH, also turn on 'Allow this customer to pay via bank account' on the customer in Zoho, "
            "then run: billing.py portal-invite to give them portal access."
        )
    return 0


def cmd_client_set(z: Zoho, args) -> int:
    client = resolve_client(z, args.client)
    profile = profile_from_args(args, client.profile)
    if args.code and profile["code"].lower() != client.code.lower():
        check_code_free(z, profile["code"], except_id=client.id)
    update = {"contact_name": client.name, "notes": write_profile(client.raw.get("notes", ""), profile)}
    if args.terms is not None:
        update["payment_terms"] = args.terms
        update["payment_terms_label"] = f"Net {args.terms}" if args.terms > 0 else "Due on receipt"
    updated = client_from_contact(z.request("PUT", f"/contacts/{client.id}", body=update)["contact"])
    rate = updated.profile.get("rate")
    print(
        f"Updated {updated.name}: code {updated.code or '-'}, "
        f"{invoice_pdf.money(rate) + '/hour' if rate else 'no rate'}, {updated.terms_label}, "
        f"{pays(updated.payment)}."
    )
    print("Rate and service changes apply to hours logged from now on; lines already on a draft keep their rate.")
    return 0


def read_entries(args) -> list:
    """Return [(client query, Entry)] from --file JSON or the single-entry flags."""
    if args.file:
        text = sys.stdin.read() if args.file == "-" else pathlib.Path(args.file).read_text(encoding="utf-8")
        try:
            items = json.loads(text)
        except ValueError as error:
            raise BillingError(f"Entries are not valid JSON: {error}")
        if not isinstance(items, list) or not items:
            raise BillingError("Entries must be a non-empty JSON list.")
        out = []
        for number, item in enumerate(items, start=1):
            try:
                who = item.get("client") or args.client
                if not who:
                    raise BillingError("no client named")
                out.append(
                    (
                        who,
                        make_entry(
                            item.get("date"), item.get("hours"), item.get("desc") or item.get("description"),
                            end=item.get("end"), rate=item.get("rate"),
                        ),
                    )
                )
            except (BillingError, AttributeError, TypeError) as error:
                raise BillingError(f"Entry {number}: {error}")
        return out
    if not (args.client and args.date and args.hours is not None and args.desc):
        raise BillingError("Give a client, --date, --hours and --desc, or pass --file with a JSON list.")
    return [(args.client, make_entry(args.date, args.hours, args.desc, end=args.end, rate=args.rate))]


def cmd_log(z: Zoho, args) -> int:
    entries = read_entries(args)
    clients, groups = {}, {}
    for who, entry in entries:
        key = who.strip().lower()
        if key not in clients:
            clients[key] = resolve_client(z, who)
        client = clients[key]
        client.require_code()
        if entry.rate is None:
            client.rate  # raises when the client has no hourly rate yet
        groups.setdefault((client.id, entry.month), (client, []))[1].append(entry)
    failed = 0
    for (_, month), (client, batch) in sorted(groups.items(), key=lambda item: (item[1][0].name, item[0][1])):
        try:
            invoice, added, skipped = add_entries(z, client, month, batch, args.supplemental)
        except (BillingError, ZohoError) as error:
            failed += 1
            print(f"error: {client.name}, {month:%B %Y}: {error}", file=sys.stderr)
            continue
        hours_added = fmt_hours(sum((entry.hours for entry in added), Decimal(0)))
        print(f"{client.name}: logged {len(added)} entr{'y' if len(added) == 1 else 'ies'} ({hours_added} hours).")
        for entry in skipped:
            print(f"  already on the invoice, skipped: {date_label(entry.start, entry.end)} — {entry.description}")
        if invoice:
            print(describe_invoice(invoice))
        print()
    return 1 if failed else 0


def invoice_for(z: Zoho, args):
    """Find the invoice a command refers to: an invoice number, or a client plus month."""
    number = getattr(args, "number", None)
    if not number and getattr(args, "client", None) and not getattr(args, "month", None):
        if INVOICE_NUMBER_RE.match(args.client):
            number = args.client
    if number:
        invoice = find_invoice(z, number)
        if invoice is None:
            raise BillingError(f"No invoice numbered {number} in Zoho.")
        return load_client(z, invoice["customer_id"]), invoice
    if not args.client:
        raise BillingError("Name a client, or pass --number with an invoice number.")
    client = resolve_client(z, args.client)
    month = parse_month(args.month) if args.month else today().replace(day=1)
    sequence, latest = 1, None
    while True:
        invoice = find_invoice(z, invoice_number(client, month, sequence))
        if invoice is None:
            break
        latest, sequence = invoice, sequence + 1
    if latest is None:
        raise BillingError(f"No invoice for {client.name} in {month:%B %Y}.")
    return client, latest


def cmd_show(z: Zoho, args) -> int:
    _, invoice = invoice_for(z, args)
    print(describe_invoice(invoice))
    return 0


def draft_line(z: Zoho, args):
    client, invoice = invoice_for(z, args)
    if invoice.get("status") != "draft":
        raise BillingError(
            f"{invoice['invoice_number']} is already {invoice.get('status')}; change it in Zoho if it must change."
        )
    lines = sorted_lines(invoice["line_items"])
    if not 1 <= args.line <= len(lines):
        raise BillingError(f"{invoice['invoice_number']} has lines 1 to {len(lines)}.")
    return client, invoice, lines


def cmd_edit(z: Zoho, args) -> int:
    client, invoice, lines = draft_line(z, args)
    line = dict(lines[args.line - 1])
    parsed = parse_label(line.get("name", ""))
    if args.date or args.end:
        if not parsed and not args.date:
            raise BillingError("That line has no date yet; pass --date.")
        start = parse_date(args.date) if args.date else parsed[0]
        end = parse_date(args.end) if args.end else (start if args.date else parsed[1])
        entry = make_entry(start, line["quantity"], line.get("description") or "-", end=end)
        if entry.month != invoice_month(invoice):
            raise BillingError("The new date is in another month. Remove the line and log it again instead.")
        line["name"] = date_label(entry.start, entry.end)
    if args.hours is not None:
        span = parse_label(line.get("name", "")) or (today(), today())
        line["quantity"] = float(make_entry(span[0], args.hours, "-", end=span[1]).hours)
    if args.desc:
        line["description"] = " ".join(args.desc.split())
    if args.rate is not None:
        line["rate"] = float(parse_decimal(args.rate, "rate"))
    line.pop("item_total", None)
    lines[args.line - 1] = line
    saved = save_invoice(z, client, invoice_month(invoice), invoice, invoice["invoice_number"], lines)
    print(describe_invoice(saved))
    return 0


def cmd_remove(z: Zoho, args) -> int:
    client, invoice, lines = draft_line(z, args)
    removed = lines.pop(args.line - 1)
    saved = save_invoice(z, client, invoice_month(invoice), invoice, invoice["invoice_number"], lines)
    print(f"Removed: {removed.get('name')} — {removed.get('description', '')}")
    print(describe_invoice(saved) if saved else f"{invoice['invoice_number']} had no lines left and was deleted.")
    return 0


def cmd_pdf(z: Zoho, args) -> int:
    client, invoice = invoice_for(z, args)
    doc = build_doc(invoice, client, get_org(z))
    path = invoice_pdf.render_pdf(doc, pathlib.Path(args.out) if args.out else OUT_DIR / pdf_name(doc))
    print(path)
    return 0


def month_invoices(z: Zoho, month: dt.date) -> list:
    first, last = month.isoformat(), month_end(month).isoformat()
    rows = z.list_all("/invoices", "invoices", {"date_start": first, "date_end": last})
    return [clean(row) for row in rows if first <= str(row.get("date", "")) <= last]


def cmd_month_end(z: Zoho, args) -> int:
    month = parse_month(args.month) if args.month else default_month()
    only = resolve_client(z, args.client) if args.client else None
    rows = [row for row in month_invoices(z, month) if not only or str(row.get("customer_id")) == only.id]
    drafts = [row for row in rows if row.get("status") == "draft"]
    already = [row for row in rows if row.get("status") not in ("draft", "void")]
    print(f"Month end for {month:%B %Y}")
    for row in already:
        print(f"  already {row.get('status')}: {row.get('invoice_number')} · {row.get('customer_name')}")
    if not drafts:
        print("No draft invoices to send.")
        return 0
    if (args.to or args.cc) and len(drafts) > 1:
        raise BillingError("--to and --cc apply to one invoice. Add --client.")
    org = get_org(z)
    own_copy = "" if args.no_copy else str(org.get("email") or "").strip()
    plan, blocked = [], 0
    for row in drafts:
        invoice = clean(z.request("GET", f"/invoices/{row['invoice_id']}")["invoice"])
        client = load_client(z, invoice["customer_id"])
        recipients = args.to or client.emails()
        cc = list(args.cc)
        if own_copy and own_copy.lower() not in {address.lower() for address in recipients + cc}:
            cc.append(own_copy)
        print()
        print(describe_invoice(invoice))
        doc = build_doc(invoice, client, org, status="sent")
        if month_end(month) > today():
            print(f"  note: {month:%B} is not over; the invoice is dated {doc['date']}.")
        if not doc["remit_to"] and client.payment == "bank-transfer":
            print("  warning: no bank details will print (GW_REMIT_TO is unset and the invoice has no terms).")
        if client.payment == "online" and not doc["pay_online_url"]:
            print("  warning: this client pays online but Zoho returned no payment link for the invoice.")
        if not recipients:
            blocked += 1
            print("  cannot send: no contact person with an email. Add one in Zoho or pass --to.")
            continue
        print(f"  will email: {', '.join(recipients)}" + (f" (cc {', '.join(cc)})" if cc else ""))
        print(f"  due {doc['due_date'] or 'on receipt'} · {pays(client.payment)}")
        plan.append((invoice, client, recipients, cc))
    print()
    if not args.send:
        print(f"Dry run: {len(plan)} invoice(s) ready. Nothing was sent. Re-run with --send to email them.")
        return 1 if blocked else 0
    failed = blocked
    for invoice, client, recipients, cc in plan:
        try:
            sent = send_invoice(z, invoice, client, org, recipients, cc, with_pdf=not args.no_pdf)
        except (ZohoError, invoice_pdf.RenderError) as error:
            failed += 1
            print(f"error: {invoice['invoice_number']} was NOT sent: {error}", file=sys.stderr)
            continue
        print(
            f"Sent {sent['invoice_number']} to {', '.join(recipients)}: "
            f"{invoice_pdf.money(sent.get('balance', sent.get('total', 0)))} due {sent.get('due_date', '')}."
        )
    return 1 if failed else 0


def cmd_invoices(z: Zoho, args) -> int:
    params = {"sort_column": "date"}
    client = resolve_client(z, args.client) if args.client else None
    if client:
        params["customer_id"] = client.id
    if args.status:
        params["status"] = args.status
    rows = [clean(row) for row in z.list_all("/invoices", "invoices", params)]
    if client:
        rows = [row for row in rows if str(row.get("customer_id")) == client.id]
    if args.status in ("draft", "sent", "paid", "void", "overdue", "partially_paid", "viewed"):
        rows = [row for row in rows if row.get("status") == args.status]
    elif args.status == "unpaid":
        rows = [row for row in rows if row.get("status") not in ("draft", "paid", "void")]
    if args.year:
        rows = [row for row in rows if str(row.get("date", "")).startswith(str(args.year))]
    rows.sort(key=lambda row: (str(row.get("customer_name", "")).lower(), str(row.get("date", ""))))
    if not rows:
        print("No invoices match.")
        return 0
    table = [("Client", "Invoice", "Date", "Due", "Total", "Balance", "Status")]
    billed = outstanding = Decimal(0)
    for row in rows:
        total = Decimal(str(row.get("total") or 0))
        balance = Decimal(str(row.get("balance") or 0))
        if row.get("status") not in ("draft", "void"):
            billed += total
            outstanding += balance
        table.append(
            (
                row.get("customer_name", ""), row.get("invoice_number", ""), row.get("date", ""),
                row.get("due_date", ""), invoice_pdf.money(total), invoice_pdf.money(balance), row.get("status", ""),
            )
        )
    print(fmt_table(table, "llllrrl"))
    print(f"\nBilled (sent invoices): {invoice_pdf.money(billed)} · Outstanding: {invoice_pdf.money(outstanding)}")
    return 0


def cmd_paid(z: Zoho, args) -> int:
    invoice = find_invoice(z, args.number)
    if invoice is None:
        raise BillingError(f"No invoice numbered {args.number} in Zoho.")
    if invoice.get("status") in ("draft", "void"):
        raise BillingError(f"{invoice['invoice_number']} is {invoice['status']}; send it before recording a payment.")
    balance = Decimal(str(invoice.get("balance") or 0))
    amount = parse_decimal(args.amount, "amount") if args.amount is not None else balance
    if amount <= 0:
        raise BillingError(f"{invoice['invoice_number']} has nothing left to pay.")
    if amount > balance:
        raise BillingError(
            f"{invoice_pdf.money(amount)} is more than the {invoice_pdf.money(balance)} balance on "
            f"{invoice['invoice_number']}."
        )
    paid_on = parse_date(args.date) if args.date else today()
    payment = {
        "customer_id": str(invoice["customer_id"]),
        "payment_mode": args.mode,
        "amount": float(amount),
        "date": paid_on.isoformat(),
        "invoices": [{"invoice_id": str(invoice["invoice_id"]), "amount_applied": float(amount)}],
    }
    if args.ref:
        payment["reference_number"] = args.ref
    z.request("POST", "/customerpayments", body=payment)
    left = balance - amount
    print(
        f"Recorded {invoice_pdf.money(amount)} from {invoice.get('customer_name')} on {paid_on} "
        f"against {invoice['invoice_number']}. "
        + ("Paid in full." if left == 0 else f"{invoice_pdf.money(left)} still due.")
    )
    return 0


def cmd_portal_invite(z: Zoho, args) -> int:
    client = resolve_client(z, args.client)
    people = [person for person in client.persons if person["id"] and person["email"]]
    if not people:
        raise BillingError(f"{client.name} has no contact person with an email. Add one in Zoho first.")
    z.request(
        "POST",
        f"/contacts/{client.id}/portal/enable",
        body={"contact_persons": [{"contact_person_id": person["id"]} for person in people]},
    )
    print(f"Zoho is emailing a portal invitation to: {', '.join(person['email'] for person in people)}")
    return 0


def cmd_gateways(z: Zoho, args) -> int:
    names = {}
    for row in z.list_all("/invoices", "invoices", {"sort_column": "created_time"})[-25:]:
        invoice = z.request("GET", f"/invoices/{row['invoice_id']}")["invoice"]
        for gateway in (invoice.get("payment_options") or {}).get("payment_gateways", []):
            if isinstance(gateway, str):
                gateway = json.loads(gateway)
            if gateway.get("gateway_name"):
                names.setdefault(gateway["gateway_name"], invoice.get("invoice_number"))
    if not names:
        print(
            "No recent invoice has an online payment option. In Zoho, create an invoice with the gateway "
            "ticked under payment options, then run this again."
        )
        return 0
    for name, number in names.items():
        print(f"{name}  (seen on {number})")
    print("Set ZOHO_PAYMENT_GATEWAY to the one online-pay clients should use.")
    return 0


# -- argument parsing --------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="billing.py", description="Groundwork billing on Zoho Invoice.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_text):
        command = sub.add_parser(name, help=help_text, description=help_text)
        command.set_defaults(func=func)
        return command

    def profile_flags(command, required):
        command.add_argument("--code", required=required, help="invoice number prefix, e.g. GL gives GL2612")
        command.add_argument("--rate", required=required, help="hourly rate in dollars")
        command.add_argument("--service", help="service line printed on each invoice, e.g. the agreement reference")
        command.add_argument("--payment", choices=PAYMENT_MODES, help="how this client pays (default bank-transfer)")

    def target_flags(command):
        command.add_argument("client", nargs="?", help="client name or billing code")
        command.add_argument("--month", help="YYYY-MM (default: this month)")
        command.add_argument("--number", help="invoice number, instead of client and month")

    add("doctor", cmd_doctor, "Check the Zoho connection and what is still unconfigured.")
    add("clients", cmd_clients, "List clients with rate, terms, payment method and balance.")

    command = add("client-add", cmd_client_add, "Create a client in Zoho.")
    command.add_argument("--name", required=True)
    profile_flags(command, required=True)
    command.add_argument("--email", action="append", required=True,
                         help='billing contact, repeatable: "Ana Diaz <ap@example.com>"; the first is primary')
    command.add_argument("--terms", type=int, default=15, help="net payment terms in days (default 15)")
    for flag in ("attention", "address", "address2", "city", "state", "zip", "country"):
        command.add_argument(f"--{flag}")

    command = add("client-set", cmd_client_set, "Change a client's code, rate, service line, terms or payment method.")
    command.add_argument("client")
    profile_flags(command, required=False)
    command.add_argument("--terms", type=int)

    command = add("log", cmd_log, "Add completed work to the client's draft invoice for that month.")
    command.add_argument("client", nargs="?")
    command.add_argument("--date", help="YYYY-MM-DD the work was done")
    command.add_argument("--end", help="last day, for work spread over several days in one month")
    command.add_argument("--hours")
    command.add_argument("--desc", help="what was completed")
    command.add_argument("--rate", help="override the client's hourly rate for this entry")
    command.add_argument("--file", help='JSON list of {"client","date","end","hours","desc"}; "-" reads stdin')
    command.add_argument("--supplemental", action="store_true",
                         help="the month's invoice was already sent: start a follow-up invoice")

    target_flags(add("show", cmd_show, "Show an invoice and its numbered lines."))

    command = add("edit", cmd_edit, "Change one line of a draft invoice.")
    target_flags(command)
    command.add_argument("--line", type=int, required=True, help="line number from `show`")
    for flag in ("date", "end", "hours", "desc", "rate"):
        command.add_argument(f"--{flag}")

    command = add("remove", cmd_remove, "Remove one line from a draft invoice.")
    target_flags(command)
    command.add_argument("--line", type=int, required=True, help="line number from `show`")

    command = add("pdf", cmd_pdf, "Render the branded PDF for an invoice without sending anything.")
    target_flags(command)
    command.add_argument("--out", help="PDF path (default billing/out/)")

    command = add("month-end", cmd_month_end, "Preview the month's draft invoices; with --send, email them.")
    command.add_argument("--month", help="YYYY-MM (default: last month until the 20th, then this month)")
    command.add_argument("--client", help="only this client")
    command.add_argument("--send", action="store_true", help="actually email the invoices")
    command.add_argument("--to", action="append", help="send to this address instead of the client's contacts")
    command.add_argument("--cc", action="append", default=[])
    command.add_argument(
        "--no-copy", action="store_true", help="do not cc the Zoho organization's email address"
    )
    command.add_argument("--no-pdf", action="store_true", help="do not attach the branded PDF")

    command = add("invoices", cmd_invoices, "Invoice history, optionally for one client.")
    command.add_argument("client", nargs="?")
    command.add_argument("--status", help="draft, sent, unpaid, overdue, partially_paid, paid or void")
    command.add_argument("--year", type=int)

    command = add("paid", cmd_paid, "Record a payment that arrived outside Zoho, such as an ACH deposit.")
    command.add_argument("number", help="invoice number")
    command.add_argument("--amount", help="default: the full balance")
    command.add_argument("--date", help="YYYY-MM-DD received (default: today)")
    command.add_argument("--mode", default="banktransfer",
                         choices=("banktransfer", "check", "cash", "creditcard", "bankremittance", "others"))
    command.add_argument("--ref", help="bank or payroll reference")

    command = add("portal-invite", cmd_portal_invite, "Invite a client's contacts to the Zoho customer portal.")
    command.add_argument("client")

    add("gateways", cmd_gateways, "Show the payment gateway names Zoho uses on recent invoices.")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(Zoho(), args)
    except (BillingError, ZohoError, invoice_pdf.RenderError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2 if isinstance(error, ConfigError) else 1


if __name__ == "__main__":
    raise SystemExit(main())
