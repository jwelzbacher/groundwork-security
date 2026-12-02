#!/usr/bin/env python3
"""Publish the client billing page on the website once the Zoho portal exists.

Writes public/billing.html (served at /billing) with a button to the Zoho
customer portal, and adds a "Client billing" link to the home page footer.
Run it again to change the portal URL. Deploy afterwards with
`firebase deploy --only hosting`.
"""

from __future__ import annotations

import argparse
import html
import pathlib
import sys
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent
PUBLIC = ROOT.parent / "public"
FOOTER_ANCHOR = '<a href="/brand">Brand</a>'
FOOTER_LINK = '<a href="/billing">Client billing</a> · '
ONLINE_BLOCK = (
    "    <p><strong>Online.</strong> Pay by bank debit (ACH) or card from the secure link in the "
    "invoice email, or from the invoice in the portal.</p>\n"
)


def check_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname or "." not in parts.hostname:
        raise ValueError(f"'{url}' is not an https URL.")
    return parts.geturl()


def publish(portal_url: str, online_payments: bool, public: pathlib.Path = PUBLIC) -> list:
    portal_url = check_url(portal_url)
    page = (ROOT / "template" / "billing-page.html").read_text(encoding="utf-8")
    page = page.replace("{{portal_url}}", html.escape(portal_url, quote=True))
    page = page.replace("{{online_block}}", ONLINE_BLOCK if online_payments else "")
    changed = []
    target = public / "billing.html"
    if not target.is_file() or target.read_text(encoding="utf-8") != page:
        target.write_text(page, encoding="utf-8")
        changed.append(target)
    home = public / "index.html"
    text = home.read_text(encoding="utf-8")
    if FOOTER_LINK not in text:
        if text.count(FOOTER_ANCHOR) != 1:
            raise ValueError("Could not find the footer links in public/index.html; add the link by hand.")
        home.write_text(text.replace(FOOTER_ANCHOR, FOOTER_LINK + FOOTER_ANCHOR), encoding="utf-8")
        changed.append(home)
    return changed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--portal-url", required=True, help="the Zoho customer portal URL clients sign in at")
    parser.add_argument("--online-payments", action="store_true",
                        help="say that invoices can be paid online (only once a payment gateway is live in Zoho)")
    args = parser.parse_args(argv)
    try:
        changed = publish(args.portal_url, args.online_payments)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    for path in changed:
        print(f"updated {path.relative_to(PUBLIC.parent)}")
    print("Nothing to change." if not changed else "Review, commit, then: firebase deploy --only hosting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
