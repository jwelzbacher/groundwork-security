#!/usr/bin/env python3
"""Publish the client portal page at an unlisted URL.

Writes public/p/<path>/index.html. The page is not added to the home page,
footer, or sitemap. Share the printed URL directly; it is the only way in.

The path comes from --path or GW_BILLING_PATH and is not stored in git.
Deploy afterwards with `firebase deploy --only hosting`.
"""

from __future__ import annotations

import argparse
import html
import os
import pathlib
import re
import sys
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent
PUBLIC = ROOT.parent / "public"
FOOTER_LINK = '<a href="/billing">Client billing</a> · '
ONLINE_BLOCK = (
    "    <p><strong>Online.</strong> Pay by bank debit (ACH) or card from the secure link in the "
    "invoice email, or from the invoice in the portal.</p>\n"
)
# Public names a crawler already tries. A path has to be a long random string.
RESERVED = {
    "admin", "administrator", "login", "log-in", "signin", "sign-in",
    "billing", "portal", "account", "accounts", "dashboard", "wp-admin",
    "wp-login", "user", "users",
}
SITEMAP_PRIVATE = re.compile(
    r"[ \t]*<url>\s*<loc>[^<]*(?:/(?:billing|admin|login|portal|p)(?:/|</loc>))[\s\S]*?</url>\n?",
    re.IGNORECASE,
)


def check_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname or "." not in parts.hostname:
        raise ValueError(f"'{url}' is not an https URL.")
    return parts.geturl()


def check_path(path: str | None) -> str:
    raw = (path or "").strip().strip("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{15,64}", raw):
        raise ValueError(
            "path must be 16–65 characters of lowercase letters, digits, and hyphens "
            "(set GW_BILLING_PATH or pass --path)"
        )
    head = raw.split("-", 1)[0]
    if raw in RESERVED or head in RESERVED:
        raise ValueError(f"'{raw}' is a public path. Use a random string that is not linked from the site.")
    return raw


def scrub_home(text: str) -> str:
    return text.replace(FOOTER_LINK, "")


def scrub_sitemap(text: str) -> str:
    return SITEMAP_PRIVATE.sub("", text)


def publish(portal_url: str, online_payments: bool, public: pathlib.Path = PUBLIC,
            path: str | None = None) -> list:
    portal_url = check_url(portal_url)
    slug = check_path(path if path is not None else os.environ.get("GW_BILLING_PATH"))
    page = (ROOT / "template" / "billing-page.html").read_text(encoding="utf-8")
    page = page.replace("{{portal_url}}", html.escape(portal_url, quote=True))
    page = page.replace("{{page_path}}", html.escape(slug, quote=True))
    page = page.replace("{{online_block}}", ONLINE_BLOCK if online_payments else "")
    if "{{" in page:
        raise ValueError("billing page template still has an unfilled placeholder")
    changed = []

    legacy = public / "billing.html"
    if legacy.is_file():
        legacy.unlink()
        changed.append(legacy)

    target = public / "p" / slug / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or target.read_text(encoding="utf-8") != page:
        target.write_text(page, encoding="utf-8")
        changed.append(target)

    home = public / "index.html"
    if home.is_file():
        text = home.read_text(encoding="utf-8")
        updated = scrub_home(text)
        if updated != text:
            home.write_text(updated, encoding="utf-8")
            changed.append(home)

    sitemap = public / "sitemap.xml"
    if sitemap.is_file():
        text = sitemap.read_text(encoding="utf-8")
        updated = scrub_sitemap(text)
        if updated != text:
            sitemap.write_text(updated, encoding="utf-8")
            changed.append(sitemap)
    return changed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--portal-url", required=True, help="the Zoho customer portal URL clients sign in at")
    parser.add_argument("--path", default=os.environ.get("GW_BILLING_PATH"),
                        help="unlisted URL segment (or set GW_BILLING_PATH). Not linked from the site.")
    parser.add_argument("--online-payments", action="store_true",
                        help="say that invoices can be paid online (only once a payment gateway is live in Zoho)")
    args = parser.parse_args(argv)
    try:
        changed = publish(args.portal_url, args.online_payments, path=args.path)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    for item in changed:
        print(f"updated {item.relative_to(PUBLIC.parent)}")
    if not changed:
        print("Nothing to change.")
    slug = check_path(args.path)
    print(f"Unlisted sign-in: https://groundworksec.com/p/{slug}")
    print("That URL is not in the nav, footer, or sitemap. Do not commit public/p/.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
