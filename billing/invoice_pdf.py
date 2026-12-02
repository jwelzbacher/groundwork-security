"""Render a Groundwork-branded invoice PDF from a plain invoice document.

The document is a dict (see billing/sample/sample-invoice.json). billing.py
builds one from Zoho data; nothing in here talks to Zoho.
"""

from __future__ import annotations

import datetime as dt
import html
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
from decimal import Decimal

ROOT = pathlib.Path(__file__).resolve().parent
REPO = ROOT.parent
TEMPLATE_DIR = ROOT / "template"
FONT_DIR = REPO / "public" / "brand" / "kit" / "fonts"

CHROME_CANDIDATES = (
    "google-chrome-stable",
    "google-chrome",
    "chromium",
    "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


class RenderError(RuntimeError):
    pass


def money(value) -> str:
    amount = Decimal(str(value)).quantize(Decimal("0.01"))
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.2f}"


def hours(value) -> str:
    text = f"{Decimal(str(value)).quantize(Decimal('0.01')):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def long_date(iso: str) -> str:
    day = dt.date.fromisoformat(iso)
    return f"{day:%B} {day.day}, {day.year}"


def short_date(iso: str) -> str:
    day = dt.date.fromisoformat(iso)
    return f"{day:%b} {day.day}, {day.year}"


def _esc(value) -> str:
    return html.escape(str(value), quote=True)


def _party(party: dict) -> str:
    out = [f'<p class="who">{_esc(party["name"])}</p>']
    for line in party.get("lines", []):
        out.append(f"<p>{_esc(line)}</p>")
    for key in ("email", "phone"):
        if party.get(key):
            out.append(f"<p>{_esc(party[key])}</p>")
    return "\n          ".join(out)


def _facts(doc: dict) -> str:
    facts = [("Invoice date", short_date(doc["date"]))]
    if doc.get("period"):
        facts.append(("Period", doc["period"]))
    if doc.get("terms"):
        facts.append(("Terms", doc["terms"]))
    if doc.get("due_date"):
        facts.append(("Due", short_date(doc["due_date"])))
    return "\n          ".join(
        f"<dt>{_esc(label)}</dt><dd>{_esc(value)}</dd>" for label, value in facts
    )


def _rows(doc: dict) -> str:
    rows = []
    for line in doc["lines"]:
        desc = _esc(line.get("description", ""))
        if line.get("title"):
            title = f"<strong>{_esc(line['title'])}</strong>"
            desc = f"{title}<br>{desc}" if desc else title
        rows.append(
            "<tr>"
            f'<td class="date">{_esc(line.get("date", ""))}</td>'
            f'<td class="desc">{desc}</td>'
            f'<td class="num hours">{hours(line["hours"])}</td>'
            f'<td class="num">{money(line["rate"])}</td>'
            f'<td class="num amount">{money(line["amount"])}</td>'
            "</tr>"
        )
    return "\n          ".join(rows)


def _totals(doc: dict) -> str:
    rows = [
        ("Total hours", hours(doc["total_hours"])),
        ("Subtotal", money(doc["subtotal"])),
    ]
    if Decimal(str(doc["total"])) != Decimal(str(doc["subtotal"])):
        rows.append(("Invoice total", money(doc["total"])))
    if Decimal(str(doc.get("paid", 0))) > 0:
        rows.append(("Payments received", money(-Decimal(str(doc["paid"])))))
    return "\n            ".join(
        f"<dt>{_esc(label)}</dt><dd>{_esc(value)}</dd>" for label, value in rows
    )


def _pay_block(doc: dict) -> str:
    cards = []
    settled = Decimal(str(doc["balance"])) <= 0
    if doc.get("remit_to") and not settled:
        cards.append(
            '<div class="pay-card">'
            '<p class="kicker">Pay by ACH or bank transfer</p>'
            f'<div class="body"><p>{_esc(doc["remit_to"])}</p></div>'
            "</div>"
        )
    online = []
    pay_url = "" if settled else doc.get("pay_online_url")
    if pay_url:
        url = _esc(pay_url)
        online.append(
            f'<p>Pay this invoice by bank debit or card:<br><a href="{url}">{url}</a></p>'
        )
    if doc.get("portal_url"):
        url = _esc(doc["portal_url"])
        online.append(
            '<p class="quiet">Past invoices and statements are in your client portal:'
            f'<br><a href="{url}">{url}</a></p>'
        )
    contact = " or ".join(
        f'{verb} <span class="nowrap">{_esc(doc["from"][key])}</span>'
        for key, verb in (("phone", "call"), ("email", "email"))
        if doc["from"].get(key)
    )
    if contact:
        online.append(f'<p class="quiet">Questions about this invoice? Please {contact}.</p>')
    if online:
        label = "Pay online" if pay_url else "Questions"
        cards.append(
            f'<div class="pay-card"><p class="kicker">{label}</p>'
            f'<div class="body">{"".join(online)}</div></div>'
        )
    if not cards:
        return ""
    single = " single" if len(cards) == 1 else ""
    return f'<div class="pay{single}">{"".join(cards)}</div>'


def _fill(template: str, raw: dict, text: dict) -> str:
    def swap_raw(match):
        return raw[match.group(1)]

    def swap_text(match):
        return _esc(text[match.group(1)])

    out = re.sub(r"\{\{\{(\w+)\}\}\}", swap_raw, template)
    return re.sub(r"\{\{(\w+)\}\}", swap_text, out)


def render_html(doc: dict) -> str:
    css = (TEMPLATE_DIR / "invoice.css").read_text(encoding="utf-8")
    css = css.replace("{{font_dir}}", FONT_DIR.as_uri())
    balance = Decimal(str(doc["balance"]))
    status = doc.get("status", "sent")
    if status == "paid" or (balance == 0 and Decimal(str(doc.get("paid", 0))) > 0):
        due_label, due_note = "Balance due", "Paid in full. Thank you."
    else:
        due_label = "Total due"
        due_note = f"By {long_date(doc['due_date'])}" if doc.get("due_date") else ""
    service = ""
    if doc.get("service"):
        service = (
            '<section class="service"><p class="kicker">Services</p>'
            f"<p>{_esc(doc['service'])}</p></section>"
        )
    sender = doc["from"]
    running = " · ".join(
        part
        for part in (
            "Groundwork Security & Compliance",
            doc.get("website", "groundworksec.com"),
            sender.get("email"),
            sender.get("phone"),
        )
        if part
    )
    return _fill(
        (TEMPLATE_DIR / "invoice.html").read_text(encoding="utf-8"),
        raw={
            "css": css,
            "from_block": _party(sender),
            "bill_to_block": _party(doc["bill_to"]),
            "facts": _facts(doc),
            "service_block": service,
            "rows": _rows(doc),
            "totals": _totals(doc),
            "pay_block": _pay_block(doc),
        },
        text={
            "number": doc["number"],
            "bill_to_name": doc["bill_to"]["name"],
            "doc_label": "Draft invoice" if status == "draft" else "Invoice",
            "running": running,
            "due_label": due_label,
            "due_note": due_note,
            "due_amount": money(balance),
        },
    )


def find_chrome() -> str:
    override = os.environ.get("CHROME_BIN")
    for candidate in ((override,) if override else ()) + CHROME_CANDIDATES:
        path = shutil.which(candidate) or (candidate if os.path.isfile(candidate) else None)
        if path:
            return path
    raise RenderError(
        "Chrome was not found, so the branded PDF cannot be rendered. "
        "Install Google Chrome or set CHROME_BIN to its path."
    )


def render_pdf(doc: dict, out_path: pathlib.Path) -> pathlib.Path:
    out_path = pathlib.Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    with tempfile.TemporaryDirectory(prefix="gw-invoice-") as tmp:
        page = pathlib.Path(tmp) / "invoice.html"
        page.write_text(render_html(doc), encoding="utf-8")
        result = subprocess.run(
            [
                chrome,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--allow-file-access-from-files",
                "--no-pdf-header-footer",
                "--no-first-run",
                "--no-default-browser-check",
                "--hide-scrollbars",
                "--font-render-hinting=none",
                "--virtual-time-budget=8000",
                "--run-all-compositor-stages-before-draw",
                f"--user-data-dir={tmp}/profile",
                f"--print-to-pdf={out_path}",
                page.as_uri(),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
    if result.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        raise RenderError(f"Chrome failed to print {out_path.name}: {result.stderr.strip()[-400:]}")
    return out_path


def main(argv=None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Render an invoice document (JSON) to a branded PDF.")
    parser.add_argument("document", type=pathlib.Path, help="invoice document JSON")
    parser.add_argument("output", type=pathlib.Path, help="PDF path to write")
    args = parser.parse_args(argv)
    doc = json.loads(args.document.read_text(encoding="utf-8"))
    print(render_pdf(doc, args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
