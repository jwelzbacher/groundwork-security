"""End-to-end tests for billing.py against the in-memory Zoho stand-in.

Run: python3 -m unittest discover -s billing/tests -v
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import billing  # noqa: E402
import invoice_pdf  # noqa: E402
import publish_portal_page  # noqa: E402
from mock_zoho import MockZoho  # noqa: E402

TODAY = dt.date(2026, 10, 1)

try:
    invoice_pdf.find_chrome()
    HAVE_CHROME = True
except invoice_pdf.RenderError:
    HAVE_CHROME = False


class BillingCase(unittest.TestCase):
    page_size = 200

    def setUp(self):
        self.zoho = MockZoho(page_size=self.page_size).start()
        self.addCleanup(self.zoho.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
        env.update(self.zoho.env(pathlib.Path(self.tmp.name) / "cache"))
        env["GW_REMIT_TO"] = "Bank: Example Bank\\nRouting number: 000000000\\nAccount number: 0000000000"
        for patcher in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(billing, "today", lambda: TODAY),
            mock.patch.object(billing, "OUT_DIR", pathlib.Path(self.tmp.name) / "out"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with mock.patch.object(sys, "stdin", io.StringIO(stdin or "")):
                code = billing.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv, stdin=None) -> str:
        code, out, err = self.cli(*argv, stdin=stdin)
        self.assertEqual(code, 0, f"{argv} failed: {err or out}")
        return out

    def add_northfield(self):
        return self.ok(
            "client-add", "--name", "Northfield Health, Inc.", "--code", "nh", "--rate", "95",
            "--service", "Cybersecurity consulting per the agreement dated January 5, 2026.",
            "--email", "Ana Diaz <ap@northfield.example>", "--email", "cfo@northfield.example",
            "--address", "400 Sample Avenue", "--city", "Springfield", "--state", "MA", "--zip", "01103",
        )

    def add_acme(self):
        return self.ok(
            "client-add", "--name", "Acme Robotics", "--code", "AR", "--rate", "150",
            "--email", "pay@acme.example", "--payment", "online", "--terms", "30",
        )

    def invoice(self, number):
        return next(inv for inv in self.zoho.invoices.values() if inv["invoice_number"] == number)


class ClientTests(BillingCase):
    def test_client_add_stores_profile_in_zoho(self):
        out = self.add_northfield()
        self.assertIn("Added Northfield Health, Inc. (NH): $95.00/hour, Net 15, pays by bank transfer.", out)
        contact = next(iter(self.zoho.contacts.values()))
        self.assertEqual(contact["payment_terms"], 15)
        self.assertEqual(
            billing.parse_profile(contact["notes"]),
            {
                "code": "NH",
                "rate": "95",
                "payment": "bank-transfer",
                "service": "Cybersecurity consulting per the agreement dated January 5, 2026.",
            },
        )
        self.assertEqual([p["email"] for p in contact["contact_persons"]], ["ap@northfield.example", "cfo@northfield.example"])
        self.assertTrue(contact["contact_persons"][0]["is_primary_contact"])

    def test_duplicate_code_and_name_are_rejected(self):
        self.add_northfield()
        code, _, err = self.cli("client-add", "--name", "Other Co", "--code", "NH", "--rate", "80", "--email", "a@b.example")
        self.assertEqual(code, 1)
        self.assertIn("already used by Northfield Health, Inc.", err)
        code, _, err = self.cli("client-add", "--name", "northfield health, inc.", "--code", "NX", "--rate", "80", "--email", "a@b.example")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        self.assertEqual(len(self.zoho.contacts), 1)

    def test_client_set_keeps_other_remarks(self):
        self.add_northfield()
        contact = next(iter(self.zoho.contacts.values()))
        contact["notes"] = "Prefers invoices on the 1st.\n\n" + contact["notes"]
        out = self.ok("client-set", "northfield", "--rate", "110", "--terms", "30")
        self.assertIn("$110.00/hour, Net 30", out)
        self.assertTrue(contact["notes"].startswith("Prefers invoices on the 1st."))
        self.assertEqual(billing.parse_profile(contact["notes"])["rate"], "110")
        self.assertEqual(contact["notes"].count(billing.PROFILE_OPEN), 1)

    def test_clients_can_be_found_by_name_fragment_or_code(self):
        self.add_northfield()
        self.add_acme()
        for query in ("Northfield Health, Inc.", "northf", "health", "NH"):
            self.assertIn("NH2609", self.ok("log", query, "--date", "2026-09-04", "--hours", "1", "--desc", f"via {query}"))
        code, _, err = self.cli("log", "o", "--date", "2026-09-04", "--hours", "1", "--desc", "x")
        self.assertEqual(code, 1)
        self.assertIn("more than one client", err)
        code, _, err = self.cli("log", "nobody", "--date", "2026-09-04", "--hours", "1", "--desc", "x")
        self.assertIn("No client matches 'nobody'", err)

    def test_clients_listing(self):
        self.add_northfield()
        self.add_acme()
        out = self.ok("clients")
        self.assertRegex(out, r"AR\s+Acme Robotics\s+\$150\.00\s+Net 30\s+online\s+\$0\.00\s+pay@acme\.example")
        self.assertRegex(out, r"NH\s+Northfield Health, Inc\.\s+\$95\.00\s+Net 15\s+bank-transfer")


class LogTests(BillingCase):
    def setUp(self):
        super().setUp()
        self.add_northfield()

    def test_first_entry_creates_the_months_draft(self):
        out = self.ok("log", "northfield", "--date", "2026-09-04", "--hours", "4", "--desc", "Hosting  review,\n auditor email")
        self.assertIn("Northfield Health, Inc.: logged 1 entry (4 hours).", out)
        invoice = self.invoice("NH2609")
        self.assertEqual(invoice["status"], "draft")
        self.assertEqual(invoice["date"], "2026-09-30")
        self.assertEqual(invoice["due_date"], "2026-10-15")
        self.assertEqual(invoice["payment_terms_label"], "Net 15")
        self.assertEqual(invoice["total"], 380)
        self.assertEqual(invoice["terms"], "Bank: Example Bank\nRouting number: 000000000\nAccount number: 0000000000")
        self.assertEqual(
            invoice["notes"],
            "Cybersecurity consulting per the agreement dated January 5, 2026.\n"
            "Billing period: September 2026. Total hours: 4.",
        )
        self.assertEqual(len(invoice["contact_persons"]), 2)
        (line,) = invoice["line_items"]
        self.assertEqual(
            (line["name"], line["description"], line["quantity"], line["rate"], line["unit"]),
            ("Sep 4, 2026", "Hosting review, auditor email", 4.0, 95.0, "hrs"),
        )
        self.assertEqual(len(self.zoho.items), 1)

    def test_weekly_batch_groups_by_client_and_month_and_sorts_by_date(self):
        self.add_acme()
        entries = [
            {"client": "northfield", "date": "2026-09-16", "hours": 5, "desc": "Committee slides"},
            {"client": "acme", "date": "2026-09-15", "hours": 2, "desc": "Policy review"},
            {"client": "northfield", "date": "2026-09-02", "end": "2026-09-03", "hours": 6, "desc": "Training follow-up"},
            {"client": "NH", "date": "2026-09-17", "end": "2026-09-18", "hours": "7.5", "desc": "Q4 meeting"},
            {"client": "northfield", "date": "2026-08-31", "hours": 1, "desc": "Late August item"},
        ]
        out = self.ok("log", "--file", "-", stdin=json.dumps(entries))
        self.assertIn("Northfield Health, Inc.: logged 3 entries (18.5 hours).", out)
        self.assertEqual(sorted(inv["invoice_number"] for inv in self.zoho.invoices.values()), ["AR2609", "NH2608", "NH2609"])
        september = self.invoice("NH2609")
        self.assertEqual([l["name"] for l in september["line_items"]], ["Sep 2–3, 2026", "Sep 16, 2026", "Sep 17–18, 2026"])
        self.assertEqual(september["total"], 18.5 * 95)
        self.assertIn("Total hours: 18.5.", september["notes"])
        self.assertEqual(self.invoice("NH2608")["date"], "2026-08-31")
        acme = self.invoice("AR2609")
        self.assertEqual(acme["total"], 300)
        self.assertEqual(acme["due_date"], "2026-10-30")
        self.assertEqual(len(self.zoho.items), 1)

    def test_later_entries_keep_existing_lines_and_skip_repeats(self):
        self.ok("log", "northfield", "--date", "2026-09-16", "--hours", "5", "--desc", "Committee slides")
        first_id = self.invoice("NH2609")["line_items"][0]["line_item_id"]
        out = self.ok(
            "log", "--file", "-",
            stdin=json.dumps([
                {"client": "northfield", "date": "2026-09-16", "hours": 5, "desc": "Committee slides"},
                {"client": "northfield", "date": "2026-09-04", "hours": 4, "desc": "Hosting review"},
            ]),
        )
        self.assertIn("logged 1 entry (4 hours)", out)
        self.assertIn("already on the invoice, skipped: Sep 16, 2026 — Committee slides", out)
        lines = self.invoice("NH2609")["line_items"]
        self.assertEqual([l["name"] for l in lines], ["Sep 4, 2026", "Sep 16, 2026"])
        self.assertEqual(lines[1]["line_item_id"], first_id)
        self.assertEqual(len(self.zoho.invoices), 1)

    def test_bad_entries_are_rejected_before_anything_is_written(self):
        cases = [
            (["--date", "2026-10-02", "--hours", "2", "--desc", "x"], "in the future"),
            (["--date", "2026-09-30", "--end", "2026-10-01", "--hours", "2", "--desc", "x"], "crosses a month"),
            (["--date", "2026-09-04", "--hours", "25", "--desc", "x"], "not possible"),
            (["--date", "2026-09-04", "--hours", "0", "--desc", "x"], "not possible"),
            (["--date", "2026-09-04", "--hours", "two", "--desc", "x"], "not a valid number of hours"),
            (["--date", "09/04/2026", "--hours", "2", "--desc", "x"], "Use YYYY-MM-DD"),
            (["--date", "2026-09-04", "--hours", "2", "--desc", "  "], "needs a description"),
            (["--date", "2026-09-04", "--hours", "2"], "Give a client, --date, --hours and --desc"),
        ]
        for argv, message in cases:
            code, _, err = self.cli("log", "northfield", *argv)
            self.assertEqual(code, 1, argv)
            self.assertIn(message, err)
        code, _, err = self.cli(
            "log", "--file", "-",
            stdin=json.dumps([
                {"client": "northfield", "date": "2026-09-04", "hours": 2, "desc": "fine"},
                {"client": "northfield", "date": "2026-09-05", "hours": 2},
            ]),
        )
        self.assertEqual(code, 1)
        self.assertIn("Entry 2: Each entry needs a description", err)
        self.assertEqual(self.zoho.invoices, {})

    def test_client_without_rate_cannot_be_billed(self):
        contact = next(iter(self.zoho.contacts.values()))
        contact["notes"] = " "
        code, _, err = self.cli("log", "northfield", "--date", "2026-09-04", "--hours", "2", "--desc", "x")
        self.assertEqual(code, 1)
        self.assertIn("has no billing code", err)
        self.assertEqual(self.zoho.invoices, {})

    def test_edit_and_remove_lines(self):
        self.ok(
            "log", "--file", "-",
            stdin=json.dumps([
                {"client": "northfield", "date": "2026-09-04", "hours": 4, "desc": "Hosting review"},
                {"client": "northfield", "date": "2026-09-16", "hours": 5, "desc": "Committee slides"},
            ]),
        )
        out = self.ok("edit", "northfield", "--month", "2026-09", "--line", "2", "--hours", "3.5", "--date", "2026-09-01")
        lines = self.invoice("NH2609")["line_items"]
        self.assertEqual([(l["name"], l["quantity"]) for l in lines], [("Sep 1, 2026", 3.5), ("Sep 4, 2026", 4.0)])
        self.assertIn("Total hours: 7.5.", self.invoice("NH2609")["notes"])
        self.assertIn("$712.50", out)
        out = self.ok("remove", "--number", "NH2609", "--line", "1")
        self.assertIn("Removed: Sep 1, 2026 — Committee slides", out)
        self.assertEqual(self.invoice("NH2609")["total"], 380)
        out = self.ok("remove", "--number", "NH2609", "--line", "1")
        self.assertIn("had no lines left and was deleted", out)
        self.assertEqual(self.zoho.invoices, {})
        code, _, err = self.cli("show", "northfield", "--month", "2026-09")
        self.assertEqual(code, 1)
        self.assertIn("No invoice for Northfield Health, Inc. in September 2026", err)

    def test_work_for_a_sent_month_needs_supplemental(self):
        self.ok("log", "northfield", "--date", "2026-09-04", "--hours", "4", "--desc", "Hosting review")
        self.invoice("NH2609")["status"] = "sent"
        code, _, err = self.cli("log", "northfield", "--date", "2026-09-29", "--hours", "1", "--desc", "Late item")
        self.assertEqual(code, 1)
        self.assertIn("NH2609 for Northfield Health, Inc. (September 2026) is already sent", err)
        code, _, err = self.cli("edit", "--number", "NH2609", "--line", "1", "--hours", "9")
        self.assertIn("already sent", err)
        self.assertEqual(self.invoice("NH2609")["line_items"][0]["quantity"], 4.0)
        self.ok("log", "northfield", "--date", "2026-09-29", "--hours", "1", "--desc", "Late item", "--supplemental")
        self.assertEqual(self.invoice("NH2609-2")["total"], 95)
        self.assertIn("NH2609-2", self.ok("show", "northfield", "--month", "2026-09"))
        self.assertIn("Late item", self.ok("show", "nh2609-2"))


class MonthEndTests(BillingCase):
    def setUp(self):
        super().setUp()
        self.add_northfield()
        self.add_acme()
        self.ok(
            "log", "--file", "-",
            stdin=json.dumps([
                {"client": "northfield", "date": "2026-09-02", "end": "2026-09-03", "hours": 6, "desc": "Training follow-up"},
                {"client": "northfield", "date": "2026-09-04", "hours": 4, "desc": "Hosting review"},
                {"client": "acme", "date": "2026-09-15", "hours": 2, "desc": "Policy review"},
            ]),
        )

    def test_dry_run_sends_nothing(self):
        out = self.ok("month-end")
        self.assertIn("Month end for September 2026", out)
        self.assertIn("will email: ap@northfield.example, cfo@northfield.example", out)
        self.assertIn("will email: pay@acme.example", out)
        self.assertIn("Dry run: 2 invoice(s) ready. Nothing was sent.", out)
        self.assertEqual(self.zoho.emails, [])
        self.assertEqual({inv["status"] for inv in self.zoho.invoices.values()}, {"draft"})

    @unittest.skipUnless(HAVE_CHROME, "Chrome is needed to render the branded PDF")
    def test_send_attaches_branded_pdf_and_emails_each_client(self):
        os.environ["GW_PORTAL_URL"] = "https://portal.example/groundwork"
        out = self.ok("month-end", "--month", "2026-09", "--send")
        self.assertIn("Sent NH2609 to ap@northfield.example, cfo@northfield.example: $950.00 due 2026-10-15.", out)
        self.assertIn("Sent AR2609 to pay@acme.example: $300.00 due 2026-10-30.", out)
        self.assertEqual({inv["status"] for inv in self.zoho.invoices.values()}, {"sent"})
        by_number = {mail["invoice_number"]: mail for mail in self.zoho.emails}
        northfield, acme = by_number["NH2609"], by_number["AR2609"]
        self.assertEqual(northfield["to"], ["ap@northfield.example", "cfo@northfield.example"])
        self.assertEqual(northfield["attachment"], "Groundwork-Invoice-NH2609.pdf")
        self.assertEqual(northfield["subject"], "Invoice NH2609 from Groundwork Security & Compliance (September 2026)")
        self.assertIn("Hi Ana,", northfield["body"])
        self.assertIn("10 hours, $950.00 due October 15, 2026.", northfield["body"])
        self.assertIn("Payment is by ACH or bank transfer.", northfield["body"])
        self.assertNotIn("pay online", northfield["body"].lower())
        self.assertIn("https://portal.example/groundwork", northfield["body"])
        self.assertIn("pay online by bank debit (ACH) or card", acme["body"])
        self.assertIn(self.invoice("AR2609")["invoice_url"], acme["body"])
        pdf = self.zoho.attachments[self.invoice("NH2609")["invoice_id"]]
        self.assertTrue(pdf["content"].startswith(b"%PDF-"))
        self.assertTrue(pdf["can_send_in_mail"])

        again = self.ok("month-end", "--month", "2026-09", "--send")
        self.assertIn("already sent: NH2609", again)
        self.assertIn("No draft invoices to send.", again)
        self.assertEqual(len(self.zoho.emails), 2)

    def test_send_without_pdf_and_single_client_override(self):
        out = self.ok("month-end", "--month", "2026-09", "--client", "acme", "--send", "--no-pdf",
                      "--to", "owner@acme.example", "--cc", "jon@example.com")
        self.assertIn("Sent AR2609 to owner@acme.example", out)
        (mail,) = self.zoho.emails
        self.assertEqual((mail["to"], mail["cc"], mail["attachment"]), (["owner@acme.example"], ["jon@example.com"], None))
        self.assertEqual(self.invoice("NH2609")["status"], "draft")
        code, _, err = self.cli("month-end", "--month", "2026-08", "--to", "x@y.example")
        self.assertEqual(code, 0)

    def test_client_with_no_email_blocks_only_that_invoice(self):
        acme = next(c for c in self.zoho.contacts.values() if c["contact_name"] == "Acme Robotics")
        acme["contact_persons"] = []
        code, out, _ = self.cli("month-end", "--month", "2026-09", "--send", "--no-pdf")
        self.assertEqual(code, 1)
        self.assertIn("cannot send: no contact person with an email", out)
        self.assertEqual([mail["invoice_number"] for mail in self.zoho.emails], ["NH2609"])
        self.assertEqual(self.invoice("AR2609")["status"], "draft")

    def test_default_month_rolls_over_on_the_21st(self):
        with mock.patch.object(billing, "today", lambda: dt.date(2026, 10, 20)):
            self.assertEqual(billing.default_month(), dt.date(2026, 9, 1))
        with mock.patch.object(billing, "today", lambda: dt.date(2026, 10, 21)):
            self.assertEqual(billing.default_month(), dt.date(2026, 10, 1))
        with mock.patch.object(billing, "today", lambda: dt.date(2027, 1, 3)):
            self.assertEqual(billing.default_month(), dt.date(2026, 12, 1))

    def test_payments_and_history(self):
        self.ok("month-end", "--month", "2026-09", "--send", "--no-pdf")
        code, _, err = self.cli("paid", "NH2609", "--amount", "1000")
        self.assertEqual(code, 1)
        self.assertIn("more than the $950.00 balance", err)
        out = self.ok("paid", "NH2609", "--amount", "500", "--date", "2026-09-30", "--ref", "ACH 1182")
        self.assertIn("Recorded $500.00 from Northfield Health, Inc. on 2026-09-30 against NH2609. $450.00 still due.", out)
        out = self.ok("paid", "NH2609")
        self.assertIn("Recorded $450.00", out)
        self.assertIn("Paid in full.", out)
        self.assertEqual(self.invoice("NH2609")["status"], "paid")
        self.assertEqual(self.zoho.payments[0]["payment_mode"], "banktransfer")
        self.assertEqual(self.zoho.payments[0]["reference_number"], "ACH 1182")
        self.assertEqual(self.zoho.payments[1]["date"], TODAY.isoformat())
        code, _, err = self.cli("paid", "NH2609")
        self.assertIn("nothing left to pay", err)

        history = self.ok("invoices")
        self.assertRegex(history, r"Acme Robotics\s+AR2609\s+2026-09-30\s+2026-10-30\s+\$300\.00\s+\$300\.00\s+sent")
        self.assertRegex(history, r"Northfield Health, Inc\.\s+NH2609\s+2026-09-30\s+2026-10-15\s+\$950\.00\s+\$0\.00\s+paid")
        self.assertIn("Billed (sent invoices): $1,250.00 · Outstanding: $300.00", history)
        one = self.ok("invoices", "acme", "--status", "unpaid")
        self.assertIn("AR2609", one)
        self.assertNotIn("NH2609", one)

    def test_draft_cannot_be_marked_paid(self):
        code, _, err = self.cli("paid", "NH2609")
        self.assertEqual(code, 1)
        self.assertIn("is draft; send it before recording a payment", err)
        self.assertEqual(self.zoho.payments, [])

    def test_portal_invite(self):
        out = self.ok("portal-invite", "northfield")
        self.assertIn("ap@northfield.example, cfo@northfield.example", out)
        self.assertEqual(len(self.zoho.portal_invites[0][1]), 2)

    def test_online_clients_get_the_configured_gateway(self):
        os.environ["ZOHO_PAYMENT_GATEWAY"] = "stripe"
        self.ok("log", "acme", "--date", "2026-08-10", "--hours", "1", "--desc", "August item")
        self.ok("log", "northfield", "--date", "2026-08-10", "--hours", "1", "--desc", "August item")
        gateway = {"payment_gateways": [{"configured": True, "gateway_name": "stripe"}]}
        self.assertEqual(self.invoice("AR2608")["payment_options"], gateway)
        self.assertEqual(self.invoice("NH2608")["payment_options"], {"payment_gateways": []})
        self.assertIn("stripe  (seen on AR2608)", self.ok("gateways"))


class ConnectionTests(BillingCase):
    page_size = 2

    def test_access_token_is_reused_and_refreshed_after_a_401(self):
        self.add_northfield()
        self.ok("clients")
        self.ok("clients")
        self.assertEqual(self.zoho.token_refreshes, 1)
        self.zoho.valid_tokens.clear()
        self.ok("clients")
        self.assertEqual(self.zoho.token_refreshes, 2)

    def test_bad_refresh_token_is_reported(self):
        os.environ["ZOHO_REFRESH_TOKEN"] = "revoked"
        code, _, err = self.cli("clients")
        self.assertEqual(code, 1)
        self.assertIn("Zoho rejected the refresh token (invalid_code)", err)

    def test_missing_credentials_exit_code(self):
        del os.environ["ZOHO_REFRESH_TOKEN"]
        code, _, err = self.cli("clients")
        self.assertEqual(code, 2)
        self.assertIn("Missing Zoho credentials: ZOHO_REFRESH_TOKEN", err)

    def test_lists_follow_pagination(self):
        for index in range(5):
            self.ok("client-add", "--name", f"Client {index}", "--code", f"C{index}", "--rate", "100",
                    "--email", f"ap{index}@example.com")
        out = self.ok("clients")
        for index in range(5):
            self.assertIn(f"Client {index}", out)
        for index in range(5):
            self.ok("log", f"C{index}", "--date", "2026-09-10", "--hours", "1", "--desc", "Work")
        self.assertIn("Dry run: 5 invoice(s) ready", self.ok("month-end", "--month", "2026-09"))

    def test_doctor_reports_gaps(self):
        self.add_northfield()
        self.add_acme()
        del os.environ["GW_REMIT_TO"]
        out = self.ok("doctor")
        self.assertIn("Connected to Zoho Invoice organization: Groundwork Security & Compliance", out)
        self.assertIn("GW_REMIT_TO is not set", out)
        self.assertIn("Acme Robotics pays online but ZOHO_PAYMENT_GATEWAY is not set", out)


class UnitTests(unittest.TestCase):
    def test_date_labels_round_trip(self):
        single = billing.date_label(dt.date(2026, 9, 4))
        spread = billing.date_label(dt.date(2026, 9, 2), dt.date(2026, 9, 3))
        self.assertEqual((single, spread), ("Sep 4, 2026", "Sep 2–3, 2026"))
        self.assertEqual(billing.parse_label(single), (dt.date(2026, 9, 4), dt.date(2026, 9, 4)))
        self.assertEqual(billing.parse_label(spread), (dt.date(2026, 9, 2), dt.date(2026, 9, 3)))
        for junk in ("Travel", "Sep 31, 2026", "Foo 3, 2026", "", None):
            self.assertIsNone(billing.parse_label(junk))

    def test_profile_parsing_ignores_surrounding_remarks(self):
        notes = "Call before visiting.\n[groundwork-billing]\ncode: GL\nrate: 95\nservice: A: B\n[/groundwork-billing]\nMore."
        self.assertEqual(billing.parse_profile(notes), {"code": "GL", "rate": "95", "service": "A: B"})
        rewritten = billing.write_profile(notes, {"code": "GL", "rate": "100"})
        self.assertEqual(billing.parse_profile(rewritten), {"code": "GL", "rate": "100"})
        self.assertIn("Call before visiting.", rewritten)
        self.assertIn("More.", rewritten)
        self.assertEqual(billing.parse_profile(" "), {})

    def test_money_and_hours_formatting(self):
        self.assertEqual(invoice_pdf.money("3610"), "$3,610.00")
        self.assertEqual(invoice_pdf.money(-12.5), "-$12.50")
        self.assertEqual([invoice_pdf.hours(v) for v in (6, 7.5, "0.25", 10.0)], ["6", "7.5", "0.25", "10"])

    def test_manual_zoho_lines_survive_in_the_pdf_document(self):
        invoice = {
            "invoice_number": "NH2609", "date": "2026-09-30", "due_date": "2026-10-15", "status": "sent",
            "customer_name": "Northfield Health, Inc.", "payment_terms_label": "Net 15", "terms": "Bank: Example",
            "total": 1045, "sub_total": 1045, "balance": 545, "payment_made": 500,
            "billing_address": {"attention": "AP", "address": "400 Sample Avenue", "city": "Springfield", "state": "MA", "zip": "01103", "country": "U.S.A"},
            "line_items": [
                {"name": "Report template", "description": "Fixed fee", "quantity": 1, "rate": 95, "item_total": 95, "unit": ""},
                {"name": "Sep 2–3, 2026", "description": "Training", "quantity": 10, "rate": 95, "item_total": 950, "unit": "hrs"},
            ],
        }
        client = billing.client_from_contact({"contact_id": "1", "contact_name": "Northfield Health, Inc.", "notes": "", "contact_persons": []})
        doc = billing.build_doc(invoice, client, {"name": "Groundwork Security & Compliance", "address": {"city": "Belleville", "state": "IL", "zip": "62220"}})
        self.assertEqual([(l.get("date"), l.get("title")) for l in doc["lines"]], [("Sep 2–3", None), (None, "Report template")])
        self.assertEqual(doc["total_hours"], "10")
        self.assertEqual(doc["bill_to"]["lines"], ["Attn: AP", "400 Sample Avenue", "Springfield, MA 01103"])
        self.assertEqual(doc["from"]["lines"], ["Belleville, IL 62220"])
        html = invoice_pdf.render_html(doc)
        self.assertIn("<strong>Report template</strong><br>Fixed fee", html)
        self.assertIn("Payments received", html)
        self.assertIn("$545.00", html)

    def test_html_escapes_client_text(self):
        doc = json.loads((pathlib.Path(billing.__file__).parent / "sample" / "sample-invoice.json").read_text())
        doc["lines"][0]["description"] = '<script>alert("x")</script> & more'
        html = invoice_pdf.render_html(doc)
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; more", html)


class PortalPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.public = pathlib.Path(self.tmp.name)
        home = pathlib.Path(billing.__file__).parents[1] / "public" / "index.html"
        (self.public / "index.html").write_text(home.read_text(encoding="utf-8"), encoding="utf-8")

    def test_publish_writes_unlisted_page_and_strips_directory_links(self):
        url = "https://invoice.zoho.com/portal/groundwork?a=1&b=2"
        slug = "k7nq4w2m9p8r3t6v"
        home = self.public / "index.html"
        home.write_text(
            home.read_text(encoding="utf-8").replace(
                '<a href="/brand">Brand</a>',
                '<a href="/billing">Client billing</a> · <a href="/brand">Brand</a>',
            ),
            encoding="utf-8",
        )
        (self.public / "billing.html").write_text("old", encoding="utf-8")
        (self.public / "sitemap.xml").write_text(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<urlset>\n"
            "  <url><loc>https://groundworksec.com/</loc></url>\n"
            "  <url><loc>https://groundworksec.com/billing</loc></url>\n"
            "  <url><loc>https://groundworksec.com/privacy</loc></url>\n"
            "</urlset>\n",
            encoding="utf-8",
        )
        changed = publish_portal_page.publish(url, online_payments=False, public=self.public, path=slug)
        self.assertEqual([path.name for path in changed], ["billing.html", "index.html", "index.html", "sitemap.xml"])
        self.assertFalse((self.public / "billing.html").exists())
        page_path = self.public / "p" / slug / "index.html"
        page = page_path.read_text(encoding="utf-8")
        self.assertIn('href="https://invoice.zoho.com/portal/groundwork?a=1&amp;b=2"', page)
        self.assertIn(f"https://groundworksec.com/p/{slug}", page)
        self.assertIn("noindex, nofollow", page)
        self.assertNotIn("{{", page)
        self.assertNotIn("Online.", page)
        home_text = home.read_text(encoding="utf-8")
        self.assertNotIn("Client billing", home_text)
        self.assertNotIn(slug, home_text)
        self.assertNotIn("/billing", home_text)
        sitemap = (self.public / "sitemap.xml").read_text(encoding="utf-8")
        self.assertIn("https://groundworksec.com/", sitemap)
        self.assertIn("https://groundworksec.com/privacy", sitemap)
        self.assertNotIn("/billing", sitemap)
        self.assertEqual(
            publish_portal_page.publish(url, online_payments=False, public=self.public, path=slug),
            [],
        )
        changed = publish_portal_page.publish(url, online_payments=True, public=self.public, path=slug)
        self.assertEqual(changed, [page_path])
        self.assertIn("<strong>Online.</strong>", page_path.read_text(encoding="utf-8"))

    def test_public_paths_are_rejected(self):
        url = "https://invoice.zoho.com/portal/groundwork"
        for bad in ("admin", "billing", "login", "admin-portal-entry", "short-path", ""):
            with self.assertRaises(ValueError):
                publish_portal_page.publish(url, online_payments=False, public=self.public, path=bad)
        self.assertFalse((self.public / "p").exists())

    def test_only_https_urls_are_accepted(self):
        slug = "k7nq4w2m9p8r3t6v"
        for bad in ("http://invoice.zoho.com/portal/x", "javascript:alert(1)", "invoice.zoho.com/portal/x", "https://localhost"):
            with self.assertRaises(ValueError):
                publish_portal_page.publish(bad, online_payments=False, public=self.public, path=slug)
        self.assertFalse((self.public / "p").exists())


if __name__ == "__main__":
    unittest.main()
